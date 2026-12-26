"""
WRF da UFOPA (LabMet): a previsão regional do Leste da Amazônia, para o `previsao.py`.

- **Fonte**: FTP do LabMet (`200.139.13.53`, usuário de leitura `labmet`), pasta
  `wrf_carbonara/<AAAAMMDDHH>/`, um `wrfout_d01_<data>_<hora>` por hora. O d01 é a grade de
  9 km (a de 3 km é o d02 e a de 1 km, o d03, só no site do LabMet). O modelo parte do GFS.
- **Horários**: os do GFS no AmaView, de 3 em 3 h, até +72 h (25 dos 73 arquivos).
- **Só os campos usados são baixados.** O wrfout é NetCDF clássico (CDF-2), sem compressão:
  o cabeçalho diz onde cada campo está, e o FTP entrega o arquivo a partir de qualquer byte
  (`REST`). São ~1,5 MB de cada arquivo de 125 MB: ~35 MB por rodada em vez de 9 GB. Nada
  disso passa pelo disco: fica na memória até virar a grade publicada.
- **Conta**: `/etc/amaview/wrf.netrc` (`amaview chave wrf`), lida pelo curl. Só com TLS
  (`--ssl-reqd`) e com a chave pública do servidor conferida (o certificado é autoassinado):
  sem isso a senha não sai daqui.
- **Rodada pronta**: a pasta só ganha o nome final quando a cópia do cluster terminou (antes é
  `.<AAAAMMDDHH>.parcial`); mesmo assim os 25 arquivos são conferidos.
"""
import math
import os
import re
import struct
import subprocess
from datetime import datetime, timedelta

SERVIDOR = os.environ.get("WRF_SERVIDOR", "200.139.13.53")
PASTA = os.environ.get("WRF_PASTA", "wrf_carbonara")
NETRC = os.environ.get("WRF_NETRC", "/etc/amaview/wrf.netrc")
# SHA-256 da chave pública do vsftpd (conferida em 24/12/2026 pela Oracle e dentro do servidor).
# Mudou o certificado de lá: conferir com o LabMet e trocar aqui e em `amaview` (WRF_PINO).
PINO = os.environ.get("WRF_PINO", "sha256//IYolrC36kRiBzYNEl5Kz2fjUWSHZvwXHhlgSsHkx888=")

DOMINIO = "d01"
PASSOS = list(range(0, 73, 3))
# O cabeçalho mede ~60 KB; se um dia crescer, pede mais.
CABECALHO_B = 128 * 1024
CAMPOS = ("T2", "Q2", "PSFC", "U10", "V10", "RAINC", "RAINNC", "RAINSH")
# Dois campos a menos que isto um do outro vêm no mesmo pedido (cada pedido abre uma conexão).
JUNTAR_B = 600_000


def curl(caminho: str, faixa: tuple[int, int] | None = None, listar: bool = False) -> bytes:
    """Um pedido ao FTP: a listagem de uma pasta, ou `faixa` = (início, tamanho) de um arquivo."""
    cmd = ["curl", "-sS", "--fail", "--ssl-reqd", "--insecure", "--pinnedpubkey", PINO, "--netrc-file", NETRC]
    cmd += ["--connect-timeout", "20", "--max-time", "180", "--retry", "2", "--retry-delay", "5"]
    if listar:
        cmd.append("--list-only")
    if faixa:
        cmd += ["--range", f"{faixa[0]}-{faixa[0] + faixa[1] - 1}"]
    r = subprocess.run([*cmd, f"ftp://{SERVIDOR}/{caminho.replace(':', '%3A')}"], capture_output=True, timeout=600)
    if r.returncode:
        erro = r.stderr.decode(errors="replace").strip().splitlines()
        raise RuntimeError(f"curl {r.returncode} em {caminho}: {erro[-1] if erro else ''}")
    if faixa and len(r.stdout) != faixa[1]:
        raise RuntimeError(f"{caminho}: vieram {len(r.stdout)} de {faixa[1]} bytes")
    return r.stdout


def tem_conta() -> bool:
    try:
        return os.path.getsize(NETRC) > 0
    except OSError:
        return False


def arquivo(t: datetime, passo: int, dominio: str = DOMINIO) -> str:
    v = t + timedelta(hours=passo)
    return f"wrfout_{dominio}_{v:%Y-%m-%d_%H}:00:00"


def rodadas() -> list[str]:
    """As rodadas prontas no FTP (`AAAAMMDDHH`), da mais nova para a mais velha."""
    nomes = curl(f"{PASTA}/", listar=True).decode(errors="replace").split()
    return sorted((n.strip("/") for n in nomes if re.fullmatch(r"\d{10}/?", n)), reverse=True)


def pronta(t: datetime) -> bool:
    if f"{t:%Y%m%d%H}" not in rodadas():
        return False
    tem = set(curl(f"{PASTA}/{t:%Y%m%d%H}/", listar=True).decode(errors="replace").split())
    return all(arquivo(t, s) in tem for s in PASSOS)


# ---------------------------------------------------------------------------
# NetCDF clássico


class CabecalhoCurto(Exception):
    """O cabeçalho não coube no pedaço lido."""


def ler_cabecalho(b: bytes) -> dict:
    """Cabeçalho CDF-1/CDF-2 → {'atributos', 'vars': {nome: (forma, tipo, início, bytes)}}."""
    if b[:3] != b"CDF" or b[3] not in (1, 2):
        raise ValueError("o arquivo não é NetCDF clássico")
    desloc = ">q" if b[3] == 2 else ">i"
    p = 4

    def ler(fmt):
        nonlocal p
        n = struct.calcsize(fmt)
        if p + n > len(b):
            raise CabecalhoCurto
        v = struct.unpack_from(fmt, b, p)
        p += n
        return v[0]

    def nome():
        nonlocal p
        n = ler(">i")
        if p + n > len(b):
            raise CabecalhoCurto
        s = b[p : p + n].decode("utf-8", "replace")
        p += (n + 3) // 4 * 4
        return s

    tamanhos = {1: 1, 2: 1, 3: 2, 4: 4, 5: 4, 6: 8}

    def lista():
        ler(">i")  # a marca do tipo da lista (0 = vazia)
        return ler(">i")

    def atributos():
        nonlocal p
        out = {}
        for _ in range(lista()):
            k = nome()
            tipo, n = ler(">i"), ler(">i")
            tam = tamanhos[tipo] * n
            if p + tam > len(b):
                raise CabecalhoCurto
            cru = b[p : p + tam]
            p += (tam + 3) // 4 * 4
            if tipo == 2:
                out[k] = cru.decode("latin-1")
            elif tipo in (3, 4, 5, 6):
                v = struct.unpack(f">{n}{ {3: 'h', 4: 'i', 5: 'f', 6: 'd'}[tipo]}", cru)
                out[k] = v[0] if n == 1 else v
        return out

    ler(">i")  # quantidade de registros (Time)
    dims = [(nome(), ler(">i")) for _ in range(lista())]
    gerais = atributos()
    variaveis = {}
    for _ in range(lista()):
        n = nome()
        ids = [ler(">i") for _ in range(ler(">i"))]
        atributos()
        tipo, _tam, inicio = ler(">i"), ler(">i"), ler(desloc)
        # Time é a dimensão de registro (0 no arquivo): cada wrfout tem um horário só.
        forma = tuple(dims[i][1] or 1 for i in ids)
        variaveis[n] = (forma, tipo, inicio, tamanhos[tipo] * math.prod(forma))
    return {"atributos": gerais, "vars": variaveis}


def campo(cab: dict, nome: str, pedaco: bytes, base: int):
    """Um campo float de um horário, [sul → norte][oeste → leste], do pedaço que começa no byte `base`."""
    import numpy as np

    forma, tipo, inicio, n = cab["vars"][nome]
    if tipo != 5 or len(forma) != 3:
        raise ValueError(f"{nome} num formato inesperado")
    return np.frombuffer(pedaco, ">f4", n // 4, inicio - base).reshape(forma[1:]).astype(np.float32)


def faixas(cab: dict, nomes) -> list[tuple[int, int, list[str]]]:
    """Os pedidos (início, tamanho, campos) que trazem esses campos, juntando os vizinhos."""
    out: list = []
    for n in sorted(nomes, key=lambda n: cab["vars"][n][2]):
        ini, tam = cab["vars"][n][2:]
        if out and ini - sum(out[-1][:2]) <= JUNTAR_B:
            out[-1] = (out[-1][0], ini + tam - out[-1][0], [*out[-1][2], n])
        else:
            out.append((ini, tam, [n]))
    return out


def ler_arquivo(caminho: str, nomes, pedir=None) -> tuple[dict, dict]:
    """(cabeçalho, {campo: grade}) de um wrfout, baixando só o que é usado."""
    pedir = pedir or (lambda ini, tam: curl(caminho, (ini, tam)))
    cab_b = pedir(0, CABECALHO_B)
    try:
        cab = ler_cabecalho(cab_b)
    except CabecalhoCurto:
        cab = ler_cabecalho(pedir(0, 8 * CABECALHO_B))
    faltam = set(nomes) - set(cab["vars"])
    if faltam:
        raise ValueError(f"{caminho} sem {sorted(faltam)}")
    out = {}
    for ini, tam, quais in faixas(cab, nomes):
        pedaco = pedir(ini, tam)
        for n in quais:
            out[n] = campo(cab, n, pedaco, ini)
    return cab, out


# ---------------------------------------------------------------------------
# A rodada


def mais_proximo(centros, alvos):
    """Índice do centro mais próximo de cada alvo; −1 a mais de meia célula da borda (fora do domínio)."""
    import numpy as np

    k = np.abs(alvos[:, None] - centros[None, :]).argmin(axis=1)
    meia = np.abs(np.diff(centros)).max() / 2
    return np.where(np.abs(alvos - centros[k]) <= meia, k, -1)


def umidade(t_k, q, p_pa):
    """Umidade relativa (%) a 2 m, da razão de mistura e da pressão na superfície (Magnus, como nos outros)."""
    import numpy as np

    t = t_k - 273.15
    e = q * p_pa / (0.622 + q) / 100.0
    es = 6.1094 * np.exp(17.625 * t / (243.04 + t))
    return np.clip(100.0 * e / es, 0.0, 100.0)


def conferir(cab: dict, campos: dict, nome: str, t: datetime, dominio: str = DOMINIO) -> None:
    """Recusa um arquivo de outra rodada (não pode virar previsão desta), de outra grade ou incompleto."""
    import numpy as np

    inicio = cab["atributos"].get("SIMULATION_START_DATE", "").strip("\0 ")
    if inicio != f"{t:%Y-%m-%d_%H}:00:00" or cab["atributos"].get("GRID_ID") != int(dominio[1:]):
        raise ValueError(f"{nome}: é da rodada {inicio or '?'}, domínio {cab['atributos'].get('GRID_ID')}")
    if not all(np.isfinite(campos[n]).all() for n in CAMPOS) or not 200 < campos["T2"].mean() < 330:
        raise ValueError(f"{nome}: campos com valor impossível (arquivo incompleto?)")


def rodada(t: datetime, lats_q, lons_q, ler=ler_arquivo) -> tuple[dict, list[float]]:
    """({var: [passo][lat][lon]}, área [oeste, sul, leste, norte] dos centros do domínio).

    A grade publicada acompanha a do WRF (`previsao.RECORTES`): cada ponto recebe a célula mais
    próxima, que é a dele, sem interpolar nem corrigir. Se o laboratório mudar o domínio, continua
    valendo a mais próxima, e o que ficar fora sai sem dado. A grade é Mercator: linhas e colunas
    retas em lat e lon.
    """
    import numpy as np

    pasta = f"{PASTA}/{t:%Y%m%d%H}"
    li = lj = area = acum_ant = None
    nomes = ("t2m", "ur", "chuva", "u10", "v10")
    out = {v: np.full((len(PASSOS), len(lats_q), len(lons_q)), np.nan, np.float32) for v in nomes}
    for k, s in enumerate(PASSOS):
        nome = arquivo(t, s)
        cab, c = ler(f"{pasta}/{nome}", CAMPOS + (("XLAT", "XLONG") if li is None else ()))
        conferir(cab, c, nome, t)
        if li is None:
            la, lo = c["XLAT"], c["XLONG"]
            if np.abs(la - la[:, :1]).max() > 1e-3 or np.abs(lo - lo[:1]).max() > 1e-3:
                raise ValueError("a grade do WRF não é mais reta em lat e lon (mudou a projeção?)")
            li, lj = mais_proximo(la[:, 0].astype(float), lats_q), mais_proximo(lo[0].astype(float), lons_q)
            area = [round(float(x), 4) for x in (lo.min(), la.min(), lo.max(), la.max())]
            dentro = np.ix_(li >= 0, lj >= 0)
            origem = np.ix_(li[li >= 0], lj[lj >= 0])

        def por(var, grade):
            alvo = out[var][k]
            alvo[dentro] = grade[origem]

        por("t2m", c["T2"] - 273.15)
        por("ur", umidade(c["T2"], c["Q2"], c["PSFC"]))
        por("u10", c["U10"])
        por("v10", c["V10"])
        # Acumulada desde o início: a do intervalo é a diferença (o passo 0 não tem intervalo).
        acum = c["RAINC"] + c["RAINNC"] + c["RAINSH"]
        if acum_ant is not None:
            por("chuva", np.maximum(acum - acum_ant, 0.0))
        acum_ant = acum
    return out, area
