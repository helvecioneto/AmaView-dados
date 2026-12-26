"""
Testes da previsão por município, sem rede: o FTP é trocado por uma função que devolve campos sintéticos.

  python3 -m unittest discover -s agendador/previsao
"""
import json
import os
import sys
import unittest
from datetime import datetime, timezone
from unittest import mock

import numpy as np

sys.path.insert(0, os.path.dirname(__file__))
import municipios  # noqa: E402
import previsao  # noqa: E402
import wrf  # noqa: E402
from test_previsao import Temp  # noqa: E402

T0 = datetime(2026, 12, 25, 0, tzinfo=timezone.utc)
# As duas grades, na medida das do LabMet: (oeste, sul, leste, norte, linhas, colunas).
GRADES = {"d01": (-64.53, -8.43, -45.16, 3.12, 144, 240), "d02": (-58.884, -5.889, -50.807, 0.557, 240, 300)}


def sede(codigo, nome, uf, lon, lat):
    return {"codigo_ibge": codigo, "municipio": nome, "uf": uf, "lon": lon, "lat": lat}


SANTAREM = sede("1506807", "Santarém", "PA", -54.7157, -2.4385)
PARINTINS = sede("1303403", "Parintins", "AM", -56.7358, -2.6283)
PROGRESSO = sede("1505031", "Novo Progresso", "PA", -55.3825, -7.1433)
BELEM = sede("1501402", "Belém", "PA", -48.505, -1.455)
SEDES = [PARINTINS, SANTAREM, PROGRESSO, BELEM]


def leitor(agua=lambda la, lo: la < -99, t=T0, **troca):
    """Temperatura = hora local de Brasília + 10 (na terra); a água é 5 °C mais fria. Chove 2 mm a cada hora."""
    pedidos = []

    def ler(caminho, nomes):
        pedidos.append(caminho)
        arq = caminho.split("/")[-1]
        dom = arq[7:10]
        h = round((datetime.strptime(arq[11:24], "%Y-%m-%d_%H").replace(tzinfo=timezone.utc) - t).total_seconds() / 3600)
        o, s, l, n, ni, nj = GRADES[dom]
        la, lo = np.meshgrid(np.linspace(s, n, ni), np.linspace(o, l, nj), indexing="ij")
        molhado = agua(la, lo)
        um = np.ones((ni, nj), np.float32)
        c = {
            "XLAT": la, "XLONG": lo, "LANDMASK": np.where(molhado, 0.0, 1.0),
            "T2": np.where(molhado, -5.0, 0.0) + 273.15 + 10 + (t.hour + h - 3) % 24,
            "Q2": 0.01 * um, "PSFC": 101000 * um, "U10": -3 * um, "V10": 0 * um,
            "RAINC": 0 * um, "RAINNC": 2.0 * h * um, "RAINSH": 0 * um, **troca,
        }
        return {"atributos": {"SIMULATION_START_DATE": f"{t:%Y-%m-%d_%H}:00:00", "GRID_ID": int(dom[1:])}}, {k: c[k] for k in nomes}

    ler.pedidos = pedidos
    return ler


def por_nome(ms):
    return {m["municipio"]: m for m in ms}


class Municipios(unittest.TestCase):
    def test_so_as_da_grade_interna_e_as_duas_pela_de_9_km(self):
        ms = municipios.gerar(T0, leitor(), SEDES)
        self.assertEqual([(m["id"], m["grade_km"]) for m in ms], [("novo-progresso", 9), ("santarem", 3), ("parintins", 3)])

    def test_as_sedes_do_repositorio(self):
        ms = por_nome(municipios.gerar(T0, leitor(), municipios.ler_sedes()))
        self.assertEqual(len(ms), 46)
        self.assertEqual(sorted(n for n, m in ms.items() if m["grade_km"] == 9), ["Jacareacanga", "Novo Progresso"])
        self.assertEqual(len({m["id"] for m in ms.values()}), 46)

    def test_o_dia_e_o_civil_do_fuso_do_municipio(self):
        ms = por_nome(municipios.gerar(T0, leitor(), SEDES))
        s, p = ms["Santarém"], ms["Parintins"]
        self.assertEqual((s["horas"][0]["hora"], p["horas"][0]["hora"]), ("2026-12-24T21:00-03:00", "2026-12-24T20:00-04:00"))
        self.assertEqual([(d["data"], d["completo"], d["horas_previstas"]) for d in s["dias"]], [("2026-12-25", True, 24), ("2026-12-26", True, 24), ("2026-12-27", False, 21)])
        self.assertEqual([d["horas_previstas"] for d in p["dias"]], [24, 24, 20])
        # Da meia-noite às 23h: 10 a 33 °C; a chuva do dia é a das 24 h.
        self.assertEqual((s["dias"][0]["temperatura_min"], s["dias"][0]["temperatura_max"], s["dias"][0]["chuva"]), (10.0, 33.0, 48.0))
        self.assertEqual(s["dias"][2]["chuva"], 42.0)

    def test_rodada_das_12_utc_tem_o_dia_de_hoje_em_parte_e_nao_o_resto_do_ultimo(self):
        t = T0.replace(hour=12)
        s = por_nome(municipios.gerar(t, leitor(t=t), SEDES))["Santarém"]
        self.assertEqual([(d["data"], d["horas_previstas"]) for d in s["dias"]], [("2026-12-25", 15), ("2026-12-26", 24), ("2026-12-27", 24)])
        self.assertEqual(len(s["horas"]), 73)

    def test_hora(self):
        h = por_nome(municipios.gerar(T0, leitor(), SEDES))["Santarém"]["horas"]
        self.assertIsNone(h[0]["chuva"])
        self.assertEqual({k: h[1][k] for k in ("chuva", "vento", "vento_direcao")}, {"chuva": 2.0, "vento": 10.8, "vento_direcao": 90})

    def test_sede_em_celula_de_agua_usa_a_terra_mais_proxima(self):
        rio = lambda la, lo: np.abs(la - SANTAREM["lat"]) < 0.05  # noqa: E731
        s = por_nome(municipios.gerar(T0, leitor(rio), SEDES))["Santarém"]
        self.assertTrue(s["celula"]["ajustada"] and s["celula"]["terra"])
        self.assertLess(s["celula"]["distancia_km"], 9)
        self.assertEqual(s["dias"][0]["temperatura_max"], 33.0)
        # Sem terra por perto, fica a água, e o arquivo diz.
        mar = lambda la, lo: np.abs(la - SANTAREM["lat"]) < 0.5  # noqa: E731
        s = por_nome(municipios.gerar(T0, leitor(mar), SEDES))["Santarém"]
        self.assertEqual((s["celula"]["ajustada"], s["celula"]["terra"], s["dias"][0]["temperatura_max"]), (False, False, 28.0))

    def test_nome_repetido_leva_a_uf(self):
        outra = {**PARINTINS, "municipio": "Santarém"}
        self.assertEqual([m["id"] for m in municipios.gerar(T0, leitor(), [SANTAREM, outra])], ["santarem-pa", "santarem-am"])
        self.assertEqual(municipios.apelido("Mojuí dos Campos"), "mojui-dos-campos")

    def test_arquivo_incompleto_ou_de_outra_rodada_derruba(self):
        with self.assertRaises(ValueError):
            municipios.gerar(T0, leitor(T2=np.zeros((240, 300))), SEDES)
        with self.assertRaises(ValueError):
            municipios.gerar(T0, lambda c, n: ({"atributos": {"SIMULATION_START_DATE": "2026-12-24_00:00:00", "GRID_ID": 2}}, leitor()(c, n)[1]), SEDES)

    def test_texto(self):
        s = por_nome(municipios.gerar(T0, leitor(), SEDES))["Santarém"]
        self.assertRegex(municipios.linha_do_dia(s["dias"][0]), r"^sexta, 25/12: 10 a 33 °C, umidade de \d+ a \d+%, chuva 48,0 mm, vento até 11 km/h$")
        self.assertIn("domingo, 27/12 (só 21 h do dia): ", municipios.linha_do_dia(s["dias"][2]))
        self.assertIn("24/12 21h: 31,0 °C, umidade", municipios.texto_municipio(T0, s))
        self.assertIn("Rodada: 25/12/2026 00 UTC (24/12, 21h de Brasília)", municipios.texto_resumo(T0, [s]))


class NaRodada(Temp):
    def setUp(self):
        super().setUp()
        self.pasta = os.path.join(previsao.PASTA, "wrf", "2026122500")
        os.makedirs(self.pasta)

    def rodar(self, st, publicar):
        with mock.patch.object(wrf, "tem_conta", lambda: True), mock.patch.object(municipios, "publicar", publicar):
            return previsao.municipios_andar(st)

    def test_arquivos_e_indice(self):
        st = {"feitas": ["2026122500"]}
        r = self.rodar(st, lambda t, p, f=municipios.publicar: f(t, p, leitor(), SEDES))
        self.assertEqual(r, "2026122500 publicada")
        nomes = sorted(os.listdir(os.path.join(self.pasta, "municipios")))
        self.assertEqual(len(nomes), 2 + 3 * 4)
        ler = lambda n: json.load(open(os.path.join(self.pasta, "municipios", n)))  # noqa: E731
        self.assertEqual(ler("santarem.json"), ler("1506807.json"))
        self.assertNotIn("horas", ler("resumo.json")["municipios"][0])
        self.assertEqual((ler("resumo.json")["rodada"], ler("resumo.json")["valida_ate"]), ("2026-12-25T00:00Z", "2026-12-28T00:00Z"))
        self.assertEqual(previsao.montar_indice({"wrf": st}, T0)["modelos"]["wrf"]["municipios"], "2026122500")
        # Já publicada: não refaz.
        self.assertIsNone(self.rodar(st, mock.Mock(side_effect=AssertionError)))

    def test_falha_nao_publica_e_espera_antes_de_repetir(self):
        st = {"feitas": ["2026122500"]}
        with self.assertRaises(RuntimeError):
            self.rodar(st, mock.Mock(side_effect=RuntimeError("caiu")))
        self.assertNotIn("municipios", previsao.montar_indice({"wrf": st}, T0)["modelos"]["wrf"])
        self.assertIn("esperando", self.rodar(st, mock.Mock(side_effect=AssertionError)))


if __name__ == "__main__":
    unittest.main()
