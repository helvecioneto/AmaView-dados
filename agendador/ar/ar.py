#!/usr/bin/env python3
"""
Qualidade do ar para o AmaView: um espelho das medições em solo na Amazônia
Legal e do modelo CAMS.

- **Rede de Qualidade do Ar do Acre** (UFAC/MPAC): sensores PurpleAir com o
  PM2,5 já corrigido pela própria rede. A API (FastAPI, sem chave) não manda
  CORS utilizável e não tem série por sensor — só a leitura mais recente de
  cada um e médias horárias por município. Então este espelho ACUMULA a série
  de cada sensor a partir da leitura mais recente, a cada rodada (5 min), numa
  janela móvel de 48 h, e publica junto a média horária por município que a
  rede calcula (o histórico que já existe quando o espelho começa).
- **MonitorAr** (MMA): as estações oficiais da Amazônia Legal, com o IQAr e a
  classificação CONAMA 491 que o próprio MonitorAr calcula, por poluente. A
  API devolve as últimas 24 medições horárias; o espelho acumula até 48 h.
  `dtMedicao` vem no horário de Brasília (UTC−3), sem fuso: medido em
  23/09/2026 às 16:09 BRT, o horário mais novo do Brasil inteiro era 16:00.
- **Rede FioAres** (Fiocruz/MMA, sem chave): as estações de referência de
  MP2,5 da rede, com a concentração medida, o IQAr e a classificação dela e a
  marca de validação. O MonitorAr só repassa o IQAr delas (e só das horas em
  que a rede o calcula): a mesma estação sai pela FioAres, a fonte direta.
- **CAMS global** (ECMWF/Copernicus), pelo Open-Meteo: MODELO, não medição.
  Uma grade de 0,8° cobrindo a Amazônia Legal (os centros caem sobre pontos da
  grade de 0,4° do próprio CAMS: cada valor é o de uma célula do modelo, sem
  interpolação). O modelo roda de 12 em 12 h; o espelho olha o `meta.json` de
  hora em hora e só baixa a grade quando há rodada nova (ou a cada 6 h, por
  segurança) — ~720 pontos, poucas vezes por dia, bem dentro do limite de uso
  não comercial do Open-Meteo. O navegador nunca fala com o Open-Meteo.

- **RedeAr** (IPAM/UFPA, sem chave): ~90 sensores — PurpleAir espelhados
  (id = `sensor_index` da PurpleAir) e aparelhos próprios —, cada um com as
  ~15 leituras mais recentes dos canais A e B. O valor é o que o mapa da
  RedeAr mostra: a média simples de A e B ("env"), sem correção.
- **AirGradient** (sem chave): a API do próprio mapa público
  (`map-data.airgradient.com`), com o PM2,5 que o mapa exibe (o da AirGradient,
  corrigido por ela). A lista da região 1×/dia; a leitura a cada rodada.
- **PurpleAir** e **OpenAQ** (opcionais, com chave em /etc/amaview): só os
  sensores que as fontes sem chave não trazem, com o saldo de pontos da
  PurpleAir vigiado (para de consultar abaixo de 50 mil).

**Cada rede fica com o próprio dado** (mudança de 23/09/2026, a pedido do
usuário: padronizar tirava a credibilidade). O valor publicado é o que a
fonte publica ou mostra no mapa dela, na unidade dela, sem correção do
AmaView: UFAC `pm2_5_corrected`; RedeAr média de A e B; PurpleAir
`pm2.5_10minute` (a média de 10 min que o mapa dela usa para o AQI);
AirGradient o `pm25` do mapa; OpenAQ o `value`; MonitorAr o IQAr; FioAres
o IQAr e a concentração. A escala
(faixas e cores) de cada rede é aplicada no navegador. Um mesmo sensor vindo
de duas fontes vira um ponto só, com a série de UMA fonte (nunca misturada);
o valor da outra vai junto, para a ficha.

Saída (abaixo de AR_RAIZ, servida pelo nginx em /ar/v1/):

  ar/v1/pontos.json       sensores (série de 5 min), municípios (média horária) e estações oficiais
  ar/v1/cams.json         grade do modelo e o PM2,5 das últimas 48 h (o mapa)
  ar/v1/cams-series.json  as séries completas do modelo por célula (a ficha)

  ar.py            uma rodada (o que o timer chama)
"""
import json
import math
import zlib
import os
import signal
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone

VERSAO = 1
RAIZ = os.environ.get("AR_RAIZ", "/var/cache/amaview-ar")
PASTA = os.path.join(RAIZ, "ar", f"v{VERSAO}")
ESTADO = os.path.join(RAIZ, "estado.json")
# A grade crua do modelo (≈ 1 MB) fica fora do estado: ele é reescrito a cada 5 min.
CAMS_BRUTO = os.path.join(RAIZ, "cams-bruto.json")
AGENTE = "AmaView-ar (+https://helvecioneto.github.io/AmaView/)"

UFAC = "https://acrequalidadedoar.ufac.br/api"
# RedeAr: a produção parou em 21/07/2026; a homologação ("hmg") segue viva.
# A base em uso é a que tem a leitura mais recente (ver `atualizar_redear`).
REDEAR_HMG = "https://hmg.api.redear.org.br/v1"
REDEAR_PROD = "https://api.redear.org.br/v1"
# A API do mapa público da AirGradient: o valor que o mapa exibe.
AIRGRADIENT = "https://map-data.airgradient.com/map/api/v1"
PURPLEAIR = "https://api.purpleair.com/v1"
OPENAQ = "https://api.openaq.org/v3"

# Chaves opcionais (o painel `amaview chave …` grava, modo 640 root:amaview-ar)
# e a configuração (KEY=valor), fora do repositório.
CHAVE_PURPLEAIR = os.environ.get("AR_CHAVE_PURPLEAIR", "/etc/amaview/purpleair-key")
CHAVE_OPENAQ = os.environ.get("AR_CHAVE_OPENAQ", "/etc/amaview/openaq-key")
CONF = os.environ.get("AR_CONF", "/etc/amaview/ar.conf")
CONF_PADRAO = {
    # Minutos entre consultas pagas à PurpleAir (o custo vem em pontos). De
    # 2 em 2 h: o MP2,5 varia devagar, e o 1 milhão de pontos da conta dura
    # meses em vez de semanas.
    "PURPLEAIR_INTERVALO_MIN": 120,
    # Abaixo deste saldo de pontos, o espelho para de consultar a PurpleAir.
    "PURPLEAIR_SALDO_MIN": 50000,
    "OPENAQ_INTERVALO_MIN": 60,
}
MONITORAR = "https://monitorar-backend.mma.gov.br/v1"
# Rede FioAres (Fiocruz/MMA): estações automáticas de referência de MP2,5. O
# MonitorAr repassa só o IQAr delas, e só das horas em que a FioAres o
# calcula; a API da própria rede dá também a concentração medida.
FIOARES = "https://api-fioares.icict.fiocruz.br"
OPEN_METEO = "https://air-quality-api.open-meteo.com"

JANELA_H = 48
JANELA_S = JANELA_H * 3600
# Grade da série dos sensores: o timer roda de 5 em 5 min.
PASSO_SENSOR_S = 5 * 60
# O cadastro da rede muda raramente (sensor novo, troca de nome).
CADASTRO_S = 6 * 3600
# Média horária por município: a rede fecha a hora com 1–2 h de atraso.
HISTORICO_S = 15 * 60
MONITORAR_S = 15 * 60
FIOARES_S = 15 * 60
# Sem resposta da FioAres por mais que isto, as estações dela voltam a sair
# pela cópia do MonitorAr.
FIOARES_VALIDADE_S = 3 * 3600
# A estação da FioAres e a do MonitorAr são a mesma até esta distância.
MESMA_ESTACAO_M = 500
# Metadados do CAMS no Open-Meteo: uma olhada por hora.
META_S = 55 * 60
# Mesmo sem rodada nova, rebaixar a grade depois disto (o `meta.json` pode falhar).
CAMS_MAX_S = 12 * 3600
# Coordenadas por chamada ao Open-Meteo (cada uma conta como uma chamada no
# limite de uso: 600 por minuto, 5.000 por hora, 10.000 por dia).
LOTE = 100
# Pausa entre lotes: 100 coordenadas a cada 12 s = 500 por minuto, abaixo do
# limite. Sem ela, as 721 células saíam em segundos, o 8º lote estourava o
# limite por minuto, a grade inteira era jogada fora e refeita 5 min depois —
# até esgotar o limite do dia (23–24/09/2026: a grade ficou 17 h parada).
PAUSA_LOTE_S = 12
# Tempo máximo de download da grade numa rodada (o serviço tem 5 min): o que
# faltar fica para a rodada seguinte, sem perder os lotes já baixados.
CAMS_RODADA_MAX_S = 150
PASSO_CAMS = 0.8
VARS_CAMS = ["pm2_5", "pm10", "carbon_monoxide", "ozone", "nitrogen_dioxide", "aerosol_optical_depth"]

# Descobrir sensores novos (listas grandes ou pagas): uma vez por dia.
DESCOBERTA_S = 24 * 3600
# A descoberta da PurpleAir é paga (varre o retângulo inteiro) e sensor novo
# na Amazônia é raro: uma por mês. Ela aceita quem reportou nos últimos 7
# dias, para um sensor fora do ar no dia não sumir por um mês; os parados não
# custam nada na consulta regular, cujo `max_age` os deixa fora da resposta.
DESCOBERTA_PA_S = 30 * 24 * 3600
DESCOBERTA_PA_MAX_AGE = 7 * 24 * 3600
# Os aparelhos próprios da RedeAr têm série de 48 h na API: completar a do
# espelho (lacunas de quando ele esteve fora) no máximo a cada 6 h.
REDEAR_SERIE_S = 6 * 3600
# A produção da RedeAr é conferida de tempos em tempos: se voltar a ter o dado
# mais novo, passa a ser a base.
REDEAR_CONFERE_S = 6 * 3600
# Cada fonte tem um prazo (todos os pedidos dela, com as novas tentativas) e
# a rodada um orçamento abaixo do TimeoutStartSec do serviço (5 min). Em
# 23/11/2026 a RedeAr saiu do ar inteira: cada conexão esperava 120 s, três
# vezes, nas duas bases, o systemd matava a rodada e o pontos.json parou.
PRAZO_FONTE_S = 60
PRAZO_CAMS_S = 150
ORCAMENTO_RODADA_S = 210
# Fonte que cai por rede duas rodadas seguidas descansa antes de ser tentada de novo.
PAUSA_FONTE_S = 30 * 60
# Deduplicação por proximidade (OpenAQ × fontes diretas).
MESMO_LUGAR_M = 200
# Um sensor de fonte horária pinta o mapa até esta folga depois da leitura.
TOL_PADRAO_MIN = 30
# Ids publicados: os PurpleAir usam o `sensor_index`; os outros ganham uma
# faixa própria, para nunca colidirem com ele (os ids do mapa da AirGradient
# passam de 100 milhões: faixa a partir de 3 bilhões).
ID_BASE = {"redear": 900_000_000, "openaq": 920_000_000, "airgradient": 3_000_000_000}
# Estação da FioAres que o MonitorAr não lista: id próprio (o da FioAres é texto).
ID_BASE_FIOARES = 940_000_000
# Prioridade quando o mesmo sensor vem de mais de uma fonte. Um aparelho
# PurpleAir aparece como a PurpleAir o mostra (a origem do dado), antes da
# RedeAr, que o repassa; os do Acre ficam com o valor oficial da rede dona
# deles (UFAC/MPAC).
PRIORIDADE = ("ufac", "purpleair", "redear", "airgradient", "openaq")
# Códigos de `fl` (os de 0 a 3 são os `channel_flags` da PurpleAir: 1 = canal A
# degradado, 2 = B, 3 = os dois). 4 = A e B divergem pelo critério do mapa da
# RedeAr (|A − B| > 10 µg/m³ e ≥ 40% do maior): só aviso, o valor fica.
FL_AB = 4
# Versão dos valores guardados no estado: 2 = como cada fonte publica (antes,
# 1, com a LRAPA do AmaView). Estado de outra versão tem as séries apagadas.
VALORES = 2

# Amazônia Legal: os nove estados; o Maranhão só a oeste do meridiano de 44°W.
UFS_AL = {"AC", "AM", "AP", "PA", "RO", "RR", "TO", "MT", "MA"}
MERIDIANO_MA = -44.0
BRT = timezone(timedelta(hours=-3))


# ---------------------------------------------------------------------------
# Rede


def baixar(url: str, tentativas: int = 3, timeout: int = 60, cabecalhos: dict | None = None) -> bytes:
    pedido = urllib.request.Request(url, headers={"User-Agent": AGENTE, "Accept": "application/json", **(cabecalhos or {})})
    for i in range(tentativas):
        try:
            with urllib.request.urlopen(pedido, timeout=timeout) as r:
                return r.read()
        except urllib.error.HTTPError as e:
            # 4xx (chave recusada, limite, pedido errado) não melhora repetindo.
            if 400 <= e.code < 500 or i == tentativas - 1:
                corpo = e.read()[:200].decode("utf-8", "replace")
                raise RuntimeError(f"HTTP {e.code}: {corpo}") from None
            time.sleep(1 + 2 * i)
        except (urllib.error.URLError, TimeoutError, ConnectionError):
            if i == tentativas - 1:
                raise
            time.sleep(1 + 2 * i)
    raise RuntimeError("inalcançável")


def baixar_json(url: str, **kw):
    return json.loads(baixar(url, **kw))


class PrazoEsgotado(BaseException):
    """A fonte passou do prazo. Não é `Exception`: nenhuma nova tentativa nem a base reserva a seguram."""


@contextmanager
def prazo(segundos: float):
    def estourou(*_):
        raise PrazoEsgotado(f"sem resposta em {segundos:.0f} s")

    anterior = signal.signal(signal.SIGALRM, estourou)
    signal.setitimer(signal.ITIMER_REAL, segundos)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, anterior)


ERROS_DE_REDE = (PrazoEsgotado, urllib.error.URLError, TimeoutError, ConnectionError)


# ---------------------------------------------------------------------------
# Tempo


def iso_para_s(texto) -> float | None:
    """'2026-09-23T18:53:46Z' → epoch s; sem fuso ('2026-09-23T18:53:46', a RedeAr) é UTC. None se não servir."""
    if not isinstance(texto, str):
        return None
    try:
        d = datetime.fromisoformat(texto.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return (d if d.tzinfo else d.replace(tzinfo=timezone.utc)).timestamp()


def monitorar_para_s(texto) -> float | None:
    """'2026-09-23 14:00' (horário de Brasília, sem fuso) → epoch s."""
    if not isinstance(texto, str):
        return None
    try:
        return datetime.strptime(texto.strip()[:16], "%Y-%m-%d %H:%M").replace(tzinfo=BRT).timestamp()
    except ValueError:
        return None


def iso(s: float) -> str:
    return datetime.fromtimestamp(s, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def ms(s: float) -> int:
    return int(round(s * 1000))


def num(v, casas: int = 2):
    """Número finito arredondado (tira o resíduo de ponto flutuante), ou None."""
    if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v):
        return None
    return round(float(v), casas)


# ---------------------------------------------------------------------------
# Grades de tempo


def grade_sensores(agora: float) -> tuple[float, int]:
    """(t0, n) da grade de 5 min: o último ponto é o próximo múltiplo de 5 min."""
    fim = (agora // PASSO_SENSOR_S + 1) * PASSO_SENSOR_S
    n = JANELA_S // PASSO_SENSOR_S + 1
    return fim - (n - 1) * PASSO_SENSOR_S, n


def grade_horaria(agora: float) -> tuple[float, int]:
    """(h0, 48): as 48 horas cheias até a hora corrente, inclusive."""
    hora = agora // 3600 * 3600
    return hora - (JANELA_H - 1) * 3600, JANELA_H


def serie_na_grade(pontos, t0: float, passo: float, n: int, arredondar: bool) -> list:
    """
    [(t, valor)] → lista de n valores (None onde não há). Com `arredondar`, cada
    ponto vai para o horário da grade mais próximo; sem, para a hora que o
    contém. Dois pontos no mesmo horário: fica o mais novo.
    """
    serie = [None] * n
    for t, v in sorted(pontos, key=lambda p: p[0]):
        k = (t - t0) / passo
        i = int(round(k)) if arredondar else int(math.floor(k))
        if 0 <= i < n and v is not None:
            serie[i] = v
    return serie


# ---------------------------------------------------------------------------
# Geometria (grade do modelo)


def no_poligono(x: float, y: float, anel) -> bool:
    dentro = False
    j = len(anel) - 1
    for i in range(len(anel)):
        xi, yi = anel[i]
        xj, yj = anel[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            dentro = not dentro
        j = i
    return dentro


def grade_cams(anel, passo: float = PASSO_CAMS) -> list[list[float]]:
    """
    Centros das células de `passo` graus que tocam a Amazônia Legal (o centro
    ou algum canto dentro do contorno). Os centros são múltiplos inteiros do
    passo: com 0,8°, caem sobre a grade de 0,4° do CAMS.
    """
    xs = [p[0] for p in anel]
    ys = [p[1] for p in anel]
    kx0, kx1 = math.floor(min(xs) / passo), math.ceil(max(xs) / passo)
    ky0, ky1 = math.floor(min(ys) / passo), math.ceil(max(ys) / passo)
    meio = passo / 2
    out = []
    for ky in range(ky1, ky0 - 1, -1):
        for kx in range(kx0, kx1 + 1):
            x, y = round(kx * passo, 2), round(ky * passo, 2)
            pontos = [(x, y), (x - meio, y - meio), (x + meio, y - meio), (x - meio, y + meio), (x + meio, y + meio)]
            if any(no_poligono(px, py, anel) for px, py in pontos):
                out.append([x, y])
    return out


def carregar_anel():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "amazonia_legal.json")) as f:
        return json.load(f)["anel"]


# ---------------------------------------------------------------------------
# Rede de Qualidade do Ar do Acre (UFAC/MPAC)


def ler_cadastro_ufac(cru) -> dict:
    """/sensors → {sensor_index: {cod, nome, mun}}."""
    out = {}
    for s in cru if isinstance(cru, list) else []:
        idx = s.get("sensor_index")
        if not isinstance(idx, int):
            continue
        out[str(idx)] = {"cod": s.get("code"), "nome": s.get("name"), "mun": s.get("municipio")}
    return out


def acumular_ufac(u: dict, ultimas, agora: float) -> int:
    """Junta a leitura mais recente de cada sensor à série acumulada. Devolve quantas eram novas."""
    novas = 0
    leituras: dict = u.setdefault("leituras", {})
    ult: dict = u.setdefault("ultimas", {})
    for x in ultimas if isinstance(ultimas, list) else []:
        idx = x.get("sensor_index")
        t = iso_para_s(x.get("time_stamp"))
        if not isinstance(idx, int) or t is None:
            continue
        k = str(idx)
        pm = num(x.get("pm2_5_corrected"))
        fl = x.get("channel_flags") if isinstance(x.get("channel_flags"), int) else None
        ult[k] = {"t": t, "pm": pm, "fl": fl, "lat": num(x.get("latitude"), 6), "lon": num(x.get("longitude"), 6)}
        if pm is None or agora - t > JANELA_S or t > agora + 600:
            continue
        lista = leituras.setdefault(k, [])
        if not any(abs(p[0] - t) < 1 for p in lista):
            lista.append([t, pm, fl])
            novas += 1
    for k in list(leituras):
        leituras[k] = [p for p in leituras[k] if agora - p[0] <= JANELA_S + PASSO_SENSOR_S]
        if not leituras[k]:
            del leituras[k]
    return novas


def ler_historico_ufac(cru) -> dict:
    """/readings/history (horária) → {município: {epoch s do início da hora: µg/m³}}."""
    out: dict = {}
    for x in cru if isinstance(cru, list) else []:
        mun = x.get("municipio")
        t = iso_para_s(x.get("bucket"))
        v = num(x.get("pm2_5_avg"))
        if isinstance(mun, str) and t is not None and v is not None:
            out.setdefault(mun, {})[str(int(t))] = v
    return out


def atualizar_ufac(estado: dict, agora: float) -> str:
    u = estado.setdefault("ufac", {})
    if agora - u.get("cadastro_em", 0) >= CADASTRO_S or not u.get("cadastro"):
        try:
            cad = ler_cadastro_ufac(baixar_json(f"{UFAC}/sensors"))
            if cad:
                u["cadastro"] = cad
                u["cadastro_em"] = agora
        except Exception as e:  # noqa: BLE001 — o cadastro velho serve
            print(f"ufac: cadastro falhou — {e}", file=sys.stderr)
    novas = acumular_ufac(u, baixar_json(f"{UFAC}/readings/latest-by-sensor"), agora)
    resumo = f"{novas} leituras novas"
    if agora - u.get("historico_em", 0) >= HISTORICO_S:
        try:
            inicio = datetime.fromtimestamp(agora - JANELA_S - 3600, timezone.utc).date().isoformat()
            fim = datetime.fromtimestamp(agora, timezone.utc).date().isoformat()
            q = urllib.parse.urlencode({"start": inicio, "end": fim, "granularity": "hourly"})
            u["municipios"] = ler_historico_ufac(baixar_json(f"{UFAC}/readings/history?{q}"))
            u["historico_em"] = agora
            resumo += f", médias de {len(u['municipios'])} municípios"
        except Exception as e:  # noqa: BLE001
            print(f"ufac: histórico falhou — {e}", file=sys.stderr)
    return resumo


def publicar_ufac(u: dict, agora: float) -> tuple[dict, dict]:
    t0, n = grade_sensores(agora)
    cad = u.get("cadastro", {})
    ult = u.get("ultimas", {})
    leituras = u.get("leituras", {})
    lista = []
    for k in sorted(set(cad) | set(ult), key=lambda k: (cad.get(k, {}).get("cod") or "~", int(k))):
        c = cad.get(k)
        x = ult.get(k)
        # Fora do cadastro e parado: sensor que já saiu da rede.
        if c is None and (x is None or agora - x["t"] > JANELA_S):
            continue
        if x is None or x.get("lat") is None or x.get("lon") is None:
            continue  # sem coordenada não há onde desenhar
        pontos = [(p[0], p[1]) for p in leituras.get(k, [])]
        lista.append(
            {
                "id": int(k),
                "cod": (c or {}).get("cod"),
                "nome": (c or {}).get("nome"),
                "mun": (c or {}).get("mun"),
                "lat": x["lat"],
                "lon": x["lon"],
                "ult": {"t": ms(x["t"]), "pm": x["pm"], "fl": x["fl"]},
                "fl": sorted({p[2] for p in leituras.get(k, []) if isinstance(p[2], int) and p[2] > 0}),
                "serie": serie_na_grade(pontos, t0, PASSO_SENSOR_S, n, arredondar=True),
                "fonte": "ufac",
                "uf": "AC",
                "dono": dono_por_nome((c or {}).get("nome")),
                "ref": int(k),
                "pa": True,
            }
        )
    h0, horas = grade_horaria(agora)
    municipios = {}
    for mun, horas_mun in sorted(u.get("municipios", {}).items()):
        serie = serie_na_grade([(int(t), v) for t, v in horas_mun.items()], h0, 3600, horas, arredondar=False)
        if any(v is not None for v in serie):
            municipios[mun] = serie
    sensores = {"t0": ms(t0), "passoMin": PASSO_SENSOR_S // 60, "slots": n, "lista": lista}
    return sensores, {"h0": ms(h0), "horas": horas, "serie": municipios}


# ---------------------------------------------------------------------------
# Sensores de baixo custo: correção, lugar, dono e série


def canal(v) -> float | None:
    """Leitura de um canal que serve: número finito."""
    return float(v) if isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) else None


def media_ab(a, b) -> tuple[float | None, int | None]:
    """
    (valor, fl) como o mapa da RedeAr mostra o PM2,5 (`za` e `is_trustworthy`
    no código dela, conferidos em 23/09/2026): a média simples dos canais A e B
    arredondada a 0,1, ou o canal que houver, sem correção e sem descartar
    nada. `fl` = 4 quando o mapa dela avisa "leituras divergentes" — |A − B|
    > 10 e ≥ 40% do maior (canal ausente conta como 0) —; 1 ou 2 quando só há
    um canal (o outro faltou, como os `channel_flags` da PurpleAir).
    """
    va, vb = canal(a), canal(b)
    if va is None and vb is None:
        return None, None
    dif = abs((va or 0) - (vb or 0))
    maior = max(va or 0, vb or 0)
    divergem = dif > 10 and maior > 0 and dif / maior >= 0.4
    if va is not None and vb is not None:
        return round((va + vb) / 2, 1), FL_AB if divergem else 0
    return (va if va is not None else vb), FL_AB if divergem else (2 if va is not None else 1)


_MUNICIPIOS = None


def carregar_municipios() -> list:
    global _MUNICIPIOS
    if _MUNICIPIOS is None:
        with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "municipios_al.json")) as f:
            _MUNICIPIOS = json.load(f)["municipios"]
    return _MUNICIPIOS


def municipio_em(lon: float, lat: float) -> tuple[str | None, str | None]:
    """(município, UF) da malha do IBGE que contém o ponto; (None, None) fora da Amazônia Legal."""
    for m in carregar_municipios():
        b = m["bb"]
        if b[0] <= lon <= b[2] and b[1] <= lat <= b[3]:
            # Paridade entre anéis: buracos (e ilhas) contam certo.
            if sum(1 for anel in m["aneis"] if no_poligono(lon, lat, anel)) % 2:
                return m["n"], m["uf"]
    return None, None


# Dono (órgão) pelo nome do sensor: as redes batizam os sensores com a sigla.
DONOS = [
    (r"^SEMA[_ -]?DCAM", "SEMA-AM"),
    (r"^SEMAS\b|^SEMAS[_ -]", "SEMAS-PA"),
    (r"^SEMA-(IFMT|UFMT|UNEMAT|IPAM|SABA|UNAERP)\b", "SEMA-MT / {1}"),
    (r"^SEMA[- ]MT\b", "SEMA-MT"),
    (r"UEA[_ ]?EDUCAIR", "UEA (EducAIR)"),
    (r"^MPAC|PROMOTORIA", "MPAC"),
    (r"^MPAP\b|^MPAP[_ -]", "MPAP"),
    (r"^MPRR\b|^MPRR[_ -]", "MPRR"),
    (r"TCE[-_ ]?RO\b", "TCE-RO"),
    (r"ICMBIO|^PARNA\b", "ICMBio"),
    (r"\bIPAM\b|IPAM[_-]|[_-]IPAM", "IPAM"),
    (r"\bINPA\b", "INPA"),
    (r"\bUFPA\b", "UFPA"),
    (r"\bUFRA\b|^UFRA[-_]", "UFRA"),
    (r"\bIFRO\b", "IFRO"),
    (r"\bUFMT\b", "UFMT"),
    (r"\bUNEMAT\b", "UNEMAT"),
    (r"\bIFMT\b", "IFMT"),
    (r"UFAC", "UFAC"),
    (r"CAPACREAM", "CAPACREAM"),
]


def dono_por_nome(nome) -> str | None:
    if not isinstance(nome, str):
        return None
    import re

    for padrao, dono in DONOS:
        m = re.search(padrao, nome, re.IGNORECASE)
        if m:
            return dono.replace("{1}", m.group(1).upper()) if "{1}" in dono else dono
    return None


def distancia_m(lon1, lat1, lon2, lat2) -> float:
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def f_para_c(f) -> float | None:
    return num((f - 32) * 5 / 9, 1) if isinstance(f, (int, float)) and not isinstance(f, bool) and math.isfinite(f) else None


def guardar_leitura(fonte: dict, k: str, t: float, pm, fl, extra: dict, agora: float) -> bool:
    """
    Junta uma leitura (t, valor da fonte, fl, bruto/tempo) do sensor `k` à fonte.
    A mais nova vira a `ultima`; a série guarda uma por horário de 5 min (a
    mais nova), dentro da janela de 48 h. Devolve True se entrou na série.
    """
    if t > agora + 600:
        return False
    ult = fonte.setdefault("ultimas", {})
    if k not in ult or t >= ult[k]["t"]:
        ult[k] = {"t": t, "pm": pm, "fl": fl, **extra}
    if pm is None or agora - t > JANELA_S:
        return False
    lista = fonte.setdefault("leituras", {}).setdefault(k, [])
    slot = round(t / PASSO_SENSOR_S)
    for i, p in enumerate(lista):
        if round(p[0] / PASSO_SENSOR_S) == slot:
            if t > p[0] + 0.5:
                lista[i] = [t, pm, fl]
                return True
            return False
    lista.append([t, pm, fl])
    return True


def podar(fonte: dict, agora: float) -> None:
    leituras = fonte.get("leituras", {})
    for k in list(leituras):
        leituras[k] = [p for p in leituras[k] if agora - p[0] <= JANELA_S + PASSO_SENSOR_S]
        if not leituras[k]:
            del leituras[k]
    # Sem leitura há mais de 7 dias e fora do cadastro: esquece.
    for k in list(fonte.get("ultimas", {})):
        if agora - fonte["ultimas"][k]["t"] > 7 * 86400 and k not in fonte.get("meta", {}):
            del fonte["ultimas"][k]


def vivo_ha(fonte: dict, k: str, agora: float, segundos: float) -> bool:
    u = fonte.get("ultimas", {}).get(k)
    return bool(u) and agora - u["t"] <= segundos


def item_publicado(fonte_nome: str, k: str, meta: dict, fonte: dict, t0: float, n: int) -> dict | None:
    """Um sensor de fonte nova no formato de `pontos.json` (o mesmo dos da UFAC, com campos a mais)."""
    x = fonte.get("ultimas", {}).get(k)
    if x is None or meta.get("lat") is None or meta.get("lon") is None:
        return None
    leituras = fonte.get("leituras", {}).get(k, [])
    base = ID_BASE.get(fonte_nome, 0) if not meta.get("pa") else 0
    item = {
        "id": base + int(k),
        "cod": None,
        "nome": meta.get("nome"),
        "mun": meta.get("mun"),
        "lat": meta["lat"],
        "lon": meta["lon"],
        "ult": {"t": ms(x["t"]), "pm": x["pm"], "fl": x["fl"]},
        "fl": sorted({p[2] for p in leituras if isinstance(p[2], int) and p[2] > 0}),
        "serie": serie_na_grade([(p[0], p[1]) for p in leituras], t0, PASSO_SENSOR_S, n, arredondar=True),
        "fonte": fonte_nome,
        "uf": meta.get("uf"),
        "dono": meta.get("dono"),
        "ref": int(k),
        "pa": bool(meta.get("pa")),
    }
    bruto = {c: x[c] for c in ("a", "b") if x.get(c) is not None}
    if bruto:
        # O bruto tem horário próprio: num sensor mesclado ele pode vir de outra fonte.
        item["ab"] = dict(bruto, t=ms(x["t"]), fl=x["fl"])
    met = {c: x[c] for c in ("temp", "ur") if x.get(c) is not None}
    if met:
        item["met"] = met
    if meta.get("tol"):
        item["tol"] = meta["tol"]
    for c in ("monitor", "lic"):
        if meta.get(c):
            item[c] = meta[c]
    return item


def mesclar(principal: dict, outro: dict) -> None:
    """
    O mesmo sensor em duas fontes: um ponto só, com o valor e a série da
    principal — cada rede tem a própria régua, então as séries NUNCA se
    misturam. A leitura mais recente da outra vai em `outras`, para a ficha.
    """
    if outro["ult"]["pm"] is not None:
        principal.setdefault("outras", []).append({"fonte": outro["fonte"], "t": outro["ult"]["t"], "pm": outro["ult"]["pm"]})
    for c in ("ab", "met"):
        if c in outro and c not in principal:
            principal[c] = outro[c]
    for c in ("nome", "mun", "uf", "dono"):
        if not principal.get(c) and outro.get(c):
            principal[c] = outro[c]
    principal.setdefault("tambem", [])
    if outro["fonte"] not in principal["tambem"]:
        principal["tambem"].append(outro["fonte"])


# A fonte principal de um sensor repetido é a de maior prioridade entre as que
# leram há pouco — 2 h, ou a folga da própria fonte (`tol`: a PurpleAir é
# consultada de 2 em 2 h) —; sem nenhuma, a de maior prioridade.
RECENTE_MS = 2 * 3600 * 1000


def recente(item: dict, agora_ms: int) -> bool:
    folga = max(RECENTE_MS, (item.get("tol") or 0) * 60_000)
    return item["ult"]["pm"] is not None and agora_ms - item["ult"]["t"] <= folga


def juntar_sensores(por_fonte: dict, agora: float | None = None) -> list:
    """
    Todas as fontes numa lista só, sem dois símbolos no mesmo sensor:
    - pelo `sensor_index` da PurpleAir (UFAC, RedeAr, PurpleAir): fica uma
      fonte (ver `RECENTE_MS`), com a leitura das outras em `outras`;
    - a OpenAQ a menos de 200 m de um sensor de outra fonte é o mesmo aparelho
      repassado (a OpenAQ agrega AirGradient, PurpleAir…): fica a fonte direta.
    """
    grupos: dict = {}
    ordem: list = []
    for nome in PRIORIDADE:
        if nome == "openaq":
            continue
        for item in por_fonte.get(nome, []):
            if item["id"] not in grupos:
                grupos[item["id"]] = []
                ordem.append(item["id"])
            grupos[item["id"]].append(item)
    agora_ms = ms(agora) if agora is not None else max((i["ult"]["t"] for g in grupos.values() for i in g), default=0)
    saida: list = []
    for ide in ordem:
        g = grupos[ide]
        principal = next((i for i in g if recente(i, agora_ms)), g[0])
        for outro in g:
            if outro is not principal:
                mesclar(principal, outro)
        saida.append(principal)
    for item in por_fonte.get("openaq", []):
        perto = next((o for o in saida if distancia_m(o["lon"], o["lat"], item["lon"], item["lat"]) < MESMO_LUGAR_M), None)
        if perto is not None:
            perto.setdefault("tambem", [])
            if "openaq" not in perto["tambem"]:
                perto["tambem"].append("openaq")
            continue
        saida.append(item)
    return saida


# ---------------------------------------------------------------------------
# RedeAr (IPAM/UFPA)


def leitura_redear(r: dict, purpleair: bool) -> tuple[float, float | None, int | None, dict] | None:
    """Uma leitura da RedeAr → (t, média de A e B como o mapa dela mostra, fl, extra). T nos PurpleAir vem em °F."""
    t = iso_para_s(r.get("datetime"))
    if t is None:
        return None
    a, b = r.get("pms1_pm2_5_env"), r.get("pms2_pm2_5_env")
    pm, fl = media_ab(a, b)
    temp = r.get("bme_temperature")
    extra = {
        "a": num(canal(a), 1),
        "b": num(canal(b), 1),
        "temp": f_para_c(temp) if purpleair else num(temp, 1),
        "ur": num(r.get("bme_humidity"), 0),
    }
    return t, pm, fl, extra


def ler_redear(cru, anel) -> dict:
    """/sensors → {chave: (meta, [leituras])} só da Amazônia Legal (pela coordenada, não pelo cadastro)."""
    out = {}
    for s in cru if isinstance(cru, list) else []:
        sid = s.get("sensor_id")
        coords = ((s.get("gps") or {}).get("coordinates")) or []
        if not isinstance(sid, int) or len(coords) < 2 or not all(isinstance(c, (int, float)) for c in coords[:2]):
            continue
        lon, lat = float(coords[0]), float(coords[1])
        if not no_poligono(lon, lat, anel):
            continue
        pa = s.get("source") != "RedeAr"
        meta = {"nome": s.get("name"), "lat": num(lat, 6), "lon": num(lon, 6), "pa": pa, "dono": dono_por_nome(s.get("name"))}
        out[str(sid)] = (meta, [x for x in (leitura_redear(r, pa) for r in s.get("readings") or []) if x])
    return out


def mais_nova_redear(cru) -> float:
    return max((iso_para_s(r.get("datetime")) or 0 for s in (cru if isinstance(cru, list) else []) for r in s.get("readings") or []), default=0)


def atualizar_redear(estado: dict, agora: float, anel) -> str:
    r = estado.setdefault("redear", {})
    base = r.get("base", REDEAR_HMG)
    outra = REDEAR_PROD if base == REDEAR_HMG else REDEAR_HMG
    try:
        cru = baixar_json(f"{base}/sensors", timeout=120)
    except Exception as e:  # noqa: BLE001 — a outra base pode estar de pé
        print(f"redear: {base} falhou ({e}); tentando {outra}", file=sys.stderr)
        cru = baixar_json(f"{outra}/sensors", timeout=120)
        base, outra = outra, base
    nova = mais_nova_redear(cru)
    # A produção parou em julho de 2026: de tempos em tempos, confere se voltou.
    if agora - r.get("conferido_em", 0) >= REDEAR_CONFERE_S:
        r["conferido_em"] = agora
        try:
            cru_outra = baixar_json(f"{outra}/sensors", timeout=120)
            if mais_nova_redear(cru_outra) > nova + 1800:
                print(f"redear: {outra} tem dado mais novo; passa a ser a base")
                cru, base, nova = cru_outra, outra, mais_nova_redear(cru_outra)
        except Exception as e:  # noqa: BLE001
            print(f"redear: conferência de {outra} falhou — {e}", file=sys.stderr)
    r["base"] = base
    lidos = ler_redear(cru, anel)
    meta_ant = r.get("meta", {})
    novas = 0
    for k, (meta, leituras) in lidos.items():
        ant = meta_ant.get(k, {})
        if ant.get("lat") == meta["lat"] and ant.get("lon") == meta["lon"] and "mun" in ant:
            meta["mun"], meta["uf"] = ant["mun"], ant["uf"]
        else:
            meta["mun"], meta["uf"] = municipio_em(meta["lon"], meta["lat"])
        meta_ant[k] = meta
        for t, pm, fl, extra in leituras:
            novas += guardar_leitura(r, k, t, pm, fl, extra, agora)
    # Sensor que saiu do cadastro da RedeAr sai do mapa.
    r["meta"] = {k: v for k, v in meta_ant.items() if k in lidos}
    # Os aparelhos próprios têm série na API: completa as lacunas (a cada 6 h).
    serie_em = r.setdefault("serie_em", {})
    for k, meta in r["meta"].items():
        if meta["pa"] or agora - serie_em.get(k, 0) < REDEAR_SERIE_S or not vivo_ha(r, k, agora, JANELA_S):
            continue
        try:
            novas += completar_serie_redear(r, base, k, agora)
            serie_em[k] = agora
        except Exception as e:  # noqa: BLE001
            print(f"redear: série do sensor {k} falhou — {e}", file=sys.stderr)
    podar(r, agora)
    vivos = sum(1 for k in r["meta"] if vivo_ha(r, k, agora, JANELA_S))
    return f"{len(r['meta'])} sensores na Amazônia Legal ({vivos} com dado em 48 h), {novas} leituras novas · {base}"


def completar_serie_redear(r: dict, base: str, k: str, agora: float) -> int:
    inicio = iso(agora - JANELA_S)
    fim = iso(agora + 60)
    novas = 0
    for offset in range(0, 5000, 1000):
        q = urllib.parse.urlencode({"startDate": inicio, "endDate": fim, "limit": 1000, "offset": offset})
        cru = baixar_json(f"{base}/sensors/{k}/readings?{q}", timeout=120)
        leituras = cru.get("readings") if isinstance(cru, dict) else None
        for x in leituras or []:
            lida = leitura_redear(x, False)
            if lida:
                novas += guardar_leitura(r, k, lida[0], lida[1], lida[2], lida[3], agora)
        total = ((cru.get("pagination") or {}).get("total")) if isinstance(cru, dict) else None
        if not leituras or not isinstance(total, int) or offset + 1000 >= total:
            break
    return novas


def publicar_redear(r: dict, agora: float) -> list:
    t0, n = grade_sensores(agora)
    out = []
    for k, meta in r.get("meta", {}).items():
        item = item_publicado("redear", k, meta, r, t0, n)
        if item:
            out.append(item)
    return out


# ---------------------------------------------------------------------------
# AirGradient (lista mundial pública, sem chave)


def leitura_airgradient(x: dict) -> tuple[float, float | None, int | None, dict] | None:
    """`/locations/{id}/measures/current` do mapa → (t, pm25 como o mapa mostra, None, T e UR)."""
    t = iso_para_s(x.get("measuredAt"))
    if t is None:
        return None
    return t, num(canal(x.get("pm25")), 1), None, {"temp": num(x.get("atmp"), 1), "ur": num(x.get("rhum"), 0)}


def atualizar_airgradient(estado: dict, agora: float, anel) -> str:
    g = estado.setdefault("airgradient", {})
    if agora - g.get("descoberto_em", 0) >= DESCOBERTA_S or "meta" not in g:
        # Os pontos do mapa no retângulo da Amazônia Legal (zoom alto: um por
        # sensor, sem agrupar); só os da AirGradient — os "Reference" que o
        # mapa repassa da OpenAQ ficam para a OpenAQ.
        x0, y0, x1, y1 = bbox_al(anel)
        q = urllib.parse.urlencode({"measure": "pm25", "zoom": 18, "xmin": x0, "ymin": y0, "xmax": x1, "ymax": y1})
        cru = baixar_json(f"{AIRGRADIENT}/measurements/current/cluster?{q}", timeout=120)
        meta_ant = g.get("meta") or {}
        meta = {}
        for x in (cru.get("data") if isinstance(cru, dict) else None) or []:
            lid, lat, lon = x.get("locationId"), x.get("latitude"), x.get("longitude")
            if x.get("type") != "sensor" or x.get("dataSource") != "AirGradient":
                continue
            if not isinstance(lid, int) or not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                continue
            if not no_poligono(lon, lat, anel):
                continue
            k = str(lid)
            try:
                loc = baixar_json(f"{AIRGRADIENT}/locations/{k}")
            except Exception as e:  # noqa: BLE001 — sem o cadastro, fica o do mapa
                print(f"airgradient: cadastro de {k} falhou — {e}", file=sys.stderr)
                loc = meta_ant.get(k, {}).get("_loc") or {}
            mun, uf = municipio_em(lon, lat)
            meta[k] = {
                "nome": x.get("locationName"),
                "lat": num(lat, 6),
                "lon": num(lon, 6),
                "mun": mun,
                "uf": uf,
                "dono": (loc.get("ownerName") or "").strip() or None,
                "lic": ", ".join(loc.get("licenses") or []) or None,
                "pa": False,
            }
        g["meta"] = meta
        g["descoberto_em"] = agora
    novas = 0
    for k in g["meta"]:
        x = baixar_json(f"{AIRGRADIENT}/locations/{k}/measures/current")
        lida = leitura_airgradient(x) if isinstance(x, dict) else None
        if lida:
            novas += guardar_leitura(g, k, *lida, agora)
    podar(g, agora)
    return f"{len(g['meta'])} pontos na Amazônia Legal, {novas} leituras novas"


def publicar_airgradient(g: dict, agora: float) -> list:
    t0, n = grade_sensores(agora)
    return [i for i in (item_publicado("airgradient", k, m, g, t0, n) for k, m in g.get("meta", {}).items()) if i]


# ---------------------------------------------------------------------------
# Chaves e configuração (PurpleAir e OpenAQ são opcionais)


def ler_chave(caminho: str) -> tuple[str | None, str | None]:
    """
    (chave, nota). Sem arquivo: (None, "sem chave") — a fonte fica de fora, em
    silêncio. Arquivo que o serviço não consegue ler: (None, aviso).
    """
    try:
        with open(caminho) as f:
            chave = f.read().strip()
    except FileNotFoundError:
        return None, "sem chave"
    except OSError:
        return None, f"sem permissão para ler {caminho} (deve ser 640 root:amaview-ar)"
    return (chave, None) if chave else (None, "sem chave")


def ler_conf() -> dict:
    conf = dict(CONF_PADRAO)
    try:
        with open(CONF) as f:
            for linha in f:
                linha = linha.split("#", 1)[0].strip()
                if "=" not in linha:
                    continue
                k, v = (x.strip() for x in linha.split("=", 1))
                if k in conf:
                    try:
                        conf[k] = max(1, int(float(v)))
                    except ValueError:
                        pass
    except OSError:
        pass
    return conf


def bbox_al(anel) -> tuple[float, float, float, float]:
    xs = [p[0] for p in anel]
    ys = [p[1] for p in anel]
    return min(xs), min(ys), max(xs), max(ys)


# ---------------------------------------------------------------------------
# PurpleAir (API v1, com chave e saldo de pontos)

# Campos da consulta de cada rodada: o valor que o mapa da PurpleAir usa por
# padrão — `pm2.5_10minute`, a média de 10 min dos canais A e B ("atm" no
# sensor externo), da qual ele calcula o AQI da EPA, sem conversão — e os
# `channel_flags`. O horário é o `data_time_stamp` da resposta, e o `max_age`
# de 10 min deixa de fora quem não reportou nesse tempo (cada campo custa
# pontos por linha).
CAMPOS_PA = ["pm2.5_10minute", "channel_flags"]
CAMPOS_PA_DESCOBERTA = ["name", "latitude", "longitude"]
# Estimativa (a conta real vem do saldo antes e depois): base + campos × linhas.
CUSTO_PA_BASE = 5
CUSTO_PA_CAMPO = 2


def custo_pa(campos: int, linhas: int) -> int:
    return CUSTO_PA_BASE + CUSTO_PA_CAMPO * campos * linhas


def tabela_pa(cru) -> list[dict]:
    """Resposta de /v1/sensors (`fields` + `data`) → lista de dicionários."""
    if not isinstance(cru, dict) or not isinstance(cru.get("fields"), list) or not isinstance(cru.get("data"), list):
        raise ValueError("resposta da PurpleAir sem `fields`/`data`")
    campos = cru["fields"]
    return [dict(zip(campos, linha)) for linha in cru["data"] if isinstance(linha, list)]


def saldo_pa(chave: str) -> int | None:
    org = baixar_json(f"{PURPLEAIR}/organization", cabecalhos={"X-API-Key": chave}, tentativas=2)
    v = org.get("remaining_points") if isinstance(org, dict) else None
    return int(v) if isinstance(v, (int, float)) else None


def atualizar_purpleair(estado: dict, agora: float, anel, conf: dict, fontes: dict) -> str | None:
    p = estado.setdefault("purpleair", {})
    f = fontes.setdefault("purpleair", {"em": None, "erro": None})
    chave, nota = ler_chave(CHAVE_PURPLEAIR)
    intervalo = conf["PURPLEAIR_INTERVALO_MIN"] * 60
    f["intervaloMin"] = conf["PURPLEAIR_INTERVALO_MIN"]
    if not chave:
        f["nota"] = nota
        f["erro"] = None
        return None
    if agora - p.get("consultado_em", 0) < intervalo - 30 and p.get("meta") is not None:
        return None
    p["consultado_em"] = agora
    antes = saldo_pa(chave)
    f["saldo"] = antes
    minimo = conf["PURPLEAIR_SALDO_MIN"]
    if antes is not None and antes < minimo:
        f["nota"] = f"saldo de {antes} pontos, abaixo de {minimo}: consultas suspensas"
        return f"saldo {antes} < {minimo}: sem consulta"
    cab = {"X-API-Key": chave}
    gasto_previsto = 0
    gasto_descoberta = 0
    if agora - p.get("descoberto_em", 0) >= DESCOBERTA_PA_S or p.get("meta") is None:
        x0, y0, x1, y1 = bbox_al(anel)
        q = urllib.parse.urlencode(
            {
                "fields": ",".join(CAMPOS_PA_DESCOBERTA),
                "location_type": 0,
                "max_age": DESCOBERTA_PA_MAX_AGE,
                "nwlng": x0,
                "nwlat": y1,
                "selng": x1,
                "selat": y0,
            }
        )
        linhas = tabela_pa(baixar_json(f"{PURPLEAIR}/sensors?{q}", cabecalhos=cab, timeout=90))
        gasto_descoberta = custo_pa(len(CAMPOS_PA_DESCOBERTA), len(linhas))
        # O gasto da descoberta sai do saldo aqui, para a conta do dia medir só a consulta regular.
        meio = saldo_pa(chave)
        if antes is not None and meio is not None and antes >= meio:
            gasto_descoberta = antes - meio
            antes = meio
            p["saldo_inicio"] = None
        meta_ant = p.get("meta") or {}
        meta = {}
        for x in linhas:
            idx, lat, lon = x.get("sensor_index"), x.get("latitude"), x.get("longitude")
            if not isinstance(idx, int) or not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                continue
            if not no_poligono(lon, lat, anel):
                continue
            k = str(idx)
            ant = meta_ant.get(k, {})
            if ant.get("lat") == num(lat, 6) and ant.get("lon") == num(lon, 6) and "mun" in ant:
                mun, uf = ant["mun"], ant["uf"]
            else:
                mun, uf = municipio_em(lon, lat)
            meta[k] = {"nome": x.get("name"), "lat": num(lat, 6), "lon": num(lon, 6), "mun": mun, "uf": uf,
                       "dono": dono_por_nome(x.get("name")), "pa": True}
        p["meta"] = meta
        p["descoberto_em"] = agora
    # Todo PurpleAir da região, menos os que a rede do Acre publica (leitura nas
    # últimas 2 h): os que a RedeAr repassa também, para aparecerem no valor e
    # na escala da PurpleAir (o AQI da média de 10 min), e não na da RedeAr.
    ufac = estado.get("ufac", {})
    alvo = [k for k in p["meta"] if not vivo_ha(ufac, k, agora, 7200)]
    p["alvo"] = len(alvo)
    novas = 0
    for i in range(0, len(alvo), 500):
        lote = alvo[i : i + 500]
        q = urllib.parse.urlencode({"fields": ",".join(CAMPOS_PA), "show_only": ",".join(lote), "max_age": 600})
        cru = baixar_json(f"{PURPLEAIR}/sensors?{q}", cabecalhos=cab, timeout=90)
        linhas = tabela_pa(cru)
        gasto_previsto += custo_pa(len(CAMPOS_PA), len(linhas))
        # Os sensores reportam a cada 2 min: o instante do dado da resposta vale para todos.
        t_dado = cru.get("data_time_stamp") or cru.get("time_stamp")
        for x in linhas:
            k = str(x.get("sensor_index"))
            t = x.get("last_seen", t_dado)
            if k not in p["meta"] or not isinstance(t, (int, float)):
                continue
            fl = x.get("channel_flags") if isinstance(x.get("channel_flags"), int) else None
            # Os dois canais degradados: o mapa da PurpleAir mostra "sem dado".
            pm = None if fl == 3 else num(canal(x.get("pm2.5_10minute")), 1)
            novas += guardar_leitura(p, k, float(t), pm, fl, {}, agora)
    # Quem não saiu na consulta desta hora não é mais alvo: fica só a série acumulada.
    for k in p["meta"]:
        p["meta"][k]["tol"] = conf["PURPLEAIR_INTERVALO_MIN"] + 15
    depois = saldo_pa(chave)
    f["saldo"] = depois if depois is not None else antes
    # O saldo da PurpleAir demora a descontar: medido logo depois, o gasto da
    # rodada às vezes sai 0. Entre o início de uma rodada e o da seguinte nada
    # mais gasta pontos, então essa diferença é o custo real da anterior.
    gasto = antes - depois if antes is not None and depois is not None and antes > depois else None
    ant = p.get("saldo_inicio")
    if gasto is None and isinstance(ant, int) and antes is not None and ant > antes:
        gasto = ant - antes
    if gasto is None:
        gasto = f.get("gastoRodada") or gasto_previsto
    p["saldo_inicio"] = antes
    f["gastoRodada"] = gasto
    f["gastoDia"] = int(gasto * 86400 / intervalo)
    if gasto_descoberta:
        f["gastoDescoberta"] = gasto_descoberta
    f["nota"] = f"{len(alvo)} sensores consultados a cada {conf['PURPLEAIR_INTERVALO_MIN']} min"
    podar(p, agora)
    return f"{len(p['meta'])} sensores na Amazônia Legal, {len(alvo)} consultados, {novas} leituras novas, gasto {gasto} pontos, saldo {f['saldo']}"


def publicar_purpleair(p: dict, agora: float) -> list:
    t0, n = grade_sensores(agora)
    return [i for i in (item_publicado("purpleair", k, m, p, t0, n) for k, m in (p.get("meta") or {}).items()) if i]


# ---------------------------------------------------------------------------
# OpenAQ v3 (com chave)


def atualizar_openaq(estado: dict, agora: float, anel, conf: dict, fontes: dict) -> str | None:
    o = estado.setdefault("openaq", {})
    f = fontes.setdefault("openaq", {"em": None, "erro": None})
    chave, nota = ler_chave(CHAVE_OPENAQ)
    intervalo = conf["OPENAQ_INTERVALO_MIN"] * 60
    if not chave:
        f["nota"] = nota
        f["erro"] = None
        return None
    if agora - o.get("consultado_em", 0) < intervalo - 30 and o.get("meta") is not None:
        return None
    o["consultado_em"] = agora
    cab = {"X-API-Key": chave}
    if agora - o.get("descoberto_em", 0) >= DESCOBERTA_S or o.get("meta") is None:
        x0, y0, x1, y1 = bbox_al(anel)
        meta = {}
        for pagina in range(1, 11):
            q = urllib.parse.urlencode({"bbox": f"{x0},{y0},{x1},{y1}", "limit": 1000, "page": pagina})
            cru = baixar_json(f"{OPENAQ}/locations?{q}", cabecalhos=cab, timeout=90)
            resultados = cru.get("results") if isinstance(cru, dict) else None
            for loc in resultados or []:
                lid = loc.get("id")
                c = loc.get("coordinates") or {}
                lat, lon = c.get("latitude"), c.get("longitude")
                if not isinstance(lid, int) or not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                    continue
                if not no_poligono(lon, lat, anel) or loc.get("isMobile"):
                    continue
                pm25 = [s.get("id") for s in loc.get("sensors") or [] if ((s.get("parameter") or {}).get("name")) == "pm25"]
                if not pm25:
                    continue
                mun, uf = municipio_em(lon, lat)
                provedor = (loc.get("provider") or {}).get("name")
                dono = (loc.get("owner") or {}).get("name")
                meta[str(lid)] = {
                    "nome": loc.get("name"),
                    "lat": num(lat, 6),
                    "lon": num(lon, 6),
                    "mun": mun,
                    "uf": uf,
                    "dono": " · ".join(x for x in (dono, provedor) if x) or None,
                    "pa": False,
                    "sensor": pm25[0],
                    # Monitor de referência ou baixo custo: o valor vale como publicado.
                    "monitor": bool(loc.get("isMonitor")),
                    "tol": 90,
                }
            if not resultados or len(resultados) < 1000:
                break
        o["meta"] = meta
        o["descoberto_em"] = agora
    novas = 0
    for k, m in o["meta"].items():
        cru = baixar_json(f"{OPENAQ}/locations/{k}/latest", cabecalhos=cab)
        for x in (cru.get("results") if isinstance(cru, dict) else None) or []:
            if x.get("sensorsId") != m.get("sensor"):
                continue
            t = iso_para_s((x.get("datetime") or {}).get("utc"))
            v = canal(x.get("value"))
            if t is None:
                continue
            novas += guardar_leitura(o, k, t, num(v), None, {}, agora)
        time.sleep(1.1)  # 60 pedidos por minuto
    podar(o, agora)
    f["nota"] = f"{len(o['meta'])} locais a cada {conf['OPENAQ_INTERVALO_MIN']} min"
    return f"{len(o['meta'])} locais na Amazônia Legal, {novas} leituras novas"


def publicar_openaq(o: dict, agora: float) -> list:
    t0, n = grade_sensores(agora)
    return [i for i in (item_publicado("openaq", k, m, o, t0, n) for k, m in (o.get("meta") or {}).items()) if i]


# ---------------------------------------------------------------------------
# MonitorAr (MMA)


def na_amazonia_legal(e: dict) -> bool:
    uf = ((e.get("municipio") or {}).get("sgUf")) or ""
    try:
        lon = float(e.get("nuLongitude"))
    except (TypeError, ValueError):
        return False
    return uf in UFS_AL and (uf != "MA" or lon <= MERIDIANO_MA)


def ler_estacao_monitorar(e: dict, agora: float, acumulado: dict | None) -> dict | None:
    try:
        lat, lon = float(e.get("nuLatitude")), float(e.get("nuLongitude"))
    except (TypeError, ValueError):
        return None
    ult = monitorar_para_s(e.get("dtUltimaAtualizacao"))
    # Data no futuro (há uma estação com 2066) não é "atualizada agora".
    if ult is not None and ult > agora + 3600:
        ult = None
    atual = e.get("indiceQualidadeArAtual") or {}
    med = atual.get("medicao") or {}
    t_atual = monitorar_para_s(med.get("dtMedicao"))
    if t_atual is not None and t_atual > agora + 3600:
        t_atual = None
    polu = {} if acumulado is None else {k: dict(v, med=dict(v["med"])) for k, v in acumulado.get("polu", {}).items()}
    for p in e.get("poluentes") or []:
        nome = p.get("noPoluente")
        if not isinstance(nome, str):
            continue
        alvo = polu.setdefault(nome, {"desc": p.get("dsPoluente"), "med": {}})
        for m in p.get("medicoes") or []:
            t = monitorar_para_s(m.get("dtMedicao"))
            v = num(m.get("indiceQualidadeAr"))
            if t is None or v is None or t > agora + 3600:
                continue
            cl = (m.get("classificacaoIqAr") or {}).get("id")
            alvo["med"][str(int(t))] = [v, cl if isinstance(cl, int) else None, m.get("stDadoValidado") is True]
    for alvo in polu.values():
        alvo["med"] = {t: v for t, v in alvo["med"].items() if agora - int(t) <= JANELA_S + 3600}
    # O "última atualização" do cadastro às vezes fica atrás das próprias medições.
    for alvo in polu.values():
        for t in alvo["med"]:
            ult = max(ult or 0, int(t))
    mun = e.get("municipio") or {}
    return {
        "id": e.get("idEstacao"),
        "nome": e.get("noEstacao"),
        "mun": mun.get("noMunicipio"),
        "uf": mun.get("sgUf"),
        "lat": lat,
        "lon": lon,
        "orgao": e.get("noFonteDados"),
        "ult": ult,
        "atual": None
        if t_atual is None or num(med.get("indiceQualidadeAr")) is None
        else {
            "t": t_atual,
            "iqar": num(med.get("indiceQualidadeAr")),
            "cl": (atual.get("classificacaoIqAr") or {}).get("id"),
            "nomeCl": (atual.get("classificacaoIqAr") or {}).get("noClassificacao"),
            "pol": (atual.get("poluente") or {}).get("noPoluente"),
        },
        "polu": polu,
    }


def atualizar_monitorar(estado: dict, agora: float) -> str | None:
    m = estado.setdefault("monitorar", {})
    if agora - m.get("em", 0) < MONITORAR_S and m.get("estacoes"):
        return None
    todas = baixar_json(f"{MONITORAR}/estacao/todas", timeout=90)
    al = [e for e in todas if isinstance(e, dict) and na_amazonia_legal(e)]
    ids = [str(e["idEstacao"]) for e in al if isinstance(e.get("idEstacao"), int)]
    detalhes = {}
    if ids:
        for e in baixar_json(f"{MONITORAR}/estacao/por-ids?ids={','.join(ids)}", timeout=90):
            if isinstance(e, dict) and isinstance(e.get("idEstacao"), int):
                detalhes[e["idEstacao"]] = e
    anteriores = m.get("estacoes", {})
    estacoes = {}
    for e in al:
        d = detalhes.get(e["idEstacao"], e)
        lida = ler_estacao_monitorar(d, agora, anteriores.get(str(e["idEstacao"])))
        if lida:
            estacoes[str(e["idEstacao"])] = lida
    m["estacoes"] = estacoes
    m["em"] = agora
    vivas = sum(1 for e in estacoes.values() if e["ult"] and agora - e["ult"] <= JANELA_S)
    return f"{len(estacoes)} estações na Amazônia Legal, {vivas} com dado nas últimas 48 h"


def publicar_monitorar(m: dict, agora: float, fioares: dict | None = None) -> dict:
    """
    As estações oficiais. A da Rede FioAres sai pela própria FioAres (a fonte
    direta; o MonitorAr só repassa o IQAr dela), com a concentração; sem
    resposta da FioAres há mais de 3 h, volta a cópia do MonitorAr.
    """
    h0, horas = grade_horaria(agora)
    fio = {}
    if fioares and agora - fioares.get("em", 0) <= FIOARES_VALIDADE_S:
        fio = dict(fioares.get("estacoes", {}))
    lista = []
    for e in m.get("estacoes", {}).values():
        par = next(
            (k for k, f in fio.items() if distancia_m(e["lon"], e["lat"], f["lon"], f["lat"]) <= MESMA_ESTACAO_M),
            None,
        )
        if par is not None:
            # O id do MonitorAr fica: links e fichas abertas continuam valendo.
            lista.append(dict(publicar_fioares(fio.pop(par), h0, horas), id=e["id"]))
            continue
        polu = []
        for nome, p in sorted(e["polu"].items()):
            pontos = [(int(t), v) for t, v in p["med"].items()]
            iqar = serie_na_grade([(t, v[0]) for t, v in pontos], h0, 3600, horas, arredondar=False)
            if all(v is None for v in iqar):
                continue
            cl = serie_na_grade([(t, v[1]) for t, v in pontos], h0, 3600, horas, arredondar=False)
            val = serie_na_grade([(t, 1 if v[2] else 0) for t, v in pontos], h0, 3600, horas, arredondar=False)
            polu.append({"nome": nome, "desc": p.get("desc"), "iqar": iqar, "cl": cl, "val": val})
        a = e.get("atual")
        lista.append(
            {
                "id": e["id"],
                "nome": e["nome"],
                "mun": e["mun"],
                "uf": e["uf"],
                "lat": e["lat"],
                "lon": e["lon"],
                "orgao": e["orgao"],
                "ult": ms(e["ult"]) if e.get("ult") else None,
                "atual": None if not a else dict(a, t=ms(a["t"])),
                "polu": polu,
            }
        )
    # Estação da FioAres que o MonitorAr ainda não lista.
    for k, f in fio.items():
        lista.append(dict(publicar_fioares(f, h0, horas), id=ID_BASE_FIOARES + zlib.crc32(k.encode()) % 10_000_000))
    lista.sort(key=lambda e: (e.get("uf") or "", e.get("mun") or "", e.get("nome") or ""))
    return {"h0": ms(h0), "horas": horas, "lista": lista}



# ---------------------------------------------------------------------------
# Rede FioAres (Fiocruz/MMA)

# Como o MonitorAr escreve o nome do poluente (a FioAres usa a sigla simples).
NOME_POLUENTE = {"MP2,5": "MP₂,₅", "MP10": "MP₁₀", "O3": "O₃", "NO2": "NO₂", "SO2": "SO₂", "CO": "CO"}
# Classificação da FioAres (texto) → id do MonitorAr (1 Boa … 5 Péssima).
CLASSE_FIOARES = {"boa": 1, "moderada": 2, "ruim": 3, "muito ruim": 4, "péssima": 5, "pessima": 5}


def ler_estacao_fioares(e: dict, agora: float, anel, acumulado: dict | None) -> dict | None:
    """
    Uma estação de `/estacoes` da FioAres. Fica cada hora que a própria rede
    não invalidou (`flag` "I" ou `dadoValidado` ≠ 1: o 99999 de aparelho fora,
    o negativo) com a concentração, o IQAr e a classificação dela — o IQAr só
    quando ela o calcula — e a marca de validação ("Pré-validado: DOCX_RANGE").
    Horário de Brasília, sem fuso, como no MonitorAr.
    """
    try:
        lat, lon = float(e.get("nuLatitude")), float(e.get("nuLongitude"))
    except (TypeError, ValueError):
        return None
    ide = e.get("idEstacao")
    if not isinstance(ide, str) or not ide or (anel is not None and not no_poligono(lon, lat, anel)):
        return None
    polu = {} if acumulado is None else {k: dict(v, med=dict(v["med"])) for k, v in acumulado.get("polu", {}).items()}
    for m in e.get("medicoes") or []:
        sigla = m.get("sigla")
        if sigla not in NOME_POLUENTE:
            continue  # temperatura, umidade, pressão
        alvo = polu.setdefault(NOME_POLUENTE[sigla], {"desc": m.get("parametro"), "med": {}})
        for d in m.get("dados") or []:
            t = monitorar_para_s(d.get("data"))
            v = num(d.get("valor"))
            if t is None or v is None or t > agora + 3600 or d.get("flag") == "I" or d.get("dadoValidado") != 1:
                continue
            nota = d.get("flagDescricao")
            alvo["med"][str(int(t))] = [
                v,
                num(d.get("iqar")),
                CLASSE_FIOARES.get(str(d.get("classificacao") or "").strip().lower()),
                # "Pré-validado" puro é o normal; só a marca com motivo vai adiante.
                nota if isinstance(nota, str) and nota.strip() not in ("", "Pré-validado") else None,
            ]
    for alvo in polu.values():
        alvo["med"] = {t: v for t, v in alvo["med"].items() if agora - int(t) <= JANELA_S + 3600}
    ult = max((int(t) for a in polu.values() for t in a["med"]), default=None)
    return {
        "id": ide,
        "nome": e.get("noEstacao"),
        "mun": e.get("noMunicipio"),
        "uf": e.get("sgUF"),
        "lat": lat,
        "lon": lon,
        "orgao": e.get("fonteDados") or "FioAres",
        "ult": ult,
        "polu": polu,
    }


def atualizar_fioares(estado: dict, agora: float, anel) -> str | None:
    f = estado.setdefault("fioares", {})
    if agora - f.get("em", 0) < FIOARES_S and f.get("estacoes"):
        return None
    # Datas puras de Brasília: de dois dias atrás até hoje cobre as 48 h.
    hoje = datetime.fromtimestamp(agora, BRT).date()
    q = urllib.parse.urlencode({"dtInicio": (hoje - timedelta(days=2)).isoformat(), "dtFim": hoje.isoformat()})
    cru = baixar_json(f"{FIOARES}/estacoes?{q}", timeout=60)
    if not isinstance(cru, list):
        raise RuntimeError("resposta sem a lista de estações")
    anteriores = f.get("estacoes", {})
    estacoes = {}
    for e in cru:
        lida = ler_estacao_fioares(e, agora, anel, anteriores.get(e.get("idEstacao"))) if isinstance(e, dict) else None
        if lida:
            estacoes[lida["id"]] = lida
    f["estacoes"] = estacoes
    f["em"] = agora
    com_iqar = sum(1 for e in estacoes.values() for p in e["polu"].values() for v in p["med"].values() if v[1] is not None)
    medidas = sum(len(p["med"]) for e in estacoes.values() for p in e["polu"].values())
    return f"{len(estacoes)} estações na Amazônia Legal; {medidas} horas medidas, {com_iqar} com IQAr da rede"


def publicar_fioares(e: dict, h0: float, horas: int) -> dict:
    """A estação da FioAres no formato das estações publicadas, mais a concentração (`conc`) do MP2,5."""
    polu = []
    conc = None
    atual = None
    for nome, p in sorted(e["polu"].items()):
        pontos = sorted((int(t), v) for t, v in p["med"].items())
        grade = lambda k: serie_na_grade([(t, v[k]) for t, v in pontos], h0, 3600, horas, arredondar=False)  # noqa: E731
        iqar = grade(1)
        if any(v is not None for v in iqar):
            val = serie_na_grade([(t, 1) for t, v in pontos if v[1] is not None], h0, 3600, horas, arredondar=False)
            polu.append({"nome": nome, "desc": p.get("desc"), "iqar": iqar, "cl": grade(2), "val": val})
        if nome == "MP₂,₅" and pontos:
            conc = {"pol": nome, "v": grade(0), "fl": grade(3)}
        for t, v in pontos:
            if v[1] is not None and (atual is None or t > atual["t"] or (t == atual["t"] and v[1] > atual["iqar"])):
                nome_cl = next((k for k, i in CLASSE_FIOARES.items() if i == v[2]), None)
                atual = {"t": t, "iqar": v[1], "cl": v[2], "nomeCl": nome_cl.capitalize() if nome_cl else None, "pol": nome}
    return {
        "nome": e["nome"],
        "mun": e["mun"],
        "uf": e["uf"],
        "lat": e["lat"],
        "lon": e["lon"],
        "orgao": e["orgao"],
        "ult": ms(e["ult"]) if e.get("ult") else None,
        "atual": None if not atual else dict(atual, t=ms(atual["t"])),
        "polu": polu,
        "fonte": "fioares",
        "conc": conc,
    }


# ---------------------------------------------------------------------------
# CAMS global (Open-Meteo)


def url_cams(celulas) -> str:
    q = urllib.parse.urlencode(
        {
            "latitude": ",".join(f"{c[1]:g}" for c in celulas),
            "longitude": ",".join(f"{c[0]:g}" for c in celulas),
            "hourly": ",".join(VARS_CAMS),
            "past_days": 2,
            "forecast_days": 1,
            "domains": "cams_global",
            "timezone": "GMT",
            "timeformat": "unixtime",
        }
    )
    return f"{OPEN_METEO}/v1/air-quality?{q}"


class LimiteOpenMeteo(RuntimeError):
    """HTTP 429 do Open-Meteo, com até quando esperar (epoch s)."""

    def __init__(self, texto: str, ate: float):
        super().__init__(texto)
        self.ate = ate


def espera_do_limite(texto: str, agora: float) -> float | None:
    """
    Até quando esperar depois de um 429 do Open-Meteo, pelo limite que
    estourou: o do minuto (+1 min), o da hora (a próxima hora cheia) ou o do
    dia (a próxima meia-noite UTC). `None` se não é 429.
    """
    if "HTTP 429" not in texto:
        return None
    if "Daily" in texto:
        return (agora // 86400 + 1) * 86400 + 300
    if "Hourly" in texto:
        return (agora // 3600 + 1) * 3600 + 60
    return agora + 90


def ler_lote_cams(cru, n: int, i: int) -> dict:
    """A resposta de um lote → {tempos, vals por variável (n células), unidades}."""
    if isinstance(cru, dict):
        cru = [cru]
    if not isinstance(cru, list) or len(cru) != n:
        raise ValueError(f"lote {i}: {len(cru) if isinstance(cru, list) else '?'} respostas para {n} pontos")
    tempos = None
    vals = {v: [] for v in VARS_CAMS}
    unidades = {}
    for r in cru:
        h = r.get("hourly") or {}
        t = h.get("time")
        if tempos is None:
            tempos = t
        elif t != tempos:
            raise ValueError("horários diferentes entre pontos")
        for v in VARS_CAMS:
            vals[v].append([num(x, 3) for x in h.get(v) or [None] * len(t)])
        unidades.update(r.get("hourly_units") or {})
    return {"tempos": tempos or [], "vals": vals, "unidades": unidades}


def baixar_grade_cams(celulas, run, agora: float) -> dict | None:
    """
    As células em lotes, com pausa entre eles, retomando de onde a rodada
    anterior parou (os lotes prontos ficam em `CAMS_BRUTO.parcial`, da mesma
    rodada do modelo). Devolve a grade completa, ou `None` se ainda faltam
    lotes. Um 429 vira `LimiteOpenMeteo`, com o tempo de espera.
    """
    caminho = f"{CAMS_BRUTO}.parcial"
    parcial = ler_json(caminho, None)
    if not parcial or parcial.get("run") != run or parcial.get("celulas") != celulas:
        parcial = {"run": run, "celulas": celulas, "lotes": {}}
    inicio = time.time()
    pedidos = 0
    for i in range(0, len(celulas), LOTE):
        k = str(i // LOTE)
        if k in parcial["lotes"]:
            continue
        if pedidos and time.time() - inicio > CAMS_RODADA_MAX_S:
            break
        if pedidos:
            time.sleep(PAUSA_LOTE_S)
        lote = celulas[i : i + LOTE]
        try:
            cru = baixar_json(url_cams(lote), timeout=120, tentativas=1)
        except RuntimeError as e:
            ate = espera_do_limite(str(e), agora)
            if ate is not None:
                raise LimiteOpenMeteo(str(e), ate) from None
            raise
        finally:
            pedidos += 1
        parcial["lotes"][k] = ler_lote_cams(cru, len(lote), int(k))
        escrever_atomico(caminho, json.dumps(parcial, separators=(",", ":")).encode())
    n_lotes = (len(celulas) + LOTE - 1) // LOTE
    if len(parcial["lotes"]) < n_lotes:
        return None
    lotes = [parcial["lotes"][str(k)] for k in range(n_lotes)]
    tempos = lotes[0]["tempos"]
    if any(lt["tempos"] != tempos for lt in lotes):
        # Lotes de duas atualizações do Open-Meteo: começa de novo.
        os.remove(caminho)
        raise ValueError("lotes com horários diferentes; a grade será baixada de novo")
    unidades = {}
    for lt in lotes:
        unidades.update(lt["unidades"])
    os.remove(caminho)
    return {
        "tempos": tempos,
        "celulas": celulas,
        "vals": {v: [s for lt in lotes for s in lt["vals"][v]] for v in VARS_CAMS},
        "unidades": {v: unidades.get(v, "") for v in VARS_CAMS},
    }


def atualizar_cams(estado: dict, agora: float, anel) -> str | None:
    c = estado.setdefault("cams", {})
    # Depois de um 429, nada de Open-Meteo até o limite zerar.
    if agora < c.get("espera_ate", 0):
        return None
    run = c.get("run")
    if agora - c.get("meta_em", 0) >= META_S:
        try:
            meta = baixar_json(f"{OPEN_METEO}/data/cams_global/static/meta.json")
            c["meta_em"] = agora
            run = meta.get("last_run_initialisation_time")
            c["disponivel"] = meta.get("last_run_availability_time")
        except Exception as e:  # noqa: BLE001 — sem meta, vale o relógio
            print(f"cams: meta.json falhou — {e}", file=sys.stderr)
    precisa = run != c.get("baixado_run") or agora - c.get("baixado_em", 0) >= CAMS_MAX_S or not os.path.exists(CAMS_BRUTO)
    c["run"] = run
    if not precisa:
        return None
    celulas = grade_cams(anel)
    t0 = time.time()
    try:
        bruto = baixar_grade_cams(celulas, run, agora)
    except LimiteOpenMeteo as e:
        c["espera_ate"] = e.ate
        raise RuntimeError(f"{e} — nova tentativa às {iso(e.ate)}") from None
    if bruto is None:
        return f"grade do CAMS em andamento ({time.time() - t0:.0f} s); continua na próxima rodada"
    bruto["run"] = run
    escrever_atomico(CAMS_BRUTO, json.dumps(bruto, separators=(",", ":")).encode())
    c["baixado_em"] = agora
    c["baixado_run"] = run
    return f"grade do CAMS baixada: {len(celulas)} células, {len(bruto['tempos'])} horas"


def publicar_cams(agora: float, run) -> tuple[dict, dict] | None:
    bruto = ler_json(CAMS_BRUTO, None)
    if not bruto or not bruto.get("tempos"):
        return None
    h0, horas = grade_horaria(agora)
    tempos = bruto["tempos"]
    # Só as 48 h até a hora corrente: a previsão para depois de agora não entra na camada.
    idx = [tempos.index(h0 + k * 3600) if (h0 + k * 3600) in tempos else None for k in range(horas)]

    def recorte(serie):
        return [serie[i] if i is not None and i < len(serie) else None for i in idx]

    series = {v: [recorte(s) for s in bruto["vals"][v]] for v in VARS_CAMS}
    base = {
        "versao": VERSAO,
        "gerado": iso(agora),
        "fonte": "CAMS global (ECMWF/Copernicus) via Open-Meteo — modelo, não medição",
        "atribuicao": "Contains modified Copernicus Atmosphere Monitoring Service information",
        "run": ms(bruto["run"]) if isinstance(bruto.get("run"), (int, float)) else None,
        "passo": PASSO_CAMS,
        "h0": ms(h0),
        "horas": horas,
        "celulas": bruto["celulas"],
    }
    mapa = dict(base, pm2_5=series["pm2_5"])
    completo = dict(base, vars=VARS_CAMS, unidades=bruto.get("unidades", {}), series=series)
    return mapa, completo


# ---------------------------------------------------------------------------
# Disco


def escrever_atomico(caminho: str, dado: bytes) -> None:
    os.makedirs(os.path.dirname(caminho), exist_ok=True)
    temp = f"{caminho}.parcial-{os.getpid()}"
    with open(temp, "wb") as f:
        f.write(dado)
    os.replace(temp, caminho)


def ler_json(caminho: str, padrao):
    try:
        with open(caminho) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return padrao


def escrever_json(nome: str, dado) -> int:
    corpo = json.dumps(dado, separators=(",", ":"), ensure_ascii=False).encode()
    escrever_atomico(os.path.join(PASTA, nome), corpo)
    return len(corpo)


def marcar(fontes: dict, nome: str, agora: float, erro: Exception | None) -> None:
    f = fontes.setdefault(nome, {"em": None, "erro": None})
    if erro is None:
        f["em"] = ms(agora)
        f["erro"] = None
    else:
        f["erro"] = str(erro)[:300]


def migrar_valores(estado: dict) -> None:
    """
    Estado de antes de `VALORES` (séries com a LRAPA do AmaView): apaga as
    leituras guardadas das fontes que eram corrigidas, para a série não
    misturar as duas réguas. A UFAC sempre publicou o próprio valor e fica.
    """
    if estado.get("valores") == VALORES:
        return
    for nome in ("redear", "purpleair", "openaq"):
        f = estado.get(nome)
        if isinstance(f, dict):
            f.pop("leituras", None)
            f.pop("ultimas", None)
            f.pop("serie_em", None)
            f.pop("consultado_em", None)
    # A AirGradient mudou de API (ids do mapa): começa do zero.
    estado.pop("airgradient", None)
    estado["valores"] = VALORES


def rodada(agora: float | None = None) -> dict:
    agora = agora if agora is not None else time.time()
    os.makedirs(PASTA, exist_ok=True)
    estado = ler_json(ESTADO, {})
    migrar_valores(estado)
    fontes = estado.setdefault("fontes", {})
    anel = carregar_anel()
    conf = ler_conf()
    pausas = estado.setdefault("pausas", {})
    inicio = time.monotonic()
    falhas = 0
    tentadas = 0

    def tentar(nome: str, fn, limite: float = PRAZO_FONTE_S) -> None:
        nonlocal falhas, tentadas
        p = pausas.get(nome, {})
        if agora < p.get("ate", 0):
            return  # fora do ar há pouco: fica com o que já tinha
        resta = ORCAMENTO_RODADA_S - (time.monotonic() - inicio)
        if resta < 5:
            print(f"{nome}: fica para a próxima rodada (sem tempo nesta)", file=sys.stderr)
            return
        tentadas += 1
        try:
            with prazo(min(limite, resta)):
                r = fn()
            pausas.pop(nome, None)
            if r:
                print(f"{nome}: {r}")
                marcar(fontes, nome, agora, None)
        except (Exception, PrazoEsgotado) as e:  # noqa: BLE001 — uma fonte fora não derruba as outras
            falhas += 1
            marcar(fontes, nome, agora, e)
            print(f"{nome}: falhou — {e}", file=sys.stderr)
            if isinstance(e, ERROS_DE_REDE):
                seguidas = p.get("seguidas", 0) + 1
                pausas[nome] = {"seguidas": seguidas, "ate": agora + PAUSA_FONTE_S if seguidas >= 2 else 0}
                if seguidas >= 2:
                    print(f"{nome}: fora do ar; nova tentativa em {PAUSA_FONTE_S // 60} min", file=sys.stderr)
            else:
                pausas.pop(nome, None)

    tentar("ufac", lambda: atualizar_ufac(estado, agora))
    tentar("redear", lambda: atualizar_redear(estado, agora, anel))
    tentar("airgradient", lambda: atualizar_airgradient(estado, agora, anel))
    # As duas com chave: sem arquivo de chave, `nota` = "sem chave" e nada é pedido.
    tentar("purpleair", lambda: atualizar_purpleair(estado, agora, anel, conf, fontes))
    tentar("openaq", lambda: atualizar_openaq(estado, agora, anel, conf, fontes))
    tentar("monitorar", lambda: atualizar_monitorar(estado, agora))
    tentar("fioares", lambda: atualizar_fioares(estado, agora, anel))
    tentar("cams", lambda: atualizar_cams(estado, agora, anel), PRAZO_CAMS_S)

    sensores, municipios = publicar_ufac(estado.get("ufac", {}), agora)
    sensores["lista"] = juntar_sensores(
        {
            "ufac": sensores["lista"],
            "redear": publicar_redear(estado.get("redear", {}), agora),
            "purpleair": publicar_purpleair(estado.get("purpleair", {}), agora),
            "airgradient": publicar_airgradient(estado.get("airgradient", {}), agora),
            "openaq": publicar_openaq(estado.get("openaq", {}), agora),
        },
        agora,
    )
    estacoes = publicar_monitorar(estado.get("monitorar", {}), agora, estado.get("fioares"))
    tamanho = escrever_json(
        "pontos.json",
        {
            "versao": VERSAO,
            "gerado": iso(agora),
            "sensores": sensores,
            "municipios": municipios,
            "estacoes": estacoes,
            "fontes": fontes,
        },
    )
    publicado = f"pontos.json {tamanho // 1024} KB"

    # A grade do modelo só é reescrita quando a hora vira ou a grade muda.
    c = estado.get("cams", {})
    marca = [grade_horaria(agora)[0], c.get("baixado_em")]
    if c.get("publicado") != marca or not os.path.exists(os.path.join(PASTA, "cams.json")):
        cams = publicar_cams(agora, c.get("run"))
        if cams:
            publicado += f", cams.json {escrever_json('cams.json', cams[0]) // 1024} KB"
            publicado += f", cams-series.json {escrever_json('cams-series.json', cams[1]) // 1024} KB"
            c["publicado"] = marca

    escrever_atomico(ESTADO, json.dumps(estado, separators=(",", ":")).encode())
    vivos: dict = {}
    for s in sensores["lista"]:
        if agora * 1000 - s["ult"]["t"] <= JANELA_S * 1000:
            vivos[s["fonte"]] = vivos.get(s["fonte"], 0) + 1
    return {
        "falhas": falhas,
        "tentadas": tentadas,
        "sensores": len(sensores["lista"]),
        "vivos": sum(vivos.values()),
        "vivosPorFonte": vivos,
        "estacoes": len(estacoes["lista"]),
        "publicado": publicado,
    }


def main() -> None:
    r = rodada()
    por_fonte = ", ".join(f"{k} {v}" for k, v in sorted(r["vivosPorFonte"].items()))
    print(
        f"rodada: {r['sensores']} sensores ({r['vivos']} com dado em 48 h: {por_fonte}), {r['estacoes']} estações oficiais, "
        f"{r['falhas']} fontes falharam · {r['publicado']}"
    )
    sys.exit(1 if r["tentadas"] and r["falhas"] == r["tentadas"] else 0)


if __name__ == "__main__":
    main()
