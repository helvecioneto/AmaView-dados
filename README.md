# AmaView · Dados

Cache dos dados públicos que o navegador não consegue ler direto da fonte
(CEMADEN, radiossondas, rios, radares, embarcações e as camadas do
[`agendador/`](agendador/)), republicados em formato pronto para animação no tempo.

Consumido por [AmaView](https://amaview.com.br/).

**Publicado em:** <https://dados.amaview.com.br/dados/> (camadas do
`scripts/`) e nos caminhos de cada serviço do `agendador/`, todos servidos
pela máquina da Oracle. O GitHub Actions e o Pages saíram em 08/11/2026; o
repositório é privado desde 29/11/2026.

---

## Fonte e atribuição

> **Chuva:** Dados da Rede Observacional do CEMADEN/MCTI — Centro Nacional de
> Monitoramento e Alertas de Desastres Naturais,
> <https://www.gov.br/cemaden/pt-br>
>
> **Sondagens:** University of Wyoming, Department of Atmospheric Science,
> <https://weather.uwyo.edu/upperair/>
>
> **Nível dos rios:** Agência Nacional de Águas e Saneamento Básico (ANA) —
> rede telemétrica do SNIRH, <https://www.snirh.gov.br/hidroweb/>
>
> **Radar meteorológico:** SIPAM — Sistema de Proteção da Amazônia (Censipam),
> <https://siger.sipam.gov.br/radar/>; e REDEMET — Rede de Meteorologia do
> Comando da Aeronáutica (DECEA), <https://redemet.decea.mil.br/>
>
> **Embarcações (AIS):** Open Waters AIS (<https://openwaters.io/ais/>),
> agregando AISHub (<https://www.aishub.net>) e aisstream.io.
> O crédito é **por fonte** e nunca concatenado — ver
> [`docs/privacidade-embarcacoes.md`](docs/privacidade-embarcacoes.md).

Os Termos de Uso da [Plataforma de Entrega de Dados](https://ped.cemaden.gov.br/suporte/termouso)
declaram o acesso como serviço público gratuito e pedem, em nome da Lei de
Acesso à Informação (Lei 12.527/2011), que a fonte seja citada. Este
repositório **apenas recacheia e reformata**: os dados continuam sendo do
CEMADEN, e quem consumir daqui deve citar o CEMADEN, não o AmaView.

O código deste repositório é MIT. Os **dados** não são cobertos por essa
licença — seguem os termos do CEMADEN.

---

## Por que este repositório existe

Três problemas, resolvidos de uma vez:

1. **CORS.** Nenhuma das fontes do CEMADEN pode ser lida direto do navegador:
   `resources.cemaden.gov.br` não manda cabeçalho de CORS e
   `sws.cemaden.gov.br` só libera o próprio portal. O SIPAM também não manda:
   o navegador não lê a listagem dos radares, e um PNG carregado sem CORS
   "suja" o canvas do mapa e quebra a exportação de vídeo. O nginx da Oracle
   serve com `Access-Control-Allow-Origin: *`.
2. **Segredo.** O token da API não pode viver num front estático — ficaria
   legível no bundle. Aqui a conta fica em `/etc/amaview/dados.env`, na Oracle,
   e nunca sai de lá.
3. **Limite de uso.** A PED permite 12 requisições/minuto por usuário. Como
   quem fala com o CEMADEN é o ciclo da Oracle, e não os visitantes, o consumo
   é **fixo em 9 requisições por ciclo** — não importa se o AmaView tem um
   usuário ou cem mil.

---

## Formato

### `cemaden/serie.json`

Grade **densa**: uma linha por estação, 144 colunas de 10 minutos cobrindo 24 h.

```jsonc
{
  "fonte": "Dados da Rede Observacional do CEMADEN/MCTI — …",
  "gerado": "2026-09-20T16:20:54.982Z",
  "modo": "aberto",          // "ped" (com token) | "aberto" (sem token)
  "grandeza": "acum24h",     // "chuva10min" | "acum24h"  ← veja abaixo
  "t0": 1789835400000,       // epoch ms UTC da 1ª coluna
  "passoMin": 10,
  "slots": 144,
  "semDado": -1,
  "estacoes": ["130190203A", …],   // mesma ordem de `v`
  "v": [[-1, 0, 0, 2.4, …], …]     // mm
}
```

`-1` é **ausência de medição**, e é diferente de `0`, que é chuva medida igual
a zero. Confundir os dois transforma silêncio de sensor em "não choveu".

Denso, e não esparso, de propósito: a chuva é rara no tempo, quase toda célula
é `0`, e zeros repetidos desaparecem no gzip. Medido em dados reais: **3 KB**
comprimido logo após o primeiro ciclo e **35 KB** com a grade de 24 h cheia,
contra ~33 KB do formato esparso já no caso médio — com a vantagem de o
navegador indexar por posição, sem busca.

### `grandeza` — a diferença que importa

| Valor | Significado | De onde vem |
|---|---|---|
| `chuva10min` | milímetros caídos **naquela fatia de 10 min** | API PED, com token |
| `acum24h` | milímetros acumulados nas **24 h que terminam** naquela fatia | instantâneo aberto, sem token |

São grandezas distintas e não devem ser somadas entre si. O AmaView lê este
campo e muda a leitura da camada conforme o caso — com `chuva10min` ele pode
somar qualquer janela (10 min, 1 h, 3 h, 24 h); com `acum24h` só exibe o valor
como está.

### `cemaden/estacoes.json`

Cadastro, na mesma ordem de `serie.json`. Campos curtos porque o arquivo é
baixado por todo visitante: `c` código, `i` id interno, `n` nome, `u` UF,
`m` município, `b` código IBGE, `y` latitude, `x` longitude, `t` tipo.

### `sondagem/perfis.json`

Perfis verticais de radiossonda das 14 estações da Amazônia Legal, da
Universidade de Wyoming. **Até três sondagens por estação** dentro das últimas
48 h, da mais recente para a mais antiga.

Três, e não uma: a rede lança 2× por dia e o loop do AmaView cobre até 24 h.
Com só a mais recente, metade da animação ficava sem nenhuma sondagem no mapa
— inclusive lançamentos que estavam dentro da janela exibida.

```jsonc
{
  "perfis": [{
    "wmo": 82193,
    "ms": 1789905600000,        // instante do lançamento (null = sem sondagem)
    "niveis": [{ "p": 1012.8, "z": 14, "t": 28, "d": 23.5, "w": 90, "s": 7.8 }, …],
    "indices": { "PWAT": 42, "MUCAPE": 594.2, "LCLP": 948, … },
    "erro": null                // texto quando a busca falhou
  }]
}
```

`p` hPa, `z` metros, `t` temperatura °C, `d` ponto de orvalho °C, `w` direção
do vento (graus, **de onde** ele vem) e `s` velocidade do vento em **nós**.
Campo não medido é `null` — vento `null` não é calmaria.

O Wyoming publica a velocidade em m/s (coluna `SPED`; a linha das unidades da
tabela diz `m/s`) e o pipeline converte para nós, que é a unidade das barbelas
do Skew-T. A tabela é lida pelo **nome** das colunas e pela posição no texto
(largura fixa): um campo em branco não desloca os vizinhos.

**Afinamento** (`reduzirNiveis`). O perfil bruto tem centenas de níveis (Manaus
veio com 404, 270 deles até 100 hPa; Belém já veio com 4.033). Publicamos **até
80 por perfil, da superfície a 100 hPa**, o bastante para um Skew-T Log-P com
as áreas de CAPE e CIN — com os 13 a 24 da primeira versão a parcela cruzava o
ambiente entre dois níveis distantes, e a área desenhada era outra. Entram:

- sempre: a superfície, os níveis padrão que existem (1000, 925, 850, 700, 600,
  500, 400, 300, 250, 200, 150, 100) e o último nível até 100 hPa;
- um nível que se afastou do último mantido por 10 hPa (abaixo de 700 hPa),
  15 hPa (de 700 a 300) ou 10 hPa (acima);
- a base e o topo de inversão: onde a temperatura vira (e já mudou 0,5 °C) ou
  o orvalho vira (2 °C);
- quebras de umidade: a depressão do orvalho salta mais de 8 °C entre vizinhos.

Passando de 80, o passo e os limiares das viradas crescem juntos até caber.
Nada é interpolado: todo nível publicado foi medido. Acima de 100 hPa nada é
publicado.

`ms: null` com `erro: null` é estação calada, não falha nossa: acontece de
verdade e com frequência. Manaus passou 55 h sem reportar durante o
levantamento.

O `t` de cada ponto da trilha é **relativo a `ms`, e negativo no começo**: o
balão sobe uns 45 min antes da hora cheia para que a amostra da troposfera
média caia nela. Quem consumir precisa tratar o lançamento — e não `ms` — como
o instante em que a sondagem passa a existir.

### `navios/atual.json`

Posições do ciclo e a trilha de 24 h de cada embarcação. A trilha usa
**instante absoluto**, não índice de grade: a janela desliza a cada ciclo, e
uma trilha indexada por posição andaria para trás sozinha a cada publicação.

```jsonc
{
  "gerado": "2026-09-21T02:15:00Z",
  // Um crédito POR FONTE. Licenças não se fundem — nunca concatenar.
  "attribution": { "aishub": "Open Waters AIS (…). AISHub (…)", "aisstream": "…" },
  "trilhaHoras": 24,
  "navios": [
    {
      "m": 710000596,          // MMSI
      "y": -3.1478, "x": -59.9284,
      "s": 9.4,                // velocidade sobre o fundo, nós
      "c": 87.3,               // rumo sobre o fundo, graus
      "h": 85,                 // proa, graus (costuma faltar)
      "n": 0,                  // situação de navegação do AIS
      "v": 1758420000000,      // quando foi ouvida
      "f": "aishub",           // fonte — decide o crédito desta embarcação
      "t": [[1758410000000, -3.14, -59.92, 9.2]],  // [instante, lat, lon, nós]
      "sumiu": false           // true = sem posição nova, fora de alcance
    }
  ],
  // Frota pequena de transponder voluntário: ponto e mais nada.
  "anonimos": [{ "y": -1.45, "x": -48.5, "c": 210, "s": 3.1, "t": 0 }]
}
```

### `navios/cadastro.json`

O estático acumulado, por MMSI: nome, IMO, indicativo, tipo, dimensões, calado,
destino e ETA. Cresce a cada ciclo — cada embarcação retransmite esses campos a
cada ~6 min, e o ciclo colhe o que passar pela janela. `d` é quando o bloco foi
declarado (a interface mostra "declarado há 3 dias" quando o dado envelhece) e
`v` quando a embarcação foi ouvida pela última vez. MMSI sem ser ouvido há 30
dias sai do cadastro.

### `navios/escuta.json`

Células de 0,25° onde houve recepção nos últimos 7 dias, com o instante da
última. É o que permite ao mapa distinguir **"rio vazio"** de **"sem
recepção"** — a leitura errada mais provável desta camada. O AIS terrestre só
alcança perto do receptor, e na Amazônia há receptor em Belém, Manaus e no
Tapajós; entre eles, o rio é cego.

### `rios/atual.json`

Cota de 290 estações telemétricas da ANA na Amazônia Legal (SGB-CPRM,
secretarias estaduais, DNIT e Água e Solo; **sem** as de usinas
hidrelétricas), com série horária de 48 h. A cota vai em **centímetros** (como a ANA publica); a conversão para
metros é da interface.

```jsonc
{
  "gerado": "2026-09-21T08:22:32Z",
  "t0": 1758…, "passoMin": 60, "slots": 48,
  "rios": [
    {
      "c": "14990000",       // código da estação
      "cm": 2063,            // cota da última leitura
      "ms": 1758…,
      "q": null,             // vazão, m³/s
      "d24": -19, "d48": -41,
      "t": "descendo",
      "a": "normal",         // classe da escala divergente
      "p": 29,               // POSIÇÃO PERCENTÍLICA entre os anos medidos
      "an": -192,            // diferença para a mediana desta época, cm
      "ref": { "p50": 2255, "p25": 2010, "p75": 2480, "anos": 13 },
      "ext": { "mn": 1213, "mnd": "2024-11-02", "mx": 3002, "mxd": "2021-06-17", "desde": 2014 }
    }
  ],
  // Uma linha por estação, SEMPRE com `slots` valores; null onde não houve medição.
  "serie": { "14990000": [2082, 2081, null, 2079] }
}
```

`p` é o que a interface usa para colorir, e não `cm`: cada régua tem o seu
próprio zero, então cota de estações diferentes não se compara. `a` e `p` são
`null` nas 49 estações com menos de 8 anos medidos — ausência de referência não
é normalidade.

`ext` são os extremos **desta estação no período medido**, e não o recorde
histórico da régua: a de Manaus tem série desde 1902.

`h: true` marca uma estação que não respondeu nesta rodada e **herdou** a
publicação anterior, com a série deslocada para a grade nova. A coleta tem
prazo global de 5 min (uma ANA lenta chegou a projetar duas horas por
rodada), e a fila é ordenada pela idade da leitura anterior — quem ficou de
fora vai para a frente na rodada seguinte.

### `radar/manifest.json` e os PNG

Espelho das últimas 48 h dos 11 radares meteorológicos do SIPAM, em dois
produtos: refletividade (`dbz`) e taxa de chuva (`rate`, mm/h). O `vil` fica de
fora. Os PNG são **os mesmos bytes** do SIPAM, com o mesmo nome, sem conversão:

```
radar/{id}/{produto}/AAAA_MM_DD_HH_MM_SS.png      # UTC, ex.: radar/sbmn/dbz/2026_09_21_12_12_00.png
```

```jsonc
{
  "gerado": "2026-09-21T12:30:00.000Z",
  "fonte": "SIPAM — Sistema de Proteção da Amazônia (Censipam)",
  "fonteUrl": "https://siger.sipam.gov.br/radar/",
  "janelaHoras": 48,
  "produtos": ["dbz", "rate"],
  "radares": [
    {
      "id": "sbmn",
      "nome": "Manaus",
      "extent": [-62.1674, -5.32489, -57.8154, -0.97289],  // bordas EXTERNAS do PNG, EPSG:4326
      "extentFonte": "wfs",      // "wfs" (lida neste ciclo) | "tabela" (reserva)
      "px": [954, 954],          // PNG mais recente; null se não há arquivo
      "produtos": {
        "dbz":  { "t": [1789991280, 1789992720], "herdado": false, "erro": null },
        "rate": { "t": [1789991280, 1789992720], "herdado": false, "erro": null }
      }
    }
  ]
}
```

`t` é o instante de cada varredura em **segundos** epoch UTC, tirado do nome
do arquivo — com os segundos: Belém grava `2026_09_21_12_10_06.png`. O nome se
reconstrói de `t`, e **tudo o que está em `t` existe** nesta publicação. Em
ordem crescente, sem repetição; radares em ordem alfabética de id.

`herdado: true` quer dizer que a listagem daquele radar e produto falhou neste
ciclo e a lista veio do ciclo anterior, filtrada pela janela; `erro` diz por
quê. `extent` vem da WFS de cobertura do SIPAM a cada ciclo, com uma tabela de
reserva no código para quando ela não responder.

#### `radar/manifest-v2.json`: SIPAM e REDEMET (desde 18/11/2026)

O mesmo formato, com mais 14 radares da **REDEMET** (DECEA), só refletividade
(`maxcappi`, a refletividade máxima na coluna — o mesmo produto do `dbz` do
SIPAM): a reserva de cada radar do SIPAM (em 18/11/2026 os 11 do SIPAM
pararam às 14:10 UTC e a REDEMET seguiu normal) e Rio Branco, Vilhena e
Chapada dos Guimarães, que só a REDEMET publica. O `manifest.json` continua
só com o SIPAM, no formato de antes: o AmaView antigo, em cache no navegador
de alguém, não saberia georreferenciar a REDEMET.

```jsonc
{
  // … os campos do v1, mais:
  "fontes": [{ "id": "sipam", … }, { "id": "redemet", "nome": "REDEMET — …", "url": "https://redemet.decea.mil.br/" }],
  "radares": [
    { "id": "sbmn", "fonte": "sipam", … },
    {
      "id": "rdmn",                       // "rd" + a localidade da API da REDEMET
      "nome": "Manaus",
      "fonte": "redemet",
      "reservaDe": "sbmn",                // ausente nos que só a REDEMET publica
      "centro": [-59.991881, -3.149216],  // [lon, lat] da API
      "meiaLarguraM": 400000,             // AEQD, esfera de 6371 km: o PNG cobre ±400 km
      "extent": [-63.61, -6.75, -56.37, 0.45],  // bbox lon/lat desse quadrado (extentFonte "aeqd-api")
      "px": [400, 400],
      "produtos": {
        "dbz":  { "t": [1795010269, …], "herdado": false, "erro": null },
        "rate": { "t": [], "herdado": false, "erro": "a REDEMET não publica taxa de chuva" }
      }
    }
  ]
}
```

Os PNG da REDEMET também são **os mesmos bytes**, mas o nome no espelho sai de
`t` como os do SIPAM (`radar/rdmn/dbz/AAAA_MM_DD_HH_MM_SS.png`): lá o nome é
`AAAA-MM-DD--HH:MM:SS.png`, com os segundos da varredura, que só a API dá.

**A API.** `produtos/radar/maxcappi?api_key=…&data=AAAAMMDDHH&anima=15`
devolve, para todos os radares, até 15 quadros de 20 em 20 min terminando na
hora pedida. Cada ciclo pede a hora corrente (a varredura mais nova de cada
radar: com o ciclo de 5 min, a cadência real de ~10 min) e, para trás, só o
bloco de 4 h com menos de 80% dos intervalos de 20 min cobertos (estreia,
buraco) — normalmente um pedido por ciclo, ~290 por dia; os limites da
chave são 100 mil/dia. Sem a chave (`/etc/amaview/redemet-key`, gravada com
`sudo amaview chave redemet`), o ciclo segue só com o SIPAM. A georreferência
e a escala de cores da REDEMET (150 cores, uma a cada 0,5 dBZ) foram medidas
em 18/11/2026 — ver `scripts/redemet.mjs` e `docs/radar.md` no AmaView.

A janela é de 48 h **mais 30 min**: o loop do AmaView termina na última imagem
do satélite e casa cada quadro com a varredura mais próxima, até 12 min de
distância. Sem a folga, o começo de um loop de 48 h procuraria uma varredura
que acabou de sair.

Medido em 21/09/2026: **4.714 PNG e 84 MB** nas 48 h (de 4 a 107 KB cada,
média de 18 KB); manifesto de 53 KB, **5 KB com gzip**. Cadência de 10 min em
Belém, São Luís, Santarém e Tabatinga; 12 min em Cruzeiro do Sul e Manaus
(que pula o `:00` de cada hora); ~10–11 min com deriva em Boa Vista, Porto
Velho e São Gabriel. A varredura aparece de 10 a 21 min depois. Macapá
(`sbmq`) e Tefé (`sbtf`) estavam sem nenhum arquivo: aparecem no manifesto com
as listas vazias.

### `cemaden/manifest.json`

Resumo do ciclo (instante, grandeza, cobertura, contagens). Pequeno — serve
para sondar se vale a pena rebaixar a série.

---

## Como funciona

Tudo roda na máquina da Oracle, pelo [`agendador/dados/ciclo.sh`](agendador/dados/ciclo.sh),
com três timers do systemd e cadências diferentes porque as fontes são diferentes:

| Timer | Cadência | O que faz | Por quê |
|---|---|---|---|
| `amaview-dados-radar` | a cada 5 min | radares do SIPAM e da REDEMET | o SIPAM publica cada varredura (de 10 em 10 min) com 10–21 min de atraso, sem horário fixo |
| `amaview-dados-chuva` | a cada 15 min | CEMADEN, embarcações (AIS) e rios (ANA, 1×/h) | o CEMADEN publica de 10 em 10 min |
| `amaview-dados-sondagem` | 4×/dia | radiossonda | o balão sobe 2×/dia e o dado aparece ~7 h depois |

Até 08/11/2026 isso rodava no GitHub Actions e saía pelo Pages; em três dias o
GitHub parou o dado duas vezes sem erro nenhum (o motivo está no topo do
`ciclo.sh`), e os workflows saíram de vez em 29/11/2026.

Cada camada é uma pasta em `/var/cache/amaview-dados/dados/<camada>`, servida
pelo nginx em `/dados/`. O script de cada camada escreve numa pasta de
trabalho nova; ela só vai ao ar se o script terminou bem e o resultado passou
na conferência (arquivos obrigatórios, JSON legível, a regra da camada). Ir ao
ar é trocar um link simbólico — quem está baixando nunca vê uma pasta pela
metade —, e um ciclo que falha deixa no ar o anterior. As camadas de um grupo
são independentes: a chuva não cai porque o AIS caiu.

O passo dos **rios** roda só de hora em hora, e não a cada ciclo: o nível de um
rio amazônico muda de 5 a 30 cm por DIA, e 154 estações a cada 15 min seriam
~15 mil requisições diárias a um serviço público para um dado que não mudou. O
próprio script confere o carimbo da publicação anterior e sai em silêncio
quando ainda não venceu.

Os **radares** guardam o depósito dos PNG (~4.700 arquivos, ~85 MB para 48 h)
ao lado da saída, em `/var/cache/amaview-dados/radar-deposito`, e publicam por
hard link, sem copiar tudo a cada 5 min:

- cada ciclo lista os diretórios do SIPAM (~12 KB cada com gzip), baixa só o
  que chegou, poda o que saiu da janela e liga o resto na pasta nova;
- depósito perdido não é erro: o que está no manifesto no ar vem do próprio
  `/dados/`, e o resto do SIPAM;
- os downloads vão do **mais novo para o mais antigo**, no máximo 4 por vez,
  com prazo: o que não couber fica para o ciclo seguinte, e na estreia a janela
  se preenche para trás em poucos ciclos;
- listagem que falha mantém o que já havia no depósito para aquele radar
  (`herdado`).

Buscar as sondagens a cada 15 min eram **~8.000 requisições diárias** a um
servidor acadêmico sem SLA para um dado que muda duas vezes. Agora são ~340.

```
timer (systemd)
   └─ agendador/dados/ciclo.sh chuva
        └─ node scripts/build.mjs
             ├─ lê a publicação ANTERIOR pelo nginx local (é o estado entre ciclos)
             ├─ com a conta → PED /pcds-cadastro + /pcds/dados_rede, 1 par por UF
             │                (9 UFs, espaçadas 6 s → dentro das 12 req/min)
             ├─ sem a conta → resources.cemaden.gov.br/dados/311_24.json (JSONP)
             │                e empilha o instantâneo na última coluna
             └─ escreve a pasta de trabalho → conferência → link no ar
```

Nada disso faz commit: o histórico do git não cresce com os ciclos.

### Sem token o produto já funciona

Sem credencial nenhuma, cada ciclo acrescenta uma coluna real ao final da
grade e descarta a mais antiga. Depois de algumas horas no ar existe uma série
temporal legítima — nenhuma coluna é inventada, cada uma é uma medição
publicada pelo CEMADEN com o instante em que foi publicada. A limitação é a
grandeza: é o acumulado de 24 h, não a chuva de cada 10 minutos.

Com o token, a grade passa a ser remontada inteira a cada ciclo, com o dado
bruto e a granularidade real — inclusive as 24 h anteriores à primeira
execução.

---

## Configuração

A instalação, as chaves e a atualização da máquina estão em
[`agendador/README.md`](agendador/README.md). O repositório é privado: a
Oracle baixa o código por SSH com uma chave só de leitura (`amaview chave github`).

### Credenciais da PED (opcional, mas recomendado)

O JWT da PED é de vida curta e o claim `exp` **não é confiável**: medido em
produção, um token recém-emitido anunciou `exp` no passado e mesmo assim foi
aceito, devolvendo as ~19 mil leituras do ciclo. O que fica guardado são as
**credenciais**, e cada ciclo pede um token novo, que existe só na memória do
processo.

Por isso o `exp` nunca decide se a chamada será feita — quem dá a palavra final
é a própria API, e uma recusa dela cai na fonte aberta sem derrubar a camada.

1. Cadastre-se em <https://ped.cemaden.gov.br/> → *Cadastrar Usuário*.
2. Na Oracle: `sudo amaview chave cemaden` (e-mail e senha, sem eco; testa
   antes de gravar em `/etc/amaview/dados.env`).

Sem a conta o ciclo roda no modo aberto, sem falhar.

`CEMADEN_TOKEN` ainda é aceito para execução manual e depuração, mas o script
avisa quando ele está perto de expirar e cai na fonte aberta depois disso.

O AmaView avisa sozinho quando o dado envelhece (faixa no painel e ponto
amarelo no trilho, acima de 45 min), então uma falha do ciclo aparece em vez de
passar batida.

### Variável opcional

`BASE_URL` sobrescreve a URL de onde a publicação anterior é relida. O
`ciclo.sh` sempre passa o nginx local; o padrão dos scripts
(`https://dados.amaview.com.br/dados`) só vale para quem roda um script à mão.

---

## Desenvolvimento

```sh
node --test scripts/*.test.mjs       # todos os testes
node scripts/build.mjs               # um ciclo, escreve em site/
```

`scripts/serie.mjs` é puro e testado; `scripts/cemaden.mjs` isola a rede.

Radares, com janela curta para não baixar 85 MB (o depósito fica em
`radar-cache/`, que está no `.gitignore`):

```sh
RADAR_JANELA_H=6 node scripts/radar.mjs    # ~620 PNG, ~10 MB, ~20 s na primeira vez
RADAR_JANELA_H=6 node scripts/radar.mjs    # de novo: reaproveita tudo, baixa só o que chegou
node scripts/radar.mjs --preservar         # garante site/radar/ sem falar com o SIPAM
```

`RADAR_DEPOSITO`, `RADAR_MARGEM_MIN`, `RADAR_PRAZO_MIN`, `SIPAM_URL` e
`SIPAM_WFS` estão descritas no topo de `scripts/radar.mjs`;
`scripts/radares.mjs` é o módulo puro, testado em `radar.test.mjs`.

---

## Limites de uso respeitados

- **12 req/min** (usuário externo da PED): as chamadas são espaçadas 6 s em
  `cemaden.mjs`, o que mantém o pico dentro do limite, e não só a média.
- **Scroll de 30 s** da paginação: os endpoints paginados não são usados hoje;
  se passarem a ser, paginar sem pausas longas dentro de um mesmo scroll.
- **Conta inativa por 1 ano é removida:** o cron mantém a conta ativa sozinho.

Se o AmaView crescer, vale pedir ao CEMADEN o status de *parceiro*
(180 req/min) — `contato@cemaden.gov.br` ou `semipluv@cemaden.gov.br`.
