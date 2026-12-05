"""
Testes do rastreio do radar de Santarém, sem o pyForTraCC: os horários e a
escolha da rede (só biblioteca padrão, como o `precisa` da máquina), as contas
de movimento e área, a publicação e a limpeza. As partes que pedem numpy,
scipy ou shapely pulam quando eles não estão instalados.

  python3 -m unittest discover -s agendador/rastreio-radar
"""
import gzip
import importlib.util
import json
import os
import pathlib
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from unittest import mock

sys.path.insert(0, os.path.dirname(__file__))
import rastreio  # noqa: E402

TEM_NUMPY = importlib.util.find_spec('numpy') is not None
TEM_SHAPELY = importlib.util.find_spec('shapely') is not None
MIN = timedelta(minutes=1)


def nome(t, prefixo=''):
    return f'{prefixo}{t:%Y_%m_%d_%H_%M_%S}.png'


class Pastas(unittest.TestCase):
    def setUp(self):
        self.tmp = pathlib.Path(tempfile.mkdtemp())
        self.radar = self.tmp / 'radar'
        for sub in rastreio.PASTAS.values():
            (self.radar / sub).mkdir(parents=True)
        self.dados = self.tmp / 'dados'
        self.publica = self.tmp / 'publica' / 'rastreio-radar' / 'v1'
        for nome_, valor in (('RADAR', self.radar), ('DADOS', self.dados), ('PUBLICA', self.publica)):
            p = mock.patch.object(rastreio, nome_, valor)
            p.start()
            self.addCleanup(p.stop)

    def varredura(self, fonte, t):
        (self.radar / rastreio.PASTAS[fonte] / nome(t)).write_bytes(b'\0')


class TestHorarios(unittest.TestCase):
    def test_horario_mais_proximo(self):
        self.assertEqual(rastreio.horario(datetime(2026, 12, 4, 21, 48, 40)), (datetime(2026, 12, 4, 21, 50), 80 * MIN / 60))
        self.assertEqual(rastreio.horario(datetime(2026, 12, 4, 21, 52))[0], datetime(2026, 12, 4, 21, 50))
        self.assertEqual(rastreio.horario(datetime(2026, 12, 4, 23, 58))[0], datetime(2026, 12, 5, 0, 0))

    def test_por_horario_fica_com_a_varredura_mais_proxima(self):
        t = datetime(2026, 12, 4, 21, 50)
        scans = {t - 3 * MIN: 'a', t + MIN: 'b', t + 12 * MIN: 'c'}
        out = rastreio.por_horario(scans)
        self.assertEqual(out[t], (t + MIN, 'b'))
        self.assertEqual(out[t + 10 * MIN], (t + 12 * MIN, 'c'))

    def test_varreduras_aceita_prefixo_e_ignora_o_resto(self):
        with tempfile.TemporaryDirectory() as d:
            p = pathlib.Path(d)
            t = datetime(2026, 12, 4, 21, 48, 40)
            (p / nome(t, 'sbsn_dbz_')).write_bytes(b'')
            (p / 'leia-me.txt').write_bytes(b'')
            self.assertEqual(list(rastreio.varreduras(p)), [t])
            self.assertEqual(rastreio.varreduras(p / 'nao-existe'), {})


class TestFila(unittest.TestCase):
    T = datetime(2026, 12, 4, 21, 0)

    def fts(self, sipam=(), redemet=()):
        return {'sipam': {h: (h, f's{h:%H%M}') for h in sipam}, 'redemet': {h: (h, f'r{h:%H%M}') for h in redemet}}

    def test_prefere_o_sipam(self):
        hs = [self.T + k * 10 * MIN for k in range(3)]
        out = rastreio.fila(self.fts(hs, hs), None, self.T - timedelta(hours=1), self.T + 25 * MIN)
        self.assertEqual([(h, f) for h, f, *_ in out], [(h, 'sipam') for h in hs])

    def test_sem_o_sipam_espera_30_min_e_usa_a_redemet(self):
        hs = [self.T + k * 10 * MIN for k in range(3)]
        sip = [self.T - 10 * MIN]  # o SIPAM ainda está vivo (varreu há pouco)
        fts = self.fts(sip, hs)
        # 21:20 é recente: espera o SIPAM e para a fila ali.
        out = rastreio.fila(fts, None, self.T - timedelta(hours=1), self.T + 35 * MIN)
        self.assertEqual([(h, f) for h, f, *_ in out], [(sip[0], 'sipam'), (hs[0], 'redemet')])

    def test_com_o_sipam_fora_vai_direto_para_a_redemet(self):
        hs = [self.T + k * 10 * MIN for k in range(3)]
        out = rastreio.fila(self.fts([], hs), None, self.T - timedelta(hours=1), self.T + 21 * MIN)
        self.assertEqual([f for _, f, *_ in out], ['redemet'] * 3)

    def test_horario_sem_nada_depois_de_30_min_fica_de_fora(self):
        hs = [self.T, self.T + 20 * MIN]  # falta 21:10
        out = rastreio.fila(self.fts(hs, []), None, self.T - timedelta(hours=1), self.T + 50 * MIN)
        self.assertEqual([h for h, *_ in out], hs)

    def test_anda_so_para_a_frente_e_respeita_a_janela(self):
        hs = [self.T + k * 10 * MIN for k in range(4)]
        out = rastreio.fila(self.fts(hs, []), hs[1], self.T, self.T + timedelta(hours=1))
        self.assertEqual([h for h, *_ in out], hs[2:])
        out = rastreio.fila(self.fts(hs, []), None, hs[2], self.T + timedelta(hours=1))
        self.assertEqual([h for h, *_ in out], hs[2:])
        self.assertEqual(rastreio.fila(self.fts(), None, self.T), [])


class TestPrecisa(Pastas):
    def test_precisa_so_com_varredura_mais_nova_que_a_rastreada(self):
        agora = rastreio.agora().replace(microsecond=0)
        t = agora - 40 * MIN
        self.varredura('sipam', t)
        self.assertTrue(rastreio.precisa())
        estado = self.dados / 'saida/track/state'
        estado.mkdir(parents=True)
        (estado / 'state.json').write_text(json.dumps({'last_stamp': f'{rastreio.horario(t)[0]:%Y-%m-%d %H:%M:%S}'}))
        self.assertFalse(rastreio.precisa())

    def test_estado_ilegivel_conta_como_nada_rastreado(self):
        estado = self.dados / 'saida/track/state'
        estado.mkdir(parents=True)
        (estado / 'state.json').write_text('{')
        self.assertIsNone(rastreio.ultimo_rastreado())


class TestContas(unittest.TestCase):
    def test_movimento_para_leste_e_para_o_sul(self):
        # 0,01° por 10 min no equador ≈ 6,7 km/h.
        self.assertEqual(rastreio.movimento(0.01, 0, 0), {'vel': 7, 'rumo': 90})
        self.assertEqual(rastreio.movimento(0, -0.01, 0)['rumo'], 180)
        self.assertEqual(rastreio.movimento(None, 0, 0), {'vel': None, 'rumo': None})

    def test_coordenadas_em_tres_casas(self):
        geo = rastreio.arredondar({'type': 'Polygon', 'coordinates': [[[-54.123456, -2.987654], [1, 2]]]})
        self.assertEqual(geo['coordinates'], [[[-54.123, -2.988], [1, 2]]])

    def test_num_descarta_lixo(self):
        self.assertIsNone(rastreio.num(float('nan'), 1))
        self.assertIsNone(rastreio.num('x', 1))
        self.assertEqual(rastreio.num(3.14159, 2), 3.14)
        self.assertEqual(rastreio.num(7.6, 0), 8)

    @unittest.skipUnless(TEM_NUMPY, 'sem numpy')
    def test_area_de_um_ponto_perto_do_equador(self):
        # Um ponto da grade (0,01° × 0,01°) ≈ 1,23 km².
        self.assertAlmostEqual(rastreio.area_km2(1, 0), 1.2, places=1)
        self.assertIsNone(rastreio.area_km2(None, 0))


@unittest.skipUnless(TEM_SHAPELY, 'sem shapely')
class TestGeometria(unittest.TestCase):
    def test_poligono_com_buraco_solto_vira_valido(self):
        from shapely import wkt

        g = wkt.loads('POLYGON((0 0,10 0,10 10,0 10,0 0),(20 20,21 20,21 21,20 21,20 20))')
        self.assertFalse(g.is_valid)
        v = rastreio.poligonal(g)
        self.assertTrue(v.is_valid)
        self.assertGreaterEqual(v.area, 100)

    def test_valido_passa_como_esta(self):
        from shapely.geometry import box

        g = box(0, 0, 1, 1)
        self.assertIs(rastreio.poligonal(g), g)


class TestPublicacao(Pastas):
    def test_gravar_comprimido_poe_o_gz_ao_lado(self):
        p = self.publica / 'quadros' / '202612042150.geojson'
        rastreio.gravar_json(p, {'a': 1}, comprimido=True)
        self.assertEqual(json.loads(p.read_text()), {'a': 1})
        self.assertEqual(json.loads(gzip.decompress((p.parent / (p.name + '.gz')).read_bytes())), {'a': 1})

    def test_indice_resume_os_quadros(self):
        fc = {'type': 'FeatureCollection', 'fonte': 'sipam', 'varredura': '20261204214840', 'features': [
            {'type': 'Feature', 'geometry': None, 'properties': {'k': 'c', 'lim': 20, 'km2': 100.4, 'dbz': 45.0}},
            {'type': 'Feature', 'geometry': None, 'properties': {'k': 'c', 'lim': 20, 'km2': 20.2, 'dbz': 30.0}},
            {'type': 'Feature', 'geometry': None, 'properties': {'k': 'c', 'lim': 40, 'km2': 5.0, 'dbz': 45.0}},
            {'type': 'Feature', 'geometry': None, 'properties': {'k': 't', 'lim': 20}},
        ]}
        rastreio.gravar_json(self.publica / 'quadros' / '202612042150.geojson', fc)
        rastreio.gravar_json(self.publica / 'previsao' / '202612042150.geojson', {'type': 'FeatureCollection', 'features': []})
        rastreio.gravar_json(self.publica / 'quadros' / '202612042200.geojson', {'type': 'FeatureCollection', 'fonte': 'redemet', 'features': []})
        pub = mock.Mock(publica=self.publica, previsao={'metodo': 'gru', 'passos': 6, 'passo_min': 10, 'janela': 3})
        rastreio.indice(pub, {})
        i = json.loads((self.publica / 'indice.json').read_text())
        self.assertEqual(i['limiares_dbz'], [20, 35, 40])
        self.assertEqual(i['previsao']['metodo'], 'gru')
        self.assertEqual(i['quadros'][0], {'c': '202612042150', 'f': 's', 'v': '20261204214840', 'n': 2, 'km2': 121, 'dbz': 45.0, 'prev': True})
        self.assertEqual(i['quadros'][1], {'c': '202612042200', 'f': 'r', 'v': None, 'n': 0, 'km2': 0, 'dbz': None, 'prev': False})

    def test_limpar_apaga_o_que_saiu_da_janela(self):
        velho = (rastreio.agora() - timedelta(hours=49)).strftime(rastreio.FMT_C)
        novo = (rastreio.agora() - timedelta(hours=1)).strftime(rastreio.FMT_C)
        for sub in ('quadros', 'previsao'):
            for c in (velho, novo):
                rastreio.gravar_json(self.publica / sub / f'{c}.geojson', {}, comprimido=True)
        tab = self.dados / 'saida/track/trackingtable'
        tab.mkdir(parents=True)
        t_velha = (rastreio.agora() - timedelta(hours=4)).strftime(rastreio.FMT_PYF)
        t_nova = (rastreio.agora() - timedelta(minutes=20)).strftime(rastreio.FMT_PYF)
        for t in (t_velha, t_nova):
            (tab / f'{t}.parquet').write_bytes(b'')
        rastreio.limpar()
        self.assertEqual(sorted(p.name for p in (self.publica / 'quadros').iterdir()), [f'{novo}.geojson', f'{novo}.geojson.gz'])
        self.assertEqual([p.name for p in tab.iterdir()], [f'{t_nova}.parquet'])


if __name__ == '__main__':
    unittest.main()
