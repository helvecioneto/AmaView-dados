"""
Testes do WRF da UFOPA, sem rede: um wrfout de mentira (NetCDF clássico escrito aqui) e o FTP trocado por funções.

  python3 -m unittest discover -s agendador/previsao
"""
import json
import os
import struct
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(__file__))
import previsao  # noqa: E402
import wrf  # noqa: E402
from test_previsao import Temp  # noqa: E402

T0 = datetime(2026, 12, 24, 0, tzinfo=timezone.utc)
NI, NJ = 144, 240
LATS = np.degrees(np.arcsin(np.tanh(np.radians(np.arange(NI) * 0.081037) + np.arctanh(np.sin(np.radians(-8.434883))))))
LONS = -64.529716 + np.arange(NJ) * 0.081037


def nc(campos: dict, inicio="2026-12-24_00:00:00", grade=1, atributos_por_var=0) -> bytes:
    """Um CDF-2 mínimo com campos float (Time, sn, we), como o wrfout."""
    nome = lambda s: struct.pack(">i", len(s)) + s.encode() + b"\0" * (-len(s) % 4)  # noqa: E731
    texto = lambda k, v: nome(k) + struct.pack(">ii", 2, len(v)) + v.encode() + b"\0" * (-len(v) % 4)  # noqa: E731
    dims = struct.pack(">ii", 10, 3) + nome("Time") + struct.pack(">i", 0) + nome("sn") + struct.pack(">i", NI) + nome("we") + struct.pack(">i", NJ)
    gerais = struct.pack(">ii", 12, 2) + texto("SIMULATION_START_DATE", inicio) + nome("GRID_ID") + struct.pack(">iii", 4, 1, grade)
    tam = NI * NJ * 4

    def montar(base):
        v = struct.pack(">ii", 11, len(campos))
        for k, n in enumerate(campos):
            at = struct.pack(">ii", 12, 1) + texto("description", "x" * atributos_por_var) if atributos_por_var else struct.pack(">ii", 0, 0)
            v += nome(n) + struct.pack(">iiii", 3, 0, 1, 2) + at + struct.pack(">iiq", 5, tam, base + k * tam)
        return b"CDF\x02" + struct.pack(">i", 1) + dims + gerais + v

    base = len(montar(0))
    return montar(base) + b"".join(np.asarray(g, ">f4").tobytes() for g in campos.values())


def wrfout(passo: int, **troca) -> dict:
    um = np.ones((NI, NJ))
    campos = {
        "XLAT": LATS[:, None] * um,
        "XLONG": LONS[None, :] * um,
        "Q2": 0.018 * um,
        "T2": 300.0 + np.arange(NI)[:, None] * 0.05 + np.arange(NJ)[None, :] * 0.01,
        "TH2": um,
        "PSFC": 101000 * um,
        "U10": -3 * um,
        "V10": 2 * um,
        "RAINC": 0.5 * passo * um,
        "RAINSH": 0 * um,
        "RAINNC": 1.0 * passo * um,
    }
    return {**campos, **troca}


class Ftp:
    """O FTP de mentira: {caminho: bytes}, com a conta dos bytes pedidos."""

    def __init__(self, rodadas=("2026122400",), **k):
        self.bytes = 0
        self.arquivos = {}
        for r in rodadas:
            t = datetime.strptime(r, "%Y%m%d%H").replace(tzinfo=timezone.utc)
            for s in wrf.PASSOS:
                self.arquivos[f"wrf_carbonara/{r}/{wrf.arquivo(t, s)}"] = nc(wrfout(s), f"{t:%Y-%m-%d_%H}:00:00", **k)

    def __call__(self, caminho, faixa=None, listar=False):
        if listar:
            return "\n".join(sorted({c[len(caminho) :].split("/")[0] for c in self.arquivos if c.startswith(caminho)})).encode()
        d = self.arquivos[caminho][faixa[0] : sum(faixa)]
        self.bytes += len(d)
        return d


def grade_publicada():
    ni, nj, _ = previsao.dimensoes("wrf")
    n, _, o, _ = previsao.recorte("wrf")
    return n - np.arange(ni) * previsao.WRF_PASSO, o + np.arange(nj) * previsao.WRF_PASSO


class Leitura(unittest.TestCase):
    def test_a_grade_publicada_e_a_do_wrf_celula_por_celula(self):
        lats, lons = grade_publicada()
        self.assertEqual(previsao.dimensoes("wrf"), (144, 240, 24))
        self.assertEqual(wrf.mais_proximo(LATS, lats).tolist(), list(range(143, -1, -1)))
        self.assertEqual(wrf.mais_proximo(LONS, lons).tolist(), list(range(240)))
        self.assertLess(np.abs(LATS[::-1] - lats).max(), 0.02)

    def test_horarios_do_gfs_ate_72_h(self):
        self.assertEqual(wrf.PASSOS, [s for s in previsao.GFS_PASSOS if s <= 72])
        self.assertEqual(wrf.arquivo(T0, 27), "wrfout_d01_2026-12-25_03:00:00")

    def test_campo_no_lugar_certo_e_so_as_faixas_usadas(self):
        dado = nc(wrfout(3))
        pedidos = []

        def pedir(ini, tam):
            pedidos.append((ini, tam))
            return dado[ini : ini + tam]

        cab, c = wrf.ler_arquivo("x", ("T2", "RAINNC"), pedir)
        self.assertEqual(cab["atributos"]["GRID_ID"], 1)
        self.assertAlmostEqual(float(c["T2"][10, 20]), 300.7, places=3)
        self.assertAlmostEqual(float(c["RAINNC"][0, 0]), 3.0)
        # O cabeçalho e os dois campos: longe um do outro (> JUNTAR_B), dois pedidos.
        self.assertEqual([t for _, t in pedidos], [wrf.CABECALHO_B, NI * NJ * 4, NI * NJ * 4])

    def test_cabecalho_maior_que_o_pedaco_pede_mais(self):
        dado = nc(wrfout(3), atributos_por_var=20_000)
        _, c = wrf.ler_arquivo("x", ("T2",), lambda i, n: dado[i : i + n])
        self.assertAlmostEqual(float(c["T2"][0, 0]), 300.0, places=3)

    def test_recusa_o_que_nao_e_netcdf_classico(self):
        with self.assertRaises(ValueError):
            wrf.ler_cabecalho(b"\x89HDF\r\n\x1a\n" + b"\0" * 100)

    def test_umidade(self):
        self.assertAlmostEqual(float(wrf.umidade(np.array(303.15), np.array(0.0168), np.array(101000.0))), 63, delta=1)
        self.assertEqual(float(wrf.umidade(np.array(290.0), np.array(0.03), np.array(101000.0))), 100.0)


class Rodada(Temp):
    def com(self, ftp):
        return mock.patch.multiple(wrf, curl=ftp, tem_conta=lambda: True)

    def rodar(self, ftp, agora=datetime(2026, 12, 24, 8, tzinfo=timezone.utc)):
        # A previsão por município tem os testes dela (test_municipios.py).
        with self.com(ftp), mock.patch.object(previsao, "Eccodes", lambda: None), mock.patch.object(previsao, "municipios_andar", lambda st: None):
            return previsao.rodada(agora, "wrf")

    def indice(self):
        with open(os.path.join(previsao.PASTA, "indice.json")) as f:
            return json.load(f)["modelos"]

    def test_publica_na_unidade_dos_outros(self):
        ftp = Ftp()
        self.assertEqual(self.rodar(ftp)["wrf"], "2026122400 publicada")
        m = self.indice()["wrf"]
        self.assertEqual((m["rodadas"], m["passos"][-1], m["erro"]), (["2026122400"], 72, None))
        self.assertEqual(list(m["vars"]), ["t2m", "ur", "chuva", "u10", "v10"])
        self.assertEqual([round(x, 1) for x in m["area"]], [-64.5, -8.4, -45.2, 3.1])

        def ler(var, passo):
            q = np.fromfile(os.path.join(previsao.PASTA, "wrf", "2026122400", "mapa", var, f"{passo:03d}.bin"), "<u2").reshape(144, 240)
            v = m["vars"][var]
            return np.where(q == previsao.SEM_DADO, np.nan, v["off"] + v["esc"] * q)

        # Norte em cima: a linha 0 publicada é a última do WRF.
        self.assertAlmostEqual(ler("t2m", 6)[0, 0], 300 + 143 * 0.05 - 273.15, delta=0.006)
        self.assertAlmostEqual(ler("t2m", 6)[143, 239], 300 + 2.39 - 273.15, delta=0.006)
        # A chuva do intervalo (1,5 mm/h acumulados → 4,5 mm em 3 h); o passo 0 não tem.
        self.assertTrue(np.isnan(ler("chuva", 0)).all())
        self.assertTrue(np.allclose(ler("chuva", 72), 4.5, atol=0.006))
        self.assertTrue(np.allclose(ler("u10", 3), -3, atol=0.006))
        # Blocos de 24 × 24: 6 × 10, com todos os passos e variáveis.
        serie = os.path.join(previsao.PASTA, "wrf", "2026122400", "serie")
        self.assertEqual(len(os.listdir(serie)), 60)
        self.assertEqual(os.path.getsize(os.path.join(serie, "05_09.bin")), 5 * 25 * 24 * 24 * 2)

    def test_em_dia_nao_baixa_de_novo(self):
        ftp = Ftp()
        self.rodar(ftp)
        antes = ftp.bytes
        self.assertEqual(self.rodar(ftp)["wrf"], "em dia")
        self.assertEqual(ftp.bytes, antes)

    def test_so_as_tres_ultimas_ficam_no_disco(self):
        nomes = [f"{T0 + timedelta(hours=12 * k):%Y%m%d%H}" for k in range(5)]
        for k, n in enumerate(nomes):
            self.rodar(Ftp([n]), T0 + timedelta(hours=12 * k + 8))
        self.assertEqual(sorted(os.listdir(os.path.join(previsao.PASTA, "wrf"))), nomes[-3:])

    def test_rodada_incompleta_espera_e_a_anterior_segue(self):
        ftp = Ftp(["2026122312", "2026122400"])
        del ftp.arquivos[f"wrf_carbonara/2026122400/{wrf.arquivo(T0, 72)}"]
        self.assertEqual(self.rodar(ftp)["wrf"], "2026122312 publicada")

    def test_arquivo_de_outra_rodada_derruba_e_nada_e_publicado(self):
        ftp = Ftp()
        ftp.arquivos[f"wrf_carbonara/2026122400/{wrf.arquivo(T0, 9)}"] = nc(wrfout(9), "2026-12-23_00:00:00")
        r = self.rodar(ftp)
        self.assertTrue(r["_falhou"])
        self.assertNotIn("wrf", self.indice())

    def test_valor_impossivel_derruba(self):
        ftp = Ftp()
        ftp.arquivos[f"wrf_carbonara/2026122400/{wrf.arquivo(T0, 9)}"] = nc(wrfout(9, T2=np.zeros((NI, NJ))))
        self.assertTrue(self.rodar(ftp)["_falhou"])

    def test_sem_a_conta_fica_de_fora_sem_falhar(self):
        with mock.patch.object(previsao, "Eccodes", lambda: None), mock.patch.object(wrf, "NETRC", "/nao/existe"):
            r = previsao.rodada(T0, "wrf")
        self.assertIn("sem a conta", r["wrf"])
        self.assertFalse(r["_falhou"])
        self.assertNotIn("wrf", self.indice())


class Curl(unittest.TestCase):
    def test_senha_fora_da_linha_de_comando_e_tls_com_a_chave_conferida(self):
        with mock.patch.object(wrf.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout=b"12345", stderr=b"")
            self.assertEqual(wrf.curl("wrf_carbonara/2026122400/wrfout_d01_2026-12-24_03:00:00", (10, 5)), b"12345")
            cmd = run.call_args[0][0]
        self.assertIn("--ssl-reqd", cmd)
        self.assertEqual(cmd[cmd.index("--pinnedpubkey") + 1], wrf.PINO)
        self.assertEqual(cmd[cmd.index("--range") + 1], "10-14")
        self.assertIn("--netrc-file", cmd)
        self.assertTrue(cmd[-1].endswith("wrfout_d01_2026-12-24_03%3A00%3A00"))

    def test_pedaco_curto_e_erro(self):
        with mock.patch.object(wrf.subprocess, "run") as run:
            run.return_value = mock.Mock(returncode=0, stdout=b"123", stderr=b"")
            with self.assertRaises(RuntimeError):
                wrf.curl("a", (0, 5))


if __name__ == "__main__":
    unittest.main()
