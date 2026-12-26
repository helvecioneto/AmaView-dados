"""
Previsão do WRF da UFOPA por sede municipal: os arquivos por trás de https://amaview.org/previsoes.

- **Municípios**: todas as sedes dentro da grade interna do WRF (d02, 3 km) e, pela de 9 km (d01), as
  do Oeste do Pará que ficam fora dela (`PELA_GRADE_DE_9_KM`). Cada uma diz de que grade veio.
- **Célula**: a do modelo mais próxima da sede, sem interpolar. Muita sede fica na beira do rio e cai
  numa célula de água, que tem outra temperatura; aí vale a célula de TERRA mais próxima (`celula.ajustada`).
- **Horário**: de hora em hora, no fuso do município (Amazonas UTC−4, Pará e Amapá UTC−3). O dia é o civil
  desse fuso; os que a rodada cobre só em parte saem com `completo: false`, ou não saem (`MINIMO_DO_DIA_H`).
- **Saída**: `<rodada>/municipios/` com `resumo.{json,txt}` (os dias de todos) e um `.json` e um `.txt` por
  município, pelo nome e pelo código do IBGE. A pasta entra de uma vez, pronta.
"""
import json
import math
import os
import re
import shutil
import unicodedata
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone

import wrf

SEDES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "rastreio-cidades", "sedes.geojson")
INTERNA = "d02"
KM = {"d01": 9, "d02": 3}
# Jacareacanga e Novo Progresso: Oeste do Pará, ao sul da grade interna.
PELA_GRADE_DE_9_KM = ("1503754", "1505031")
HORAS = 72
MINIMO_DO_DIA_H = 12
# Terra mais longe que isto da sede já não é a cidade: fica a célula de água, e o arquivo diz.
TERRA_ATE_KM = 15
PARALELO = 4
FUSO = {"AM": -4, "RR": -4, "RO": -4, "MT": -4, "AC": -5}
SEMANA = ("segunda", "terça", "quarta", "quinta", "sexta", "sábado", "domingo")
MODELO = "WRF, LabMet/UFOPA, a partir do GFS (NOAA)"
DESCRICAO = "Previsões numéricas do tempo, geradas por modelo, para as sedes dos municípios."
UNIDADES = {
    "temperatura": "°C, a 2 m",
    "umidade": "%, relativa, a 2 m",
    "chuva": "mm; na hora, o acumulado da hora que termina nela; no dia, o total",
    "vento": "km/h, a 10 m; no dia, o maior valor horário (não é rajada)",
    "vento_direcao": "graus, de onde o vento vem (0 = norte, 90 = leste)",
}


def apelido(nome: str) -> str:
    """O nome no endereço: 'Óbidos' → 'obidos', 'Mojuí dos Campos' → 'mojui-dos-campos'."""
    s = unicodedata.normalize("NFD", nome.lower()).encode("ascii", "ignore").decode()
    return re.sub(r"[^a-z0-9]+", "-", s).strip("-")


def ler_sedes(caminho: str = SEDES) -> list[dict]:
    with open(caminho) as f:
        fs = json.load(f)["features"]
    return [
        {"codigo_ibge": str(x["properties"]["cd_mun"]), "municipio": x["properties"]["nome"], "uf": x["properties"]["uf"],
         "lon": x["geometry"]["coordinates"][0], "lat": x["geometry"]["coordinates"][1]}
        for x in fs
    ]


def distancia_km(lat, lon, lats, lons):
    import numpy as np

    dy = (lats - lat) * 111.2
    dx = (lons - lon) * 111.2 * math.cos(math.radians(lat))
    return np.hypot(dx, dy)


def celula(sede: dict, lats, lons, terra) -> dict | None:
    """A célula da sede (`i`, `j`), a de terra mais próxima se a dela é de água; None fora da grade."""
    import numpy as np

    d = distancia_km(sede["lat"], sede["lon"], lats, lons)
    i, j = np.unravel_index(d.argmin(), d.shape)
    # A mais próxima na borda: a sede está fora da grade (ou rente a ela, onde o modelo não vale).
    if i in (0, d.shape[0] - 1) or j in (0, d.shape[1] - 1):
        return None
    ajustada = False
    if terra[i, j] < 0.5:
        so_terra = np.where(terra >= 0.5, d, np.inf)
        if so_terra.min() <= TERRA_ATE_KM:
            i, j = np.unravel_index(so_terra.argmin(), d.shape)
            ajustada = True
    return {
        "i": int(i), "j": int(j), "lat": round(float(lats[i, j]), 4), "lon": round(float(lons[i, j]), 4),
        "distancia_km": round(float(d[i, j]), 1), "terra": bool(terra[i, j] >= 0.5), "ajustada": ajustada,
    }


def ler_grade(t: datetime, dominio: str, sedes: list[dict], ler) -> list[tuple[dict, dict, list]]:
    """[(sede, célula, [(temperatura, umidade, u, v, chuva acumulada) por hora])] das sedes dentro do domínio."""
    pasta = f"{wrf.PASTA}/{t:%Y%m%d%H}"

    def um(h, extras=()):
        nome = wrf.arquivo(t, h, dominio)
        cab, c = ler(f"{pasta}/{nome}", wrf.CAMPOS + extras)
        wrf.conferir(cab, c, nome, t, dominio)
        return c

    def nos_pontos(c):
        ur = wrf.umidade(c["T2"], c["Q2"], c["PSFC"])
        acum = c["RAINC"] + c["RAINNC"] + c["RAINSH"]
        return [tuple(float(g[p["i"], p["j"]]) for g in (c["T2"] - 273.15, ur, c["U10"], c["V10"], acum)) for _, p in dentro]

    c0 = um(0, ("XLAT", "XLONG", "LANDMASK"))
    dentro = [(s, p) for s in sedes if (p := celula(s, c0["XLAT"], c0["XLONG"], c0["LANDMASK"]))]
    with ThreadPoolExecutor(PARALELO) as ex:
        horas = [nos_pontos(c0), *ex.map(lambda h: nos_pontos(um(h)), range(1, HORAS + 1))]
    return [(s, p, [h[k] for h in horas]) for k, (s, p) in enumerate(dentro)]


def montar(t: datetime, dominio: str, sede: dict, cel: dict, serie: list) -> dict:
    """O município pronto: os dias e as horas, no fuso dele."""
    desloc = FUSO.get(sede["uf"], -3)
    fuso = timezone(timedelta(hours=desloc))
    inicio = t.replace(tzinfo=timezone.utc)
    horas = []
    for h, (temp, ur, u, v, acum) in enumerate(serie):
        horas.append({
            "hora": (inicio + timedelta(hours=h)).astimezone(fuso).isoformat(timespec="minutes"),
            "temperatura": round(temp, 1),
            "umidade": round(ur),
            # A primeira hora da rodada não tem intervalo antes dela: sem dado, que não é zero.
            "chuva": None if h == 0 else round(max(acum - serie[h - 1][4], 0.0), 1),
            "vento": round(math.hypot(u, v) * 3.6, 1),
            "vento_direcao": round(math.degrees(math.atan2(-u, -v))) % 360,
        })
    dias = []
    dia = inicio.astimezone(fuso).replace(hour=0)
    while (a := round((dia - inicio).total_seconds() / 3600)) < HORAS:
        de, ate = max(a, 0), min(a + 24, HORAS)
        if ate - de >= MINIMO_DO_DIA_H:
            q = horas[de:ate]
            dias.append({
                "data": f"{dia:%Y-%m-%d}",
                "completo": ate - de == 24,
                "horas_previstas": ate - de,
                "temperatura_min": min(x["temperatura"] for x in q),
                "temperatura_max": max(x["temperatura"] for x in q),
                "umidade_min": min(x["umidade"] for x in q),
                "umidade_max": max(x["umidade"] for x in q),
                "chuva": round(max(serie[ate][4] - serie[de][4], 0.0), 1),
                "vento_max": max(x["vento"] for x in q),
            })
        dia += timedelta(days=1)
    return {
        **{k: sede[k] for k in ("codigo_ibge", "municipio", "uf")},
        "id": sede["id"],
        "fuso": f"-{-desloc:02d}:00",
        "sede": {"lat": sede["lat"], "lon": sede["lon"]},
        "grade_km": KM[dominio],
        "celula": {k: cel[k] for k in ("lat", "lon", "distancia_km", "terra", "ajustada")},
        "dias": dias,
        "horas": horas,
    }


# ---------------------------------------------------------------------------
# Texto


def numero(x: float, casas: int = 1) -> str:
    return f"{x:.{casas}f}".replace(".", ",")


def linha_do_dia(d: dict) -> str:
    dt = datetime.strptime(d["data"], "%Y-%m-%d")
    parcial = "" if d["completo"] else f" (só {d['horas_previstas']} h do dia)"
    return (
        f"{SEMANA[dt.weekday()]}, {dt:%d/%m}{parcial}: {d['temperatura_min']:.0f} a {d['temperatura_max']:.0f} °C, "
        f"umidade de {d['umidade_min']} a {d['umidade_max']}%, chuva {numero(d['chuva'])} mm, vento até {d['vento_max']:.0f} km/h"
    )


def abertura(t: datetime) -> str:
    brasilia = t.replace(tzinfo=timezone.utc).astimezone(timezone(timedelta(hours=-3)))
    return f"Modelo: {MODELO}\nRodada: {t:%d/%m/%Y %H} UTC ({brasilia:%d/%m, %H}h de Brasília)\n{DESCRICAO}\n"


def texto_resumo(t: datetime, ms: list[dict]) -> str:
    partes = ["PREVISÃO DO TEMPO POR MUNICÍPIO\n" + abertura(t)]
    for m in ms:
        partes.append(f"{m['municipio']} ({m['uf']})\n" + "".join(f"  {linha_do_dia(d)}\n" for d in m["dias"]))
    return "\n".join(partes)


def texto_municipio(t: datetime, m: dict) -> str:
    linhas = [f"PREVISÃO DO TEMPO: {m['municipio']} ({m['uf']})\n{abertura(t)}Grade do modelo: {m['grade_km']} km\n"]
    linhas += [linha_do_dia(d) for d in m["dias"]]
    linhas.append(f"\nHora a hora (UTC{m['fuso']})")
    for h in m["horas"]:
        chuva = "sem dado" if h["chuva"] is None else f"{numero(h['chuva'])} mm"
        linhas.append(
            f"{h['hora'][8:10]}/{h['hora'][5:7]} {h['hora'][11:13]}h: {numero(h['temperatura'])} °C, umidade {h['umidade']}%, "
            f"chuva {chuva}, vento {h['vento']:.0f} km/h de {h['vento_direcao']}°"
        )
    return "\n".join(linhas) + "\n"


# ---------------------------------------------------------------------------
# A rodada


def gerar(t: datetime, ler=wrf.ler_arquivo, sedes: list[dict] | None = None) -> list[dict]:
    """Os municípios da rodada, em ordem de estado (Pará primeiro) e nome."""
    sedes = ler_sedes() if sedes is None else sedes
    lidos = [(INTERNA, *x) for x in ler_grade(t, INTERNA, sedes, ler)]
    if not lidos:
        raise ValueError("nenhuma sede dentro da grade interna do WRF")
    tem = {s["codigo_ibge"] for _, s, _, _ in lidos}
    if fora := [s for s in sedes if s["codigo_ibge"] in PELA_GRADE_DE_9_KM and s["codigo_ibge"] not in tem]:
        lidos += [(wrf.DOMINIO, *x) for x in ler_grade(t, wrf.DOMINIO, fora, ler)]
    lidos.sort(key=lambda x: (x[1]["uf"] != "PA", x[1]["uf"], apelido(x[1]["municipio"])))
    nomes = [apelido(s["municipio"]) for _, s, _, _ in lidos]
    out = []
    for (dominio, s, cel, serie), n in zip(lidos, nomes):
        # Dois municípios com o mesmo nome: a UF entra no endereço.
        s = {**s, "id": n if nomes.count(n) == 1 else f"{n}-{s['uf'].lower()}"}
        out.append(montar(t, dominio, s, cel, serie))
    return out


def publicar(t: datetime, pasta_da_rodada: str, ler=wrf.ler_arquivo, sedes: list[dict] | None = None) -> int:
    """Escreve `<rodada>/municipios/` de uma vez; devolve quantos municípios saíram."""
    ms = gerar(t, ler, sedes)
    geral = {
        "versao": 1,
        "modelo": MODELO,
        "descricao": DESCRICAO,
        "rodada": f"{t:%Y-%m-%dT%H:%MZ}",
        "valida_ate": f"{t + timedelta(hours=HORAS):%Y-%m-%dT%H:%MZ}",
        "unidades": UNIDADES,
    }
    final = os.path.join(pasta_da_rodada, "municipios")
    temp = f"{final}.parcial"
    shutil.rmtree(temp, ignore_errors=True)
    os.makedirs(temp)

    def escrever(nome: str, dado) -> None:
        with open(os.path.join(temp, nome), "w", encoding="utf-8") as f:
            f.write(dado if isinstance(dado, str) else json.dumps(dado, ensure_ascii=False, separators=(",", ":")))

    escrever("resumo.json", {**geral, "municipios": [{k: v for k, v in m.items() if k != "horas"} for m in ms]})
    escrever("resumo.txt", texto_resumo(t, ms))
    for m in ms:
        for nome in (m["id"], m["codigo_ibge"]):
            escrever(f"{nome}.json", {**geral, **m})
            escrever(f"{nome}.txt", texto_municipio(t, m))
    shutil.rmtree(final, ignore_errors=True)
    os.replace(temp, final)
    return len(ms)
