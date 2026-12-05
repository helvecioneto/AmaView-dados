#!/usr/bin/env python3
"""
Cidades na previsão do rastreio de nuvens (AmaView): cruza os contornos que o
pyForTraCC publica (`/var/cache/amaview-fortracc/fortracc/v3`, só leitura) com
as sedes dos municípios da Amazônia Legal e publica uma lista pequena — o que o
painel "Rastreio e previsão" mostra, como a lista dos "Últimos focos".

- **Só leitura do rastreio.** O pyForTraCC (container `pyfortracc_ir`) não é
  tocado: este script lê o índice e os dois GeoJSON do horário mais novo que tem
  previsão e escreve só na própria pasta.
- **Por sede.** Uma cidade entra quando o ponto da sede municipal (IBGE, o
  mesmo `sedes.geojson` do app) fica dentro de um contorno de sistema (primeiro
  limiar, 235 K): observado agora (`h = 0`) ou previsto (`h` = antecedência em
  minutos). `nuc` diz se, em algum desses momentos, o ponto também fica dentro
  de um núcleo (segundo limiar, 210 K); `nuc_prev`, o mesmo só nos previstos
  (o site mostra a lista da previsão). Nada é recalculado: o contorno é o que o
  pyForTraCC publicou.
- **Só biblioteca padrão.** Roda no Python da máquina, em menos de 1 s por
  horário; o timer olha a cada 2 min e `precisa` decide se há horário novo.

Saída (abaixo de CIDADES_PUBLICA, servida pelo nginx em /rastreio-cidades/vN/):

  rastreio-cidades/v1/ultima.json            a lista do horário mais novo (o app lê a cada minuto)
  rastreio-cidades/v1/AAAADDDHHMM.json       a mesma lista de cada horário, por 48 h

AAAADDDHHMM é o carimbo do quadro do rastreio (o mesmo nome dos GeoJSON dele).

  cidades.py              uma rodada
  cidades.py precisa      sai 0 se há horário novo, 1 se não (ExecCondition)
"""
import json
import os
import pathlib
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

VERSAO = 1
AQUI = pathlib.Path(__file__).resolve().parent
FORTRACC = pathlib.Path(os.environ.get("CIDADES_FORTRACC", "/var/cache/amaview-fortracc/fortracc/v3"))
PUBLICA = pathlib.Path(os.environ.get("CIDADES_PUBLICA", "/var/cache/amaview-rastreio-cidades")) / "rastreio-cidades" / f"v{VERSAO}"
SEDES = pathlib.Path(os.environ.get("CIDADES_SEDES", str(AQUI / "sedes.geojson")))
JANELA = timedelta(hours=48)


# ---------------------------------------------------------------------------
# Geometria
# ---------------------------------------------------------------------------

def aneis(geometria):
    """Polígonos de uma geometria GeoJSON, cada um uma lista de anéis (o 1º é a borda, os outros, buracos)."""
    if not geometria:
        return []
    tipo, coords = geometria.get("type"), geometria.get("coordinates") or []
    if tipo == "Polygon":
        return [coords]
    if tipo == "MultiPolygon":
        return list(coords)
    return []


def caixa(poligono):
    xs = [p[0] for p in poligono[0]]
    ys = [p[1] for p in poligono[0]]
    return (min(xs), min(ys), max(xs), max(ys))


def no_anel(x, y, anel):
    """Ponto no anel (par-ímpar)."""
    dentro = False
    n = len(anel)
    j = n - 1
    for i in range(n):
        xi, yi = anel[i][0], anel[i][1]
        xj, yj = anel[j][0], anel[j][1]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            dentro = not dentro
        j = i
    return dentro


def no_poligono(x, y, poligono):
    if not poligono or not no_anel(x, y, poligono[0]):
        return False
    return not any(no_anel(x, y, buraco) for buraco in poligono[1:])


class Contorno:
    __slots__ = ("props", "poligonos")

    def __init__(self, props, geometria):
        self.props = props
        self.poligonos = [(caixa(p), p) for p in aneis(geometria) if p and len(p[0]) >= 4]

    def contem(self, x, y):
        for (x0, y0, x1, y1), p in self.poligonos:
            if x0 <= x <= x1 and y0 <= y <= y1 and no_poligono(x, y, p):
                return True
        return False


# ---------------------------------------------------------------------------
# Entrada
# ---------------------------------------------------------------------------

def ler_json(caminho):
    with open(caminho, encoding="utf-8") as f:
        return json.load(f)


def carregar_sedes(caminho=None):
    sedes = []
    for f in ler_json(caminho or SEDES).get("features", []):
        p, g = f.get("properties") or {}, f.get("geometry") or {}
        if g.get("type") != "Point" or not p.get("cd_mun"):
            continue
        lon, lat = g["coordinates"][:2]
        sedes.append({
            "cd": str(p["cd_mun"]),
            "nome": p.get("nome") or "",
            "uf": p.get("uf") or "",
            "pop": p.get("pop") if isinstance(p.get("pop"), int) else None,
            "cap": p.get("capital") is True,
            "lon": lon,
            "lat": lat,
        })
    return sedes


def quadro_mais_novo_com_previsao(indice):
    """O carimbo do horário mais novo que tem previsão publicada, ou None."""
    com = [q for q in indice.get("quadros", []) if q.get("prev") is True and isinstance(q.get("c"), str)]
    return max(com, key=lambda q: q["c"])["c"] if com else None


def momento(c):
    """Carimbo AAAADDDHHMM (dia do ano) → datetime UTC."""
    return datetime.strptime(c, "%Y%j%H%M").replace(tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Cruzamento
# ---------------------------------------------------------------------------

def contornos(observado, previsto, limiares):
    """{h: ([sistemas], [núcleos])}: h = 0 é o observado; os outros, as antecedências."""
    sistema = limiares[0] if limiares else None
    nucleo = limiares[1] if len(limiares) > 1 else None
    por_h = {}

    def guardar(h, props, geometria):
        lim = props.get("lim")
        s, n = por_h.setdefault(h, ([], []))
        if lim == sistema:
            s.append(Contorno(props, geometria))
        elif lim == nucleo:
            n.append(Contorno(props, geometria))

    for f in (observado or {}).get("features", []):
        p = f.get("properties") or {}
        if p.get("k") == "c":
            guardar(0, p, f.get("geometry"))
    for f in (previsto or {}).get("features", []):
        p = f.get("properties") or {}
        if p.get("k") == "p" and isinstance(p.get("h"), (int, float)) and p["h"] > 0:
            guardar(int(p["h"]), p, f.get("geometry"))
    return por_h


def cruzar(sedes, por_h):
    """Cidades cuja sede fica dentro de algum contorno de sistema, do primeiro momento para o último."""
    cidades = []
    momentos = sorted(por_h)
    for s in sedes:
        x, y = s["lon"], s["lat"]
        hs, primeiro, nuc, nuc_prev = [], None, False, False
        for h in momentos:
            sistemas, nucleos = por_h[h]
            achado = next((c for c in sistemas if c.contem(x, y)), None)
            if achado is None:
                continue
            hs.append(h)
            if primeiro is None:
                primeiro = achado.props
            if (not nuc or (h > 0 and not nuc_prev)) and any(c.contem(x, y) for c in nucleos):
                nuc = True
                nuc_prev = nuc_prev or h > 0
        if not hs:
            continue
        cidade = {
            "cd": s["cd"], "nome": s["nome"], "uf": s["uf"],
            "lon": s["lon"], "lat": s["lat"],
            "h": hs[0], "hs": hs, "nuc": nuc, "nuc_prev": nuc_prev,
            "uid": primeiro.get("uid"),
            "tmin": primeiro.get("tmin"),
        }
        if s["cap"]:
            cidade["cap"] = True
        if s["pop"] is not None:
            cidade["pop"] = s["pop"]
        cidades.append(cidade)
    # Primeiro as que estão sob um sistema agora, depois pela hora de chegada; na mesma hora, as maiores.
    cidades.sort(key=lambda c: (c["h"], -(c.get("pop") or 0), c["nome"]))
    return cidades


def montar(indice, c, observado, previsto, sedes, agora=None):
    limiares = [v for v in indice.get("limiares_K", []) if isinstance(v, (int, float))]
    prev = indice.get("previsao") or {}
    passos, passo = prev.get("passos"), prev.get("passo_min")
    antecedencias = [(i + 1) * passo for i in range(passos)] if isinstance(passos, int) and isinstance(passo, (int, float)) else []
    cidades = cruzar(sedes, contornos(observado, previsto, limiares))
    return {
        "versao": VERSAO,
        "gerado": (agora or datetime.now(timezone.utc)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "c": c,
        "t": momento(c).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "fonte": "pyForTraCC sobre o GOES-19 (canal 13) · sedes municipais do IBGE",
        "metodo": prev.get("metodo"),
        "limiares_K": limiares,
        "antecedencias": antecedencias,
        "n": len(cidades),
        "cidades": cidades,
    }


# ---------------------------------------------------------------------------
# Saída
# ---------------------------------------------------------------------------

def gravar(caminho, dado):
    """Escreve por arquivo temporário e troca (o nginx nunca lê um arquivo pela metade)."""
    caminho.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=caminho.parent, prefix=".tmp-", suffix=".json")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(dado, f, ensure_ascii=False, separators=(",", ":"))
        os.chmod(tmp, 0o644)
        os.replace(tmp, caminho)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise


def podar(pasta, agora):
    for arq in pasta.glob("[0-9]" * 11 + ".json"):
        try:
            if agora - momento(arq.stem) > JANELA:
                arq.unlink()
        except ValueError:
            continue


def publicado():
    try:
        return ler_json(PUBLICA / "ultima.json").get("c")
    except (OSError, ValueError):
        return None


def precisa():
    try:
        c = quadro_mais_novo_com_previsao(ler_json(FORTRACC / "indice.json"))
    except (OSError, ValueError):
        return False
    return c is not None and c != publicado()


def rodada():
    inicio = time.monotonic()
    indice = ler_json(FORTRACC / "indice.json")
    c = quadro_mais_novo_com_previsao(indice)
    if c is None:
        print("rodada: o rastreio ainda não tem horário com previsão")
        return 0
    try:
        observado = ler_json(FORTRACC / "quadros" / f"{c}.geojson")
        previsto = ler_json(FORTRACC / "previsao" / f"{c}.geojson")
    except FileNotFoundError:
        # O índice às vezes chega antes dos arquivos do horário: a próxima rodada pega.
        print(f"rodada: {c} ainda sem os arquivos do rastreio")
        return 0
    dado = montar(indice, c, observado, previsto, carregar_sedes())
    gravar(PUBLICA / f"{c}.json", dado)
    gravar(PUBLICA / "ultima.json", dado)
    podar(PUBLICA, datetime.now(timezone.utc))
    agora = sum(1 for x in dado["cidades"] if x["h"] == 0)
    print(f"rodada: {c} · {dado['n']} cidades ({agora} sob um sistema agora) · {time.monotonic() - inicio:.2f} s")
    return 0


if __name__ == "__main__":
    if sys.argv[1:] == ["precisa"]:
        sys.exit(0 if precisa() else 1)
    sys.exit(rodada())
