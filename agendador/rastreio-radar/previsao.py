"""
Previsão dos sistemas do radar sobre os polígonos: a rede recorrente do
pyForTraCC (GRU/LSTM, branch `forecast-rnn`) quando há modelo, a persistência
quando não há.

Só inferência: os pesos são treinados no Mac do usuário
(`~/AmaView-treino-radar/treino.py`) com as configurações deste rastreio, e
aqui só lidos. O pyForTraCC nunca treina nesta máquina: a classe carrega o
checkpoint e roda o modelo, sem chamar `train_model`.

Como no rastreio de nuvens (`pyfortracc_ir`, app/rnn.py, de onde esta lógica
veio): a rede lê a história de cada sistema na tabela de rastreamento e prevê,
para o próximo intervalo, as correções do vetor de persistência, da tendência
da área e da tendência da média; as tendências se apagam com o horizonte
(`DAMPING`). Cada passo acrescenta um ponto à história do sistema, que o passo
seguinte lê. O resultado é o deslocamento (graus) e a razão de área de cada
sistema a cada intervalo, aplicados ao contorno: o movimento é contínuo, sem
pixels inteiros.
"""
import numpy as np
import pandas as pd

COLUNAS = ['timestamp', 'threshold_level', 'uid', 'status', 'board', 'size',
           'mean', 'min', 'max', 'std', 'lifetime', 'u_', 'v_']


class PrevisaoRecorrente:

    def __init__(self, pesos, name_list):
        # torch só entra quando há modelo
        from pyfortracc.forecast import rnn_model as rnn
        self.rnn = rnn
        self.torch = rnn.torch
        self.name_list = name_list
        ckpt = self.torch.load(pesos, map_location='cpu', weights_only=True)
        self.modo = ckpt.get('mode')
        if self.modo not in rnn.MODELS:
            raise ValueError(f'{pesos} não é um modelo recorrente do pyForTraCC')
        # Confere limiares, operador e intervalo contra o name_list (ValueError se não casam)
        self.ckpt = rnn.load_checkpoint(self.torch, pesos, name_list, self.modo)
        arch = self.ckpt['arch']
        self.seq_len = int(arch['seq_len'])
        self.janela = int(self.ckpt['window'])
        self.aux = list(self.ckpt['aux'])
        self.modelo = rnn.build_model(rnn.MODELS[self.modo], len(self.ckpt['features']) + 1, arch)
        self.modelo.load_state_dict(self.ckpt['state_dict'])
        self.modelo.eval()
        self.y_std = np.asarray(self.ckpt['y_std'])
        self.sinal = rnn.operator_sign(name_list['operator'])
        self.max_log = np.log1p(rnn.MAX_RATE)
        self.dt = pd.to_timedelta(name_list['delta_time'], unit='m')

    def ler(self, arquivos):
        import pyarrow.parquet as pq

        partes = []
        for arq in arquivos:
            nomes = set(pq.read_schema(arq).names)
            partes.append(pd.read_parquet(arq, columns=[c for c in COLUNAS + ['iuid'] + self.aux if c in nomes]))
        df = pd.concat(partes, ignore_index=True)
        if 'iuid' in df.columns:
            df['uid'] = df['iuid'].where(df['iuid'].notna(), df['uid'])
        return df

    def quadros_necessarios(self):
        return self.seq_len + self.janela

    def prever(self, arquivos, passos):
        """
        {(threshold_level, uid): [(dx, dy, razão de área, variação da média), ...]}
        dos sistemas do último quadro de `arquivos` (tabelas em ordem) que têm
        vetor: uma tupla por intervalo, acumulada desde a origem (graus).
        """
        rnn, nl = self.rnn, self.name_list
        linhas = rnn.to_pixels(self.ler(arquivos[-self.quadros_necessarios():]), nl)
        linhas = linhas.dropna(subset=['uid']).drop_duplicates(['timestamp', 'threshold_level', 'uid'])
        origem = linhas['timestamp'].max()
        ultimo = linhas[(linhas['timestamp'] == origem) & linhas['u_'].notna() & linhas['v_'].notna()]
        chaves = list(zip(ultimo['threshold_level'].astype(int), ultimo['uid']))
        if not chaves:
            return {}
        acum = {k: [0.0, 0.0, 0.0, 0.0] for k in chaves}
        out = {k: [] for k in chaves}
        atual = ultimo
        for passo in range(passos):
            tab = rnn.step_table(linhas, nl, self.aux, self.janela)
            feats = rnn.normalized(tab, self.ckpt['features'], self.ckpt['x_mean'], self.ckpt['x_std'])
            agora = tab[tab['timestamp'] == atual['timestamp'].max()]
            agora = agora[agora['window_u_mean'].notna()]
            if agora.empty:
                break
            x = rnn.sequences(feats, tab['pos'].to_numpy(), agora.index.to_numpy(), self.seq_len)
            with self.torch.no_grad():
                pred = self.modelo(self.torch.as_tensor(x)).numpy() * self.y_std
            amort = rnn.DAMPING ** passo
            u = agora['window_u_mean'].to_numpy() + pred[:, 0]
            v = agora['window_v_mean'].to_numpy() + pred[:, 1]
            taxa = np.clip(amort * (agora['window_size_trend'].to_numpy() + pred[:, 2]), -self.max_log, self.max_log)
            media = amort * (agora['window_mean_trend'].to_numpy() + pred[:, 3])
            passo_df = pd.DataFrame({'threshold_level': agora['threshold_level'].to_numpy(),
                                     'uid': agora['uid'].to_numpy(), 'u': u, 'v': v,
                                     'rate': taxa, 'dmean': self.sinal * media})
            prox = atual.merge(passo_df, on=['threshold_level', 'uid'], how='inner')
            prox['timestamp'] = prox['timestamp'] + self.dt
            prox['u_'], prox['v_'] = prox['u'], prox['v']
            prox['size'] = (prox['size'].astype(float) * np.exp(prox['rate'])).clip(lower=1)
            for col in ('mean', 'min', 'max'):
                prox[col] = prox[col].astype(float) + prox['dmean']
            prox['status'] = 'CON'
            prox['board'] = False
            if 'lifetime' in prox.columns:
                prox['lifetime'] = prox['lifetime'].astype(float) + float(nl['delta_time'])
            for r in prox.itertuples(index=False):
                k = (int(r.threshold_level), r.uid)
                if k not in acum:
                    continue
                c = acum[k]
                c[0] += r.u * nl['x_res']
                c[1] += r.v * nl['y_res']
                c[2] += r.rate
                c[3] += r.dmean
                out[k].append((c[0], c[1], float(np.exp(c[2])), c[3]))
            atual = prox.drop(columns=['u', 'v', 'rate', 'dmean'])
            linhas = pd.concat([linhas, atual], ignore_index=True)
        return out


def redimensionado(geom, razao):
    """
    O polígono dilatado (razão > 1) ou erodido (< 1) por um buffer que dá
    cerca de `razao` vezes a área (A' = A + P d + π d²), ou None quando some.
    """
    if geom is None or geom.is_empty or abs(razao - 1) < 1e-3:
        return geom
    area, perim = geom.area, geom.length
    if area <= 0 or perim <= 0:
        return geom
    mudanca = (razao - 1) * area
    if mudanca > 0:
        dist = (-perim + np.sqrt(perim ** 2 + 4 * np.pi * mudanca)) / (2 * np.pi)
    else:
        dist = mudanca / perim
    alvo = area * razao
    melhor, melhor_err = None, np.inf
    lo, f_lo = 0.0, -mudanca
    for _ in range(5):
        out = geom.buffer(dist, join_style='mitre', mitre_limit=2)
        f = out.area - alvo
        if not out.is_empty and abs(f) < melhor_err:
            melhor, melhor_err = out, abs(f)
        if abs(f) < 0.02 * alvo or f == f_lo:
            break
        lo, dist, f_lo = dist, dist - f * (dist - lo) / (f - f_lo), f
    return melhor
