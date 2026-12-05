"""
Varreduras do radar de Santarém (SIPAM `sbsn` e REDEMET `rdsn`) numa grade
comum, prontas para o pyForTraCC.

O que este módulo faz, em ordem:

1. **Lê o PNG como a fonte publica.** Cada cor vira o que ela significa:
   - SIPAM: uma das 21 classes da refletividade máxima (15–25 dBZ, 25–30…).
     O PNG não diz o valor, só a classe;
   - REDEMET: o valor, numa escala contínua de 0,5 dBZ (150 cores).
2. **Filtra o ruído com o filtro do site** (`src/radar/filtro.ts`, mesmos
   parâmetros e o mesmo mapa de eco fixo, exportados em `constantes.json.gz`
   por `exportar_constantes.ts`): o eco fixo sobre a cidade, os salpicos e a
   floração somem; a chuva fica. É o mesmo eco que o mapa do AmaView mostra.
   Testado contra o TypeScript em `test_radar.py`.
3. **Leva para a grade comum** de 0,01° (~1,1 km) em lat/lon, recortada no
   alcance do SIPAM (239,48 km do radar), a mesma para as duas fontes:
   - SIPAM (pixel de 0,5 km): o maior valor dos pixels que caem em cada ponto
     (é a refletividade máxima; uma célula forte pequena não some);
   - REDEMET (pixel de 2 km): o pixel que contém o centro de cada ponto.
4. **Valor de cada classe do SIPAM para os limiares** 20, 35 e 40 dBZ: a
   classe que contém o limiar entra nele (decisão do usuário em 05/12/2026).
   A classe 15–25 vale 20; a 33–36 vale 35; a 39–42 vale 40; as outras, o
   piso da classe. Na REDEMET os limiares valem exatos. A ficha mostra a
   faixa da classe quando o quadro é do SIPAM (`faixa_da_classe`).

Georreferência (ver docs/radar.md do AmaView): os dois PNGs são grades
azimutais equidistantes (AEQD) centradas no radar, numa esfera de 6371 km.
SIPAM: 954 px de 502,05 m. REDEMET: 400 px de 2 km (meia largura 400 km).

Só numpy, scipy e Pillow (os três estão na imagem `pyfortracc_ir`).
"""
import gzip
import json
import pathlib

import numpy as np

AQUI = pathlib.Path(__file__).resolve().parent
R_TERRA = 6371000.0

SIPAM, REDEMET = 'sipam', 'redemet'
# Limiares do rastreio (dBZ) e o mínimo de pontos da grade por sistema.
LIMIARES = (20.0, 35.0, 40.0)

# Grade comum: pontos de 0,01° em volta do radar de Santarém, bordas em
# centésimos de grau. 434 × 434 pontos cobrem o círculo de 239,48 km.
PASSO = 0.01
LON_MIN, LAT_MIN = -56.97, -4.60
NX = NY = 434
LON_MAX, LAT_MAX = round(LON_MIN + NX * PASSO, 2), round(LAT_MIN + NY * PASSO, 2)
# Alcance do SIPAM (meia largura do PNG de 954 px): fora dele é "sem dado"
# também na REDEMET, que alcança 400 km — o domínio não muda com a fonte.
ALCANCE_M = 954 * 502.0545073375262 / 2

# Codificação de um quadro da grade num byte por ponto (um .bin de 184 KB):
#   0 = sem eco (inclusive o ruído filtrado), 255 = sem dado (fora do alcance),
#   1–254 = (dBZ + 32) × 2, de −31,5 a 95 dBZ em passos de 0,5.
SEM_ECO, SEM_DADO = 0, 255


def constantes():
    if not hasattr(constantes, 'c'):
        with gzip.open(AQUI / 'constantes.json.gz', 'rt') as f:
            constantes.c = json.load(f)
    return constantes.c


# --------------------------------------------------------------- classes
def classes():
    """[(min, max)] das 21 classes do SIPAM (dBZ), na ordem do PNG."""
    return [tuple(c) for c in constantes()['classes']]


def valor_da_classe():
    """Valor (dBZ) de cada classe do SIPAM no campo do rastreio (ver o item 4 do módulo)."""
    out = []
    for lo, hi in classes():
        dentro = [t for t in LIMIARES if lo < t < hi]
        out.append(max(dentro) if dentro else float(lo))
    return np.asarray(out, np.float32)


def faixa_da_classe(valor):
    """(min, max) da classe do SIPAM cujo valor no campo é `valor`, ou None."""
    for (lo, hi), v in zip(classes(), valor_da_classe()):
        if abs(float(v) - float(valor)) < 1e-3:
            return lo, hi
    return None


def _empacotar(hexes):
    return np.asarray([int(h.lstrip('#'), 16) for h in hexes], np.int64)


def ler_png(path, fonte):
    """
    (classe, valor) de cada pixel do PNG: `classe` int8 com a classe do SIPAM
    (−1 sem eco, −2 cor fora da paleta) e `valor` float32 em dBZ (NaN sem eco).
    """
    from PIL import Image

    with Image.open(path) as im:
        rgba = np.asarray(im.convert('RGBA'))
    eco = rgba[..., 3] > 0
    cor = (rgba[..., 0].astype(np.int64) << 16) | (rgba[..., 1].astype(np.int64) << 8) | rgba[..., 2]
    c = constantes()
    paleta = _empacotar(c[fonte]['cores'])
    ordem = np.argsort(paleta)
    pos = np.searchsorted(paleta[ordem], cor)
    pos = np.clip(pos, 0, len(paleta) - 1)
    casou = paleta[ordem][pos] == cor
    indice = np.where(casou, ordem[pos], -1)
    classe = np.full(cor.shape, -1, np.int8)
    valor = np.full(cor.shape, np.nan, np.float32)
    if fonte == SIPAM:
        cls = indice
        val = np.where(indice >= 0, valor_da_classe()[np.clip(indice, 0, None)], np.nan)
    else:
        cls = np.where(indice >= 0, np.asarray(c[REDEMET]['classe'], np.int8)[np.clip(indice, 0, None)], -1)
        val = np.where(indice >= 0, indice * float(c[REDEMET]['passo']), np.nan)
    classe[eco] = np.where(casou[eco], cls[eco], -2)
    valor[eco] = np.where(casou[eco], val[eco], np.nan)
    return classe, valor


# ---------------------------------------------------------------- filtro
def _nivel_do_eco_fixo(fonte, lado):
    m = constantes()[fonte]['eco_fixo']
    if m['lado'] != lado:
        return None
    nivel = np.asarray(m['nivel'], np.int8).reshape(m['colunas'], m['colunas'])
    b = m['bloco']
    return np.repeat(np.repeat(nivel, b, 0), b, 1)[:lado, :lado]


def _tamanho_minimo(params, m):
    v = np.inf
    for k, px in params['tamanhoMinimo']:
        if m >= k:
            v = px
    return v


def filtrar(classe, fonte):
    """
    Máscara dos pixels que ficam (o resto é ruído), como `filtrarRuido` do
    site: eco fixo suspeito, núcleos 8-conexos com tamanho mínimo pela classe
    e compacidade, e a franja de eco fraco até `franja` passos pelo eco.
    """
    from scipy import ndimage

    p = constantes()[fonte]['filtro']
    fraco = p['fraco']
    h, w = classe.shape
    nivel = _nivel_do_eco_fixo(fonte, w) if h == w else None
    suspeito = np.zeros(classe.shape, bool)
    if nivel is not None:
        suspeito = (classe >= 0) & (nivel >= 0) & (classe <= nivel)
    forte = classe > fraco
    rotulo, n = ndimage.label(forte, structure=np.ones((3, 3), bool))
    manter = np.zeros(classe.shape, bool)
    if n:
        bom = forte & ~suspeito
        # Interno: os 4 vizinhos retos (dentro da imagem) fortes e não suspeitos.
        viz = np.zeros(classe.shape, np.int8)
        viz[:, :-1] += bom[:, 1:]
        viz[:, 1:] += bom[:, :-1]
        viz[:-1, :] += bom[1:, :]
        viz[1:, :] += bom[:-1, :]
        interno = bom & (viz == 4)
        ids = np.arange(1, n + 1)
        total = ndimage.sum_labels(forte, rotulo, ids)
        bons = ndimage.sum_labels(bom, rotulo, ids)
        internos = ndimage.sum_labels(interno, rotulo, ids)
        max_bom = ndimage.maximum(np.where(bom, classe, -1), rotulo, ids)
        decisao = np.zeros(n + 1, np.uint8)
        for i in range(n):
            fica = bons[i] > 0 and bons[i] >= _tamanho_minimo(p, max_bom[i])
            if fica and bons[i] >= 16 and \
                    internos[i] < p['compacidade'] * min(1, bons[i] / p['compacidadeAte']) * bons[i]:
                fica = False
            if fica:
                decisao[i + 1] = 3 if bons[i] >= p['dominio'] * total[i] else 1
        d = decisao[rotulo]
        manter = forte & np.where(suspeito, (d & 2) > 0, (d & 1) > 0)
    # Franja: eco fraco não suspeito ligado a um núcleo que ficou, em largura,
    # alternando vizinhança de 8 (passo ímpar) e de 4 (par).
    candidato = (classe >= 0) & (classe <= fraco) & ~suspeito
    oito, quatro = np.ones((3, 3), bool), ndimage.generate_binary_structure(2, 1)
    frente = manter.copy()
    for passo in range(1, p['franja'] + 1):
        if not frente.any():
            break
        novo = ndimage.binary_dilation(frente, oito if passo % 2 else quatro) & candidato & ~manter
        manter |= novo
        frente = novo
    return manter


# ------------------------------------------------------------- geometria
def aeqd_para_lonlat(x, y, lon0, lat0):
    """Inversa da AEQD esférica: metros → graus."""
    phi0, lam0 = np.radians(lat0), np.radians(lon0)
    rho = np.hypot(x, y)
    c = rho / R_TERRA
    with np.errstate(invalid='ignore', divide='ignore'):
        lat = np.arcsin(np.cos(c) * np.sin(phi0) + np.where(rho > 0, y * np.sin(c) * np.cos(phi0) / rho, 0))
    lon = lam0 + np.arctan2(x * np.sin(c), rho * np.cos(phi0) * np.cos(c) - y * np.sin(phi0) * np.sin(c))
    return np.degrees(lon), np.degrees(lat)


def lonlat_para_aeqd(lon, lat, lon0, lat0):
    """AEQD esférica: graus → metros."""
    phi0, lam0 = np.radians(lat0), np.radians(lon0)
    phi, dlam = np.radians(lat), np.radians(lon) - lam0
    cosc = np.clip(np.sin(phi0) * np.sin(phi) + np.cos(phi0) * np.cos(phi) * np.cos(dlam), -1, 1)
    c = np.arccos(cosc)
    with np.errstate(invalid='ignore', divide='ignore'):
        k = np.where(c > 0, c / np.sin(c), 1.0)
    x = R_TERRA * k * np.cos(phi) * np.sin(dlam)
    y = R_TERRA * k * (np.cos(phi0) * np.sin(phi) - np.sin(phi0) * np.cos(phi) * np.cos(dlam))
    return x, y


def _origem(fonte):
    """(lon0, lat0, meia largura em m, lado em px) do PNG de cada fonte."""
    c = constantes()
    if fonte == SIPAM:
        lon0, lat0 = c[SIPAM]['centro']
        return lon0, lat0, 954 * c[SIPAM]['pixelM'] / 2, 954
    # Centro e meia largura do manifesto da REDEMET (rdsn), medidos em 18/11/2026.
    return -54.798889, -2.429722, 400000.0, 400


def centros_da_grade():
    """lon, lat (NY × NX) do centro de cada ponto, com a linha 0 AO SUL (como o pyForTraCC conta)."""
    lon = LON_MIN + (np.arange(NX) + 0.5) * PASSO
    lat = LAT_MIN + (np.arange(NY) + 0.5) * PASSO
    return np.meshgrid(lon, lat)


def dentro_do_alcance():
    lon, lat = centros_da_grade()
    c = constantes()[SIPAM]['centro']
    x, y = lonlat_para_aeqd(lon, lat, c[0], c[1])
    return np.hypot(x, y) <= ALCANCE_M


def tabela(fonte, lado):
    """
    Índice de reamostragem, calculado uma vez por fonte:
      - SIPAM: para cada pixel do PNG, o ponto da grade (plano) onde ele cai, ou −1;
      - REDEMET: para cada ponto da grade (plano), o pixel do PNG (plano), ou −1.
    """
    chave = (fonte, lado)
    cache = tabela.__dict__.setdefault('cache', {})
    if chave in cache:
        return cache[chave]
    lon0, lat0, meia, lado_nominal = _origem(fonte)
    if lado != lado_nominal:
        raise ValueError(f'PNG de {lado} px; esperado {lado_nominal} para {fonte}')
    pixel = 2 * meia / lado
    alcance = dentro_do_alcance().ravel()
    if fonte == SIPAM:
        centro = (np.arange(lado) + 0.5) * pixel - meia
        x, y = np.meshgrid(centro, -centro)  # linha 0 do PNG ao norte
        lon, lat = aeqd_para_lonlat(x, y, lon0, lat0)
        j = np.floor((lon - LON_MIN) / PASSO).astype(np.int64)
        i = np.floor((lat - LAT_MIN) / PASSO).astype(np.int64)
        ok = (i >= 0) & (i < NY) & (j >= 0) & (j < NX)
        plano = np.where(ok, i * NX + j, -1)
        plano = np.where(ok & alcance[np.clip(plano, 0, None)], plano, -1).ravel()
    else:
        lon, lat = centros_da_grade()
        x, y = lonlat_para_aeqd(lon, lat, lon0, lat0)
        col = np.floor((x + meia) / pixel).astype(np.int64)
        lin = np.floor((meia - y) / pixel).astype(np.int64)
        ok = (col >= 0) & (col < lado) & (lin >= 0) & (lin < lado)
        plano = np.where(ok.ravel() & alcance, (lin * lado + col).ravel(), -1)
    cache[chave] = plano
    return plano


def para_grade(valor, manter, fonte):
    """Campo da grade comum (NY × NX, linha 0 ao sul): dBZ, NaN sem eco; `alcance` diz onde há dado."""
    v = np.where(manter, valor, np.nan).astype(np.float32).ravel()
    t = tabela(fonte, valor.shape[1])
    out = np.full(NY * NX, np.nan, np.float32)
    if fonte == SIPAM:
        ok = (t >= 0) & ~np.isnan(v)
        np.fmax.at(out, t[ok], v[ok])
    else:
        ok = t >= 0
        out[ok] = v[t[ok]]
    return out.reshape(NY, NX)


def quadro(path, fonte):
    """Uma varredura → campo da grade comum (dBZ, NaN sem eco ou sem dado)."""
    classe, valor = ler_png(path, fonte)
    return para_grade(valor, filtrar(classe, fonte), fonte)


# ------------------------------------------------------------ codificação
def codificar(campo):
    """Campo → bytes (um por ponto, ver SEM_ECO e SEM_DADO)."""
    q = np.full(campo.shape, SEM_ECO, np.uint8)
    eco = ~np.isnan(campo)
    q[eco] = np.clip(np.round((campo[eco] + 32) * 2), 1, 254).astype(np.uint8)
    q[~dentro_do_alcance()] = SEM_DADO
    return q.tobytes()


def decodificar(dados):
    """Bytes → campo (dBZ; NaN sem eco e sem dado), linha 0 ao sul."""
    q = np.frombuffer(dados, np.uint8).reshape(NY, NX)
    v = q.astype(np.float32) / 2 - 32
    v[(q == SEM_ECO) | (q == SEM_DADO)] = np.nan
    return v
