#!/usr/bin/env python3
"""
Rastreio e previsão das células de chuva do radar de Santarém para o AmaView:
o pyForTraCC sobre as varreduras do SIPAM (`sbsn`) e, quando o SIPAM não tem
a varredura, da REDEMET (`rdsn`, o mesmo radar), que o espelho do radar
(`amaview-dados@radar`) já guarda. Só Santarém.

- **Sem download.** Lê os PNGs do espelho (`/var/cache/amaview-dados/dados/radar`),
  montado só para leitura; roda sem rede (`docker run --network none`).
- **Uma grade para as duas fontes** (`radar.py`): o PNG filtrado com o filtro
  do site e levado a pontos de 0,01° no alcance do SIPAM (239 km).
- **Fonte de cada horário (de 10 em 10 min):** o SIPAM, se há varredura a até
  5 min do horário; senão a REDEMET, quando o SIPAM está fora do ar (nenhuma
  varredura na última hora) ou o horário já tem 30 min (o SIPAM publica com
  10–21 min de atraso). Um horário sem nenhuma das duas, depois de 30 min, fica
  de fora. O rastreio só anda para a frente, em ordem.
- **Parâmetros (pedido do usuário, 05/12/2026):** núcleos de 20, 35 e 40 dBZ
  (`>=`), 3 pontos no mínimo, sobreposição mínima de 5%, 10 min entre quadros;
  a previsão usa até as 3 últimas imagens para os vetores (`observation_window`)
  e vai a 1 h, de 10 em 10 min.
- **Previsão por rede recorrente (GRU), só inferência** (`previsao.py`): o
  modelo é treinado no Mac do usuário (`~/AmaView-treino-radar`) e vem no
  repositório, em `modelos/gru.pt` (/app/modelos/gru.pt no container).
  Sem o arquivo, ou num erro, a previsão é a persistência sobre os polígonos.
- **O dado como a fonte publica:** dBZ do SIPAM (classe) ou da REDEMET (0,5 dBZ),
  sem correção; cada quadro diz a fonte.

Saída (abaixo de RASTREIO_PUBLICA, servida pelo nginx em /rastreio-radar/vN/):

  rastreio-radar/v1/indice.json                      quadros (o app lê a cada minuto)
  rastreio-radar/v1/quadros/AAAAMMDDHHNN.geojson     contornos (k: "c") e trajetórias (k: "t")
  rastreio-radar/v1/previsao/AAAAMMDDHHNN.geojson    contornos previstos (k: "p", h = minutos)

AAAAMMDDHHNN é o horário de 10 min (UTC) a que a varredura foi atribuída; a
varredura real vai em "varredura" (AAAAMMDDHHNNSS) no quadro. Um quadro
publicado nunca muda; o índice é refeito do disco.

  rastreio.py              uma rodada (o que o container roda)
  rastreio.py precisa      sai 0 se há horário novo pronto, 1 se não (ExecCondition; só biblioteca padrão)
"""
import gzip
import json
import math
import os
import pathlib
import re
import shutil
import sys
import tempfile
import time
from datetime import datetime, timedelta, timezone

VERSAO = 1
RADAR = pathlib.Path(os.environ.get('RASTREIO_RADAR', '/radar'))
DADOS = pathlib.Path(os.environ.get('RASTREIO_DADOS', '/dados'))
PUBLICA = pathlib.Path(os.environ.get('RASTREIO_PUBLICA', '/publica')) / 'rastreio-radar' / f'v{VERSAO}'
MODELO = os.environ.get('RASTREIO_MODELO', '')
PASTAS = {'sipam': 'sbsn/dbz', 'redemet': 'rdsn/dbz'}

JANELA = timedelta(hours=48)
CADENCIA = 10  # min entre quadros
TOLERANCIA = timedelta(minutes=5)  # varredura até 5 min do horário
ESPERA_SIPAM = timedelta(minutes=30)  # depois disso, sem SIPAM, vale a REDEMET
SIPAM_FORA = timedelta(minutes=60)  # SIPAM sem varredura nesse tempo: não espera por ele
LIMIARES = [20.0, 35.0, 40.0]
MIN_PONTOS = [3, 3, 3]
SOBREPOSICAO = 5  # %
JANELA_VETOR = 3  # imagens para o vetor da persistência e da rede
# Limiares em que a rede prevê; nos outros, a persistência. Validado de 09 a 14/07/2026
# (780 origens do SIPAM): a GRU ganha nas células de 20 dBZ em todos os prazos
# (+0,011 a +0,018 de CSI, IC 95% por dia acima de zero) e não nos núcleos de 35 e 40.
REDE_NOS_LIMIARES = (20.0,)
# Fontes em que a rede prevê. Na REDEMET de 03 a 05/12/2026 (104 origens, fora da
# amostra e já na estação chuvosa) a GRU não ganhou da persistência nas células de
# 20 dBZ (−0,009 em 10 min, −0,020 em 30 min, perde em 50 de 62 origens com
# diferença em 30 min): ali vale a persistência até haver treino com a REDEMET.
REDE_NAS_FONTES = ('sipam',)
PASSOS = 6  # previsão: 6 × 10 min = 1 h
PONTOS_DA_HISTORIA = 12  # ficha: 2 h
GUARDAR_TABELAS = timedelta(hours=3)
JANELA_DE_ENTRADA = 4
LOTE = 36

KM_POR_GRAU_LAT = 110.574
KM_POR_GRAU_LON = 111.320
FMT_C = '%Y%m%d%H%M'
FMT_PYF = '%Y%m%d_%H%M'
NOME = re.compile(r'(\d{4})_(\d\d)_(\d\d)_(\d\d)_(\d\d)_(\d\d)\.png$')


def agora():
    return datetime.now(timezone.utc).replace(tzinfo=None)


def log(msg):
    print(msg, flush=True)


# ------------------------------------------------------------- horários
def varreduras(pasta):
    """{datetime da varredura: arquivo} de uma pasta do espelho (aceita prefixo no nome)."""
    out = {}
    if not pasta.is_dir():
        return out
    for f in pasta.iterdir():
        m = NOME.search(f.name)
        if m:
            out[datetime(*map(int, m.groups()))] = f
    return out


def horario(t):
    """O horário de 10 min mais próximo de `t` e a diferença."""
    base = t.replace(second=0, microsecond=0)
    base -= timedelta(minutes=base.minute % CADENCIA)
    cand = [base, base + timedelta(minutes=CADENCIA)]
    h = min(cand, key=lambda c: abs(c - t))
    return h, abs(h - t)


def por_horario(scans):
    """{horário: (datetime, arquivo)} com a varredura mais próxima de cada horário (até 5 min)."""
    out = {}
    for t, f in scans.items():
        h, d = horario(t)
        if d <= TOLERANCIA and (h not in out or d < abs(out[h][0] - h)):
            out[h] = (t, f)
    return out


def fontes(pastas=None):
    """{'sipam': {horário: (t, arq)}, 'redemet': {...}}."""
    pastas = pastas or {k: RADAR / v for k, v in PASTAS.items()}
    return {k: por_horario(varreduras(p)) for k, p in pastas.items()}


def fila(fts, depois, limite, momento=None):
    """
    [(horário, fonte, t, arq)] prontos para rastrear, em ordem, depois de `depois`:
    para no primeiro horário que ainda espera pelo SIPAM.
    """
    momento = momento or agora()
    sip, red = fts.get('sipam', {}), fts.get('redemet', {})
    ultimo_sipam = max((t for t, _ in sip.values()), default=None)
    sipam_fora = ultimo_sipam is None or momento - ultimo_sipam > SIPAM_FORA
    todos = sorted(h for h in set(sip) | set(red) if h >= limite and (depois is None or h > depois))
    if not todos:
        return []
    out = []
    h = todos[0]
    fim = todos[-1]
    while h <= fim:
        if h in sip:
            out.append((h, 'sipam') + sip[h])
        elif h in red and (sipam_fora or momento - h >= ESPERA_SIPAM):
            out.append((h, 'redemet') + red[h])
        elif h not in red and momento - h >= ESPERA_SIPAM:
            pass  # sem varredura nenhuma: fica de fora
        else:
            break  # espera o SIPAM (ou a REDEMET) deste horário
        h += timedelta(minutes=CADENCIA)
    return out


def ultimo_rastreado():
    try:
        with open(DADOS / 'saida/track/state/state.json') as f:
            return datetime.strptime(json.load(f)['last_stamp'], '%Y-%m-%d %H:%M:%S')
    except (OSError, ValueError, KeyError, TypeError):
        return None


def limite_da_janela():
    return agora() - JANELA


def precisa():
    """Há horário pronto para rastrear? (Só biblioteca padrão: roda no Python da máquina.)"""
    return bool(fila(fontes(), ultimo_rastreado(), limite_da_janela()))


# -------------------------------------------------------------- pyForTraCC
def ler(path):
    """Quadro da grade (.bin) → dBZ (NaN sem eco), linha 0 ao sul."""
    import radar

    with open(path, 'rb') as f:
        return radar.decodificar(f.read())


def name_list(entrada, saida, tmp):
    import radar

    return {
        'input_path': str(entrada) + '/',
        'output_path': str(saida) + '/',
        'temp_folder': str(tmp) + '/',
        'timestamp_pattern': '%Y%m%d%H%M',
        'pattern_position': [0, 12],
        'thresholds': list(LIMIARES),
        'min_cluster_size': list(MIN_PONTOS),
        'operator': '>=',
        'min_overlap': SOBREPOSICAO,
        'delta_time': CADENCIA,
        'delta_tolerance': 0,
        'lat_min': radar.LAT_MIN,
        'lat_max': radar.LAT_MAX,
        'lon_min': radar.LON_MIN,
        'lon_max': radar.LON_MAX,
        'y_dim': radar.NY,
        'x_dim': radar.NX,
        'y_res': radar.PASSO,
        'x_res': radar.PASSO,
        'spl_correction': True,
        'mrg_correction': True,
        'inc_correction': True,
        'opt_correction': True,
        'elp_correction': True,
        'new_correction': True,
        'new_neighbors': 3,
        'validation': True,
        'n_jobs': 1,
        'persist_uid': True,
        'save_arrays': True,
        'observation_window': JANELA_VETOR,
        'lead_time': PASSOS,
    }


def ler_varreduras(itens):
    """Lê de uma vez todas as varreduras da fila. O espelho dos radares troca de
    versão a cada 5 min e apaga a anterior: o que ficasse para ler no meio de uma
    rodada longa (a primeira tem 48 h) poderia sumir."""
    import radar

    lidos = []
    for h, fonte, t, arq in itens:
        try:
            campo = radar.codificar(radar.quadro(arq, fonte))
        except OSError as e:  # o arquivo sumiu: para aqui, sem avançar; a próxima rodada retoma
            log(f'varredura {arq.name} ({fonte}) sumiu do espelho: {e!r}; o resto fica para a próxima rodada')
            break
        except Exception as e:  # PNG truncado ou fora do formato: o horário fica sem quadro
            log(f'varredura {arq.name} ({fonte}) ilegível: {e!r}')
            continue
        lidos.append((h, fonte, t, campo))
    return lidos


def preparar(lidos, entrada):
    """Grava na entrada o quadro da grade de cada horário e lembra a fonte."""
    entrada.mkdir(parents=True, exist_ok=True)
    origem = carregar_fontes()
    for h, fonte, t, campo in lidos:
        c = h.strftime(FMT_C)
        (entrada / f'{c}.bin').write_bytes(campo)
        origem[c] = {'f': fonte, 'v': t.strftime('%Y%m%d%H%M%S')}
    salvar_fontes(origem)


def rastrear(lidos):
    import correcoes  # noqa: F401  (defeito do pyForTraCC com um só sistema; ver o módulo)
    import pyfortracc

    entrada, saida, tmp = DADOS / 'entrada', DADOS / 'saida', DADOS / 'tmp'
    for d in (entrada, saida, tmp):
        d.mkdir(parents=True, exist_ok=True)
    preparar(lidos, entrada)
    shutil.rmtree(saida / 'track/processing', ignore_errors=True)
    pyfortracc.track(name_list(entrada, saida, tmp), ler, parallel=False)
    feitos = sorted(entrada.glob('*.bin'))
    for f in feitos[:-JANELA_DE_ENTRADA]:
        f.unlink(missing_ok=True)


def carregar_fontes():
    try:
        with open(DADOS / 'fontes.json') as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def salvar_fontes(origem):
    limite = (limite_da_janela() - timedelta(hours=1)).strftime(FMT_C)
    gravar(DADOS / 'fontes.json', json.dumps({k: v for k, v in sorted(origem.items()) if k >= limite}).encode())


# ------------------------------------------------------------- publicação
def poligonal(g):
    """
    O contorno válido: o pyForTraCC às vezes grava um polígono com um buraco
    solto (GEOS: "unable to assign free hole"), que estraga a união e o
    deslocamento. `make_valid` conserta; só as partes de área ficam.
    """
    import shapely
    from shapely.geometry import MultiPolygon, Polygon

    if g is None or g.is_empty or g.is_valid:
        return g
    v = shapely.make_valid(g)
    if isinstance(v, (Polygon, MultiPolygon)):
        return v
    partes = []
    for p in getattr(v, 'geoms', []):
        if isinstance(p, Polygon):
            partes.append(p)
        elif isinstance(p, MultiPolygon):
            partes.extend(p.geoms)
    return MultiPolygon(partes) if partes else Polygon()


def num(v, casas):
    try:
        v = float(v)
    except (TypeError, ValueError):
        return None
    if math.isnan(v) or math.isinf(v):
        return None
    v = round(v, casas)
    return int(v) if casas == 0 else v


def area_km2(pontos, lat):
    import radar

    p = num(pontos, 0)
    if p is None:
        return None
    return round(p * radar.PASSO * KM_POR_GRAU_LAT * radar.PASSO * KM_POR_GRAU_LON * math.cos(math.radians(lat)), 1)


def movimento(u, v, lat):
    """Velocidade (km/h) e rumo (graus do norte, para onde vai) do vetor (graus por intervalo)."""
    u, v = num(u, 6), num(v, 6)
    if u is None or v is None:
        return {'vel': None, 'rumo': None}
    dx = u * KM_POR_GRAU_LON * math.cos(math.radians(lat))
    dy = v * KM_POR_GRAU_LAT
    return {'vel': round(math.hypot(dx, dy) * 60 / CADENCIA),
            'rumo': round((math.degrees(math.atan2(dx, dy)) + 360) % 360) % 360}


def arredondar(geo, casas=3):
    def andar(c):
        if isinstance(c[0], (int, float)):
            return [round(x, casas) for x in c]
        return [andar(x) for x in c]
    return {'type': geo['type'], 'coordinates': andar(geo['coordinates'])}


def pasta_tabelas(saida=None):
    return (saida or DADOS / 'saida') / 'track/trackingtable'


def tabelas(saida=None):
    """Carimbos (AAAAMMDDHHNN) das tabelas do pyForTraCC, em ordem."""
    return sorted(datetime.strptime(f.stem, FMT_PYF).strftime(FMT_C)
                  for f in pasta_tabelas(saida).glob('*.parquet'))


def arquivo_tabela(c, saida=None):
    return pasta_tabelas(saida) / (datetime.strptime(c, FMT_C).strftime(FMT_PYF) + '.parquet')


COLUNAS = ['threshold', 'threshold_level', 'uid', 'iuid', 'status', 'size', 'lifetime', 'expansion',
           'mean', 'max', 'inside_clusters', 'u_', 'v_', 'geometry', 'trajectory']


def ler_tabela(c, saida=None):
    import pandas as pd
    import pyarrow.parquet as pq

    arq = arquivo_tabela(c, saida)
    nomes = set(pq.read_schema(arq).names)
    return pd.read_parquet(arq, columns=[x for x in COLUNAS if x in nomes])


def chave(r):
    """Identidade de um sistema na tabela: limiar, uid e iuid (dos núcleos internos)."""
    iuid = num(r.get('iuid'), 2)
    return (num(r.get('threshold'), 0), num(r.get('uid'), 0), iuid)


class Publicador:

    def __init__(self, saida=None, publica=None, modelo=None):
        self.saida = saida or DADOS / 'saida'
        self.publica = publica or PUBLICA
        self.modelo_arq = MODELO if modelo is None else modelo
        self.rede = None
        self.previsao = {'passos': PASSOS, 'passo_min': CADENCIA, 'janela': JANELA_VETOR, 'metodo': 'persistencia',
                         'rede_limiares': [], 'rede_fontes': []}
        self._tab = {}
        self._pts = {}

    # ------------------------------------------------------------- modelo
    def carregar_modelo(self):
        if not self.modelo_arq or not os.path.isfile(self.modelo_arq):
            if self.modelo_arq:
                log(f'modelo {self.modelo_arq} não encontrado: previsão por persistência')
            return
        try:
            from previsao import PrevisaoRecorrente
            e, s, t = DADOS / 'entrada', self.saida, DADOS / 'tmp'
            self.rede = PrevisaoRecorrente(self.modelo_arq, name_list(e, s, t))
            self.previsao['metodo'] = self.rede.modo
            self.previsao['modelo'] = os.path.basename(self.modelo_arq)
            self.previsao['rede_limiares'] = [int(x) for x in REDE_NOS_LIMIARES]
            self.previsao['rede_fontes'] = list(REDE_NAS_FONTES)
            # Só inferência: os pesos vêm prontos do treino feito fora da máquina.
            log(f'rede {self.rede.modo}: weights loaded ({os.path.basename(self.modelo_arq)}), só inferência')
        except Exception as e:
            self.rede = None
            log(f'modelo não carregado ({e!r}): previsão por persistência')

    # ------------------------------------------------------------- leitura
    def tab(self, c):
        if c not in self._tab:
            from shapely import wkt

            t = ler_tabela(c, self.saida)
            t = t[t['geometry'].notna()].copy()
            t['geom'] = [poligonal(wkt.loads(g)) for g in t['geometry']]
            self._tab[c] = t
            while len(self._tab) > 40:
                del self._tab[next(iter(self._tab))]
        return self._tab[c]

    def pontos(self, c):
        if c not in self._pts:
            pts = {}
            for _, r in self.tab(c).iterrows():
                lat = r['geom'].centroid.y
                pts[chave(r)] = (area_km2(r['size'], lat), num(r['max'], 1), num(r['mean'], 1))
            self._pts[c] = pts
        return self._pts[c]

    def historia(self, c, anteriores):
        origem = datetime.strptime(c, FMT_C)
        mais_antigo = origem - timedelta(minutes=CADENCIA * (PONTOS_DA_HISTORIA - 1))
        janela = [a for a in anteriores[-(PONTOS_DA_HISTORIA - 1):]
                  if datetime.strptime(a, FMT_C) >= mais_antigo] + [c]
        out = {k: {'dt': [], 'km2': [], 'dbz': [], 'dbzm': []} for k in self.pontos(c)}
        for a in janela:
            dt = int(round((datetime.strptime(a, FMT_C) - origem).total_seconds() / 60))
            pts = self.pontos(a)
            for k, h in out.items():
                p = pts.get(k)
                if p is None:
                    continue
                h['dt'].append(dt)
                h['km2'].append(p[0])
                h['dbz'].append(p[1])
                h['dbzm'].append(p[2])
        return out

    # ------------------------------------------------------------- feições
    def sistema(self, r, geom, tipo):
        import shapely
        from shapely.geometry import mapping

        geom = geom.simplify(0)
        # As coordenadas vão com 3 casas (~100 m): arredondar à mão pode cruzar
        # um buraco com a borda. `set_precision` arredonda e mantém o polígono válido.
        fixo = poligonal(shapely.set_precision(geom, 1e-3))
        if fixo is not None and not fixo.is_empty:
            geom = fixo
        lat = geom.centroid.y
        props = {'k': tipo, 'uid': num(r.get('uid'), 0), 'iuid': num(r.get('iuid'), 2),
                 'lim': num(r.get('threshold'), 0), 'st': r.get('status') if isinstance(r.get('status'), str) else None,
                 'vida': num(r.get('lifetime'), 0), 'km2': area_km2(r.get('size'), lat),
                 'dbz': num(r.get('max'), 1), 'dbzm': num(r.get('mean'), 1),
                 'exp': num(r.get('expansion'), 1), 'nuc': num(r.get('inside_clusters'), 0)}
        props.update(movimento(r.get('u_'), r.get('v_'), lat))
        return {'type': 'Feature', 'properties': props, 'geometry': arredondar(mapping(geom))}

    def rastreado(self, c, anteriores, origem):
        from shapely import wkt
        from shapely.geometry import mapping

        t = self.tab(c)
        hist = self.historia(c, anteriores)
        contornos, trajs = [], []
        for _, r in t.iterrows():
            if r['geom'].is_empty:
                continue
            f = self.sistema(r, r['geom'], 'c')
            h = hist.get(chave(r))
            f['properties']['hist'] = h if h and len(h['dt']) > 1 else None
            contornos.append(f)
            tr = r.get('trajectory')
            if isinstance(tr, str) and tr:
                linha = wkt.loads(tr)
                for parte in getattr(linha, 'geoms', [linha]):
                    if parte.geom_type == 'LineString' and len(parte.coords) >= 2:
                        trajs.append({'type': 'Feature',
                                      'properties': {'k': 't', 'uid': num(r.get('uid'), 0), 'lim': num(r.get('threshold'), 0)},
                                      'geometry': arredondar(mapping(parte))})
        contornos.sort(key=lambda f: (f['properties']['lim'] or 0, -(f['properties']['km2'] or 0)))
        return colecao(contornos + trajs, origem)

    def previsto(self, c, anteriores, origem):
        """Contornos previstos a partir de `c`: a rede quando há; a persistência (média dos vetores na janela)."""
        from shapely.affinity import translate

        janela = [c]
        for a in reversed(anteriores):
            gap = (datetime.strptime(janela[0], FMT_C) - datetime.strptime(a, FMT_C)).total_seconds() / 60
            if len(janela) >= JANELA_VETOR or gap > CADENCIA * 1.5:
                break
            janela.insert(0, a)
        vetores = {}
        for a in janela:
            for _, r in self.tab(a).iterrows():
                u, v = num(r.get('u_'), 6), num(r.get('v_'), 6)
                if u is not None and v is not None:
                    vetores.setdefault(chave(r), []).append((u, v))
        na_rede = (origem or {}).get('f') in REDE_NAS_FONTES
        caminhos = self.caminhos(c, anteriores) if na_rede else {}
        feats = []
        t = self.tab(c)
        for passo in range(1, PASSOS + 1):
            for _, r in t.iterrows():
                if num(r.get('u_'), 6) is None or num(r.get('v_'), 6) is None or r['geom'].is_empty:
                    continue
                m = r.copy()
                cam = caminhos.get(self.na_rede(r)) if num(r.get('threshold'), 1) in REDE_NOS_LIMIARES else None
                if cam and len(cam) >= passo:
                    from previsao import redimensionado

                    dx, dy, razao, mud = cam[passo - 1]
                    g = redimensionado(translate(r['geom'], xoff=dx, yoff=dy), razao)
                    if g is None or g.is_empty:
                        continue
                    m['u_'], m['v_'] = dx / passo, dy / passo
                    m['size'] = float(r['size']) * razao if num(r.get('size'), 3) is not None else None
                    for col in ('mean', 'max'):
                        if num(r.get(col), 3) is not None:
                            m[col] = float(r[col]) + mud
                else:
                    vs = vetores.get(chave(r))
                    if not vs:
                        continue
                    u = sum(p[0] for p in vs) / len(vs)
                    v = sum(p[1] for p in vs) / len(vs)
                    g = translate(r['geom'], xoff=u * passo, yoff=v * passo)
                    m['u_'], m['v_'] = u, v
                m['status'] = 'CON'
                if num(r.get('lifetime'), 0) is not None:
                    m['lifetime'] = float(r['lifetime']) + passo * CADENCIA
                f = self.sistema(m, g, 'p')
                f['properties']['h'] = passo * CADENCIA
                feats.append(f)
        fc = colecao(feats, origem)
        fc['metodo'] = self.rede.modo if caminhos else 'persistencia'
        return fc

    def na_rede(self, r):
        lim = num(r.get('threshold'), 0)
        if lim is None or float(lim) not in LIMIARES:
            return None
        uid = r.get('iuid') if num(r.get('iuid'), 2) is not None else r.get('uid')
        if num(uid, 2) is None:
            return None
        return LIMIARES.index(float(lim)), float(uid)

    def caminhos(self, c, anteriores):
        if self.rede is None:
            return {}
        arqs = [str(arquivo_tabela(a, self.saida)) for a in anteriores + [c]]
        try:
            return self.rede.prever(arqs, PASSOS)
        except Exception as e:
            log(f'previsão da rede a partir de {c} falhou ({e!r}): persistência')
            return {}

    # ------------------------------------------------------------- rodada
    def publicar(self, origem_por_horario, limite=None):
        for sub in ('quadros', 'previsao'):
            (self.publica / sub).mkdir(parents=True, exist_ok=True)
        tabs = tabelas(self.saida)
        lim = (limite or limite_da_janela()).strftime(FMT_C)
        feitos = 0
        for i, c in enumerate(tabs):
            if c < lim:
                continue
            q = self.publica / 'quadros' / f'{c}.geojson'
            p = self.publica / 'previsao' / f'{c}.geojson'
            if q.exists() and p.exists():
                continue
            origem = origem_por_horario.get(c)
            try:
                if not q.exists():
                    gravar_json(q, self.rastreado(c, tabs[:i], origem), comprimido=True)
                    feitos += 1
                if not p.exists():
                    # Gravada mesmo vazia: senão a rede rodaria de novo a cada rodada.
                    gravar_json(p, self.previsto(c, tabs[:i], origem), comprimido=True)
            except Exception as e:  # um quadro ruim não segura os seguintes
                log(f'quadro {c} não publicado: {e!r}')
        return feitos


def colecao(feats, origem):
    fc = {'type': 'FeatureCollection', 'features': feats}
    if origem:
        fc['fonte'], fc['varredura'] = origem['f'], origem['v']
    return fc


def gravar(path, corpo):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix='.', suffix='.tmp')
    try:
        with os.fdopen(fd, 'wb') as f:
            f.write(corpo)
        os.chmod(tmp, 0o644)
        os.replace(tmp, path)
    except BaseException:
        pathlib.Path(tmp).unlink(missing_ok=True)
        raise


def gravar_json(path, dados, comprimido=False):
    corpo = json.dumps(dados, separators=(',', ':'), ensure_ascii=False).encode()
    if comprimido:
        gravar(path.with_name(path.name + '.gz'), gzip.compress(corpo, 9, mtime=0))
    gravar(path, corpo)


def indice(pub, origem_por_horario):
    quadros = []
    for f in sorted((pub.publica / 'quadros').glob('*.geojson')):
        try:
            with open(f) as src:
                fc = json.load(src)
        except (OSError, ValueError):
            continue
        sis = [x['properties'] for x in fc['features'] if x['properties'].get('k') == 'c']
        primeiro = [p for p in sis if p.get('lim') == int(LIMIARES[0])]
        dbz = [p['dbz'] for p in sis if p.get('dbz') is not None]
        o = origem_por_horario.get(f.stem) or {}
        quadros.append({'c': f.stem, 'f': (fc.get('fonte') or o.get('f') or '?')[0], 'v': fc.get('varredura') or o.get('v'),
                        'n': len(primeiro), 'km2': round(sum(p.get('km2') or 0 for p in primeiro)),
                        'dbz': max(dbz) if dbz else None,
                        'prev': (pub.publica / 'previsao' / f.name).exists()})
    gravar_json(pub.publica / 'indice.json', {
        'versao': VERSAO,
        'gerado': agora().strftime('%Y-%m-%dT%H:%M:%SZ'),
        'radar': 'Santarém',
        'fonte': 'Radar de Santarém (SIPAM/Censipam; REDEMET/DECEA quando o SIPAM não tem a varredura) · pyForTraCC',
        'cadencia_min': CADENCIA,
        'limiares_dbz': [int(x) for x in LIMIARES],
        'min_pontos': MIN_PONTOS[0],
        'sobreposicao_pct': SOBREPOSICAO,
        'grade': {'passo': 0.01},
        'previsao': pub.previsao,
        'quadros': quadros,
    })


def limpar():
    lim = limite_da_janela().strftime(FMT_C)
    for sub in ('quadros', 'previsao'):
        for f in (PUBLICA / sub).glob('*.geojson*'):
            if f.name[:12] < lim:
                f.unlink(missing_ok=True)
    corte = (agora() - GUARDAR_TABELAS).strftime(FMT_PYF)
    for sub in ('trackingtable', 'geometry'):
        for f in (DADOS / 'saida/track' / sub).rglob('*'):
            if f.is_file() and f.stem[:13] < corte:
                f.unlink(missing_ok=True)


def rodada():
    t0 = time.time()
    fts = fontes()
    itens = fila(fts, ultimo_rastreado(), limite_da_janela())
    if ultimo_rastreado() is None and itens:
        log(f'primeira rodada: {len(itens)} horários')
    lidos = ler_varreduras(itens)
    for i in range(0, len(lidos), LOTE):
        rastrear(lidos[i:i + LOTE])
    pub = Publicador()
    pub.carregar_modelo()
    origem = carregar_fontes()
    feitos = pub.publicar(origem)
    limpar()
    indice(pub, origem)
    n_sip = sum(1 for it in itens if it[1] == 'sipam')
    log(f'rodada: {len(itens)} horários ({n_sip} do SIPAM, {len(itens) - n_sip} da REDEMET), '
        f'{feitos} publicados, previsão {pub.previsao["metodo"]} ({time.time() - t0:.1f} s)')


if __name__ == '__main__':
    if sys.argv[1:] == ['precisa']:
        sys.exit(0 if precisa() else 1)
    sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
    rodada()
