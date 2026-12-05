"""
Testes do cruzamento das cidades com o rastreio (só biblioteca padrão):

  python3 -m unittest discover -s agendador/rastreio-cidades
"""
import json
import os
import pathlib
import tempfile
import unittest
from datetime import datetime, timezone

import cidades as m


def quadrado(x0, y0, x1, y1):
    return {"type": "Polygon", "coordinates": [[[x0, y0], [x1, y0], [x1, y1], [x0, y1], [x0, y0]]]}


def feicao(props, geometria):
    return {"type": "Feature", "properties": props, "geometry": geometria}


SEDES = [
    {"cd": "1", "nome": "Alfa", "uf": "AM", "pop": 100, "cap": False, "lon": 0.5, "lat": 0.5},
    {"cd": "2", "nome": "Beta", "uf": "PA", "pop": 900, "cap": True, "lon": 2.5, "lat": 0.5},
    {"cd": "3", "nome": "Gama", "uf": "PA", "pop": 50, "cap": False, "lon": 9.0, "lat": 9.0},
    {"cd": "4", "nome": "Delta", "uf": "MT", "pop": 10, "cap": False, "lon": 5.5, "lat": 0.5},
]

INDICE = {"limiares_K": [235, 210], "previsao": {"passos": 2, "passo_min": 30, "metodo": "gru"},
          "quadros": [{"c": "20263391000", "prev": True}, {"c": "20263391010", "prev": False}, {"c": "20263390950", "prev": True}]}

OBSERVADO = {"type": "FeatureCollection", "features": [
    feicao({"k": "c", "uid": 7, "lim": 235, "tmin": 200.1}, quadrado(0, 0, 1, 1)),
    feicao({"k": "c", "uid": 7, "lim": 210, "tmin": 200.1}, quadrado(0.4, 0.4, 0.6, 0.6)),
    feicao({"k": "t", "uid": 7, "lim": 235}, {"type": "LineString", "coordinates": [[0, 0], [1, 1]]}),
]}

# Um buraco sobre Delta: dentro da caixa, fora do contorno.
COM_BURACO = {"type": "MultiPolygon", "coordinates": [[[[5, 0], [6, 0], [6, 1], [5, 1], [5, 0]], [[5.4, 0.4], [5.6, 0.4], [5.6, 0.6], [5.4, 0.6], [5.4, 0.4]]]]}

PREVISTO = {"type": "FeatureCollection", "features": [
    feicao({"k": "p", "uid": 7, "lim": 235, "h": 30, "tmin": 201}, quadrado(0, 0, 3, 1)),
    feicao({"k": "p", "uid": 8, "lim": 235, "h": 60, "tmin": 220}, quadrado(2, 0, 3, 1)),
    feicao({"k": "p", "uid": 9, "lim": 235, "h": 60, "tmin": 220}, COM_BURACO),
]}


class Cruzamento(unittest.TestCase):
    def test_quadro_mais_novo_com_previsao(self):
        self.assertEqual(m.quadro_mais_novo_com_previsao(INDICE), "20263391000")
        self.assertIsNone(m.quadro_mais_novo_com_previsao({"quadros": [{"c": "20263391000", "prev": False}]}))

    def test_momento_do_carimbo(self):
        self.assertEqual(m.momento("20263391000"), datetime(2026, 12, 5, 10, 0, tzinfo=timezone.utc))

    def test_cidades_por_hora_de_chegada(self):
        d = m.montar(INDICE, "20263391000", OBSERVADO, PREVISTO, SEDES, agora=datetime(2026, 12, 5, tzinfo=timezone.utc))
        self.assertEqual(d["antecedencias"], [30, 60])
        self.assertEqual([c["nome"] for c in d["cidades"]], ["Alfa", "Beta"])
        alfa, beta = d["cidades"]
        self.assertEqual((alfa["h"], alfa["hs"], alfa["nuc"], alfa["uid"]), (0, [0, 30], True, 7))
        self.assertFalse(alfa["nuc_prev"], "o núcleo sobre Alfa é só o observado")
        self.assertEqual((beta["h"], beta["hs"], beta["nuc"], beta["uid"]), (30, [30, 60], False, 7))
        self.assertTrue(beta["cap"])
        self.assertNotIn("cap", alfa)
        self.assertEqual(d["n"], 2)
        self.assertEqual(d["t"], "2026-12-05T10:00:00Z")

    def test_buraco_fica_de_fora(self):
        d = m.montar(INDICE, "20263391000", None, PREVISTO, SEDES)
        self.assertNotIn("Delta", [c["nome"] for c in d["cidades"]])

    def test_mesma_hora_maior_primeiro(self):
        sedes = [dict(SEDES[0], cd="a", nome="Pequena", pop=1), dict(SEDES[0], cd="b", nome="Grande", pop=99)]
        d = m.montar(INDICE, "20263391000", OBSERVADO, None, sedes)
        self.assertEqual([c["nome"] for c in d["cidades"]], ["Grande", "Pequena"])


class Rodada(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        raiz = pathlib.Path(self.tmp.name)
        fortracc = raiz / "fortracc"
        (fortracc / "quadros").mkdir(parents=True)
        (fortracc / "previsao").mkdir(parents=True)
        (fortracc / "indice.json").write_text(json.dumps(INDICE))
        (fortracc / "quadros" / "20263391000.geojson").write_text(json.dumps(OBSERVADO))
        (fortracc / "previsao" / "20263391000.geojson").write_text(json.dumps(PREVISTO))
        sedes = {"type": "FeatureCollection", "features": [
            feicao({"cd_mun": s["cd"], "nome": s["nome"], "uf": s["uf"], "pop": s["pop"], "capital": s["cap"]},
                   {"type": "Point", "coordinates": [s["lon"], s["lat"]]}) for s in SEDES]}
        (raiz / "sedes.geojson").write_text(json.dumps(sedes))
        self.antes = (m.FORTRACC, m.PUBLICA, m.SEDES)
        m.FORTRACC, m.PUBLICA, m.SEDES = fortracc, raiz / "publica" / "v1", raiz / "sedes.geojson"
        (m.PUBLICA).mkdir(parents=True)
        (m.PUBLICA / "20250010000.json").write_text("{}")

    def tearDown(self):
        m.FORTRACC, m.PUBLICA, m.SEDES = self.antes
        self.tmp.cleanup()

    def test_horario_sem_arquivos_nao_falha(self):
        (m.FORTRACC / "previsao" / "20263391000.geojson").unlink()
        self.assertEqual(m.rodada(), 0)
        self.assertFalse((m.PUBLICA / "ultima.json").exists())
        self.assertTrue(m.precisa())

    def test_publica_e_depois_nao_precisa(self):
        self.assertTrue(m.precisa())
        m.rodada()
        ultima = json.loads((m.PUBLICA / "ultima.json").read_text())
        self.assertEqual(ultima["c"], "20263391000")
        self.assertTrue((m.PUBLICA / "20263391000.json").exists())
        self.assertFalse((m.PUBLICA / "20250010000.json").exists(), "o velho é podado")
        self.assertEqual(oct(os.stat(m.PUBLICA / "ultima.json").st_mode & 0o777), "0o644")
        self.assertFalse(m.precisa())


if __name__ == "__main__":
    unittest.main()
