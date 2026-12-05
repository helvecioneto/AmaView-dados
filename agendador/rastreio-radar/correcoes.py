"""
Correção, só neste processo, de um defeito do pyForTraCC (commit fe45c56,
branch forecast-rnn, com pandas 3): `spatial_operations/validation.py`, linha
39, falha com "shape mismatch" quando UM só sistema do quadro tem antecessor:

    cur_prv_frame.loc[cur_prv_frame.index, 'prev_y'] = prv_y.values

`prv_y` traz um array de pontos por sistema; com uma linha só, o pandas tenta
espalhar o array de pontos pela linha. No rastreio de nuvens nunca acontece
(há sempre dezenas de sistemas); no radar, com poucas células, acontece.

A biblioteca não é alterada (o pyForTraCC é de outra frente): na importação
deste módulo, a função `validation` usada por `spatial_operations` passa a ser
uma cópia dela com essas duas atribuições feitas por uma Series de objetos.
Todo o resto é a função original, linha por linha. Importado pela rotina e
pelos scripts de treino; também nos processos filhos (é importado no topo).
"""
import numpy as np  # noqa: F401  (a função original usa np pelo módulo dela)
import importlib

import pandas as pd

# Pelo nome completo: o pacote exporta uma FUNÇÃO spatial_operations que esconde o módulo.
_so = importlib.import_module('pyfortracc.spatial_operations.spatial_operations')
_val = importlib.import_module('pyfortracc.spatial_operations.validation')


def validation(cur_frame, prv_frame, name_list):
    u_cols = cur_frame.columns[cur_frame.columns.str.contains('u_') &
                               ~cur_frame.columns.str.contains('noc')]
    v_cols = cur_frame.columns[cur_frame.columns.str.contains('v_') &
                               ~cur_frame.columns.str.contains('noc')]
    cur_frame[u_cols] = cur_frame[u_cols] / name_list['x_res']
    cur_frame[v_cols] = cur_frame[v_cols] / name_list['y_res']
    cur_prv_frame = cur_frame[~cur_frame['past_idx'].isna()]
    prv_y = prv_frame.loc[cur_prv_frame['past_idx']]['array_y']
    prv_x = prv_frame.loc[cur_prv_frame['past_idx']]['array_x']
    # A correção: um objeto (array de pontos) por linha, com qualquer número de linhas.
    cur_prv_frame.loc[cur_prv_frame.index, 'prev_y'] = pd.Series(list(prv_y.values), index=cur_prv_frame.index, dtype=object)
    cur_prv_frame.loc[cur_prv_frame.index, 'prev_x'] = pd.Series(list(prv_x.values), index=cur_prv_frame.index, dtype=object)
    methods = cur_prv_frame.apply(lambda row: _val.extrapolate(row, u_cols, v_cols), axis=1)
    if methods.empty:
        cur_frame[u_cols] = cur_frame[u_cols] * name_list['x_res']
        cur_frame[v_cols] = cur_frame[v_cols] * name_list['y_res']
        return cur_frame
    cur_frame.loc[methods.index, 'u_'] = methods['u_']
    cur_frame.loc[methods.index, 'v_'] = methods['v_']
    cur_frame.loc[methods.index, 'far'] = methods['far']
    cur_frame.loc[methods.index, 'method'] = methods['method']
    methods = methods.drop(columns=['u_', 'v_', 'far', 'method'])
    if name_list['validation_scores']:
        cur_frame = cur_frame.drop(columns=methods.columns)
        cur_frame = cur_frame.join(methods)
    cur_frame[u_cols] = cur_frame[u_cols] * name_list['x_res']
    cur_frame[v_cols] = cur_frame[v_cols] * name_list['y_res']
    return cur_frame


_so.validation = validation
