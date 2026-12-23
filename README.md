# Orus — pipeline de dados de mercado do Mercado Livre

Coleta diária dos mais vendidos de ~200 categorias do Mercado Livre e de todas as
ofertas concorrentes de cada produto, com reputação de vendedor. O dado bruto fica
em Parquet no Cloudflare R2. A camada modelada, num esquema estrela, fica no
Cloudflare D1. Tudo é agendado no GitHub Actions e cabe no plano gratuito das duas
plataformas.

O destino desse dado é um workflow de agentes de IA, que consulta o D1. Por isso o
foco do repositório é a engenharia do pipeline: um contrato de dados estável,
idempotência, linhagem e qualidade medida.

O projeto começou como um produto de precificação para vendedores (monitor de buy
box e um repricer com modelo de preço próprio). Esse produto foi desligado em
02/11/2026 e está arquivado em [`legado/`](legado/), com a tag
`produto-repricer-v1` apontando para o último estado em que ele rodava inteiro.

**O repositório é público.** Credencial, dado de cliente e pesquisa comercial não
entram aqui. Ver `.gitignore`.

## Uso da API do Mercado Livre

O app só lê. Toda chamada de dado é `GET`, e o único `POST` é a renovação do token
em `/oauth/token`. A coleta roda uma vez por dia, com as chamadas em sequência e
uma pausa entre elas (0,15 s nas ofertas, 0,05 s no resto). A última coleta
completa, em 02/11/2026, fez 16.727 chamadas. Sem `/visits` e `/reviews`, que
saíram depois, ficam cerca de 13 mil por dia.

| endpoint | o que traz | para quê |
|---|---|---|
| `/highlights/MLB/category/{id}` | os mais vendidos da categoria | define quais produtos acompanhar |
| `/products/{id}` | nome, marca, modelo, domínio | descreve o produto |
| `/products/{id}/items` | as ofertas do produto: preço, frete, vendedor, tipo de anúncio, posição | série de preço e de concorrência |
| `/users/{id}` | apelido e reputação pública do vendedor | diferencia os vendedores de um mesmo produto |
| `/questions/search` | só o total de perguntas (`limit=1`) | interesse no produto |
| `/categories/{id}` | árvore de categorias | atualizada uma vez por semana |
| `/trends/MLB` | buscas em alta | uma vez por dia |

Fica de fora, de propósito:

- Dado de comprador, pedido ou mensagem. O app não lê nada disso e não assina
  tópico de notificação.
- Endpoint restringido pelo Mercado Livre. `/sites/MLB/search` nunca entrou, e
  `/visits` e `/reviews` saíram da coleta quando passaram a responder 403.
- Proxy ou troca de IP para fugir de bloqueio.
- Paralelismo. As chamadas são sequenciais e só roda uma coleta de mercado por vez.

## Estado em 23/12/2026

- **Ranking e ficha de produto**: o `collect-ranking` grava por dia ~3.400 posições
  de 175 categorias e a ficha de ~1.950 produtos. Ele substitui a coleta de ofertas
  enquanto ela estiver bloqueada. Esses dois datasets ainda não vão para o D1.
- **Ofertas em standby**: `/products/{id}/items` responde
  `403 PA_UNAUTHORIZED_RESULT_FROM_POLICIES` em toda chamada. Outros
  desenvolvedores relatam o mesmo desde 23/11/2026; aqui apareceu em 06/12, na
  primeira coleta depois da pausa. App novo, token novo e outro tipo de token não
  mudaram nada. O `collect-market` está desligado, e o último dia com ofertas no R2
  é 02/11/2026.
- A hipótese é que o endpoint passou a exigir app certificado. O app foi enviado
  para validação no DevCenter, e o pipeline não tenta contornar o bloqueio. O
  `collect-ranking` faz uma única chamada por dia ao endpoint para saber quando ele
  voltar (`ofertas_http_status` no status do job).
- O D1 tem carregado o histórico de 22/08 a 31/10/2026. 01/11 e 02/11 entram na
  próxima carga e fecham os 57 dias coletados (~930 mil ofertas). O backfill anda
  uns 4 dias por execução para respeitar a cota gratuita.

## Arquitetura

![Arquitetura do Orus na Cloudflare](arquitetura/orus-cloudflare.drawio.svg)

O diagrama editável está em [`arquitetura/orus-cloudflare.drawio`](arquitetura/orus-cloudflare.drawio) (draw.io / diagrams.net). O fluxograma abaixo é o do pipeline de dados.

```mermaid
flowchart LR
    subgraph ML["API do Mercado Livre"]
        H["/highlights/MLB/category/{id}"]
        P["/products/{id}"]
        I["/products/{id}/items"]
        U["/users/{id}"]
        Q["/questions/search"]
        C["/categories/{id}"]
        T["/trends/MLB"]
    end

    subgraph GA["GitHub Actions (cron)"]
        DC["discover-categories<br/>seg 03:30"]
        CR["collect-ranking<br/>03:00"]
        CM["collect-market<br/>standby"]
        CT["collect-trends<br/>03:15"]
        LD["load-d1<br/>05:30"]
    end

    subgraph R2["Cloudflare R2: bruto"]
        RK[("ranking/ · products/<br/>Parquet por dia")]
        MO[("market_offers/<br/>até 02/11/2026")]
        TR[("trends/")]
        ST[("state/<br/>tokens, folhas, job_status")]
    end

    subgraph D1["Cloudflare D1: modelado"]
        F[("offer_daily · product_daily<br/>dimensões · SCD2")]
    end

    AG["workflow de agentes de IA"]
    AD["admin (Streamlit)"]

    H & P --> CR --> RK
    H & P & I & U & Q -.-> CM -.-> MO
    C --> DC --> ST
    T --> CT --> TR
    MO --> LD --> F --> AG
    ST --> AD
```

O R2 guarda o snapshot como veio, com todas as colunas, e nunca é reescrito. O D1 é
derivado dele: dá para apagar o banco e recarregar tudo do R2, porque a carga é
idempotente e cada dia aponta para o Parquet de origem. O modelo do D1 (grão,
chaves, SCD2, guard rails de qualidade e números medidos) está em
[`etl/d1/README.md`](etl/d1/README.md).

Desde 23/12/2026 os jobs rodam no Worker `orus-etl`, em Containers da Cloudflare
([`cloudflare/etl`](cloudflare/etl)). O workflow `deploy-cloudflare` publica a cada push
na `main` que mexa no ETL, depois dos testes. Os workflows de coleta do Actions ficam
só para execução manual, com o Worker fora do ar.

| cron (UTC) | job | container | o que faz |
|---|---|---|---|
| `0 3 * * *` | collect_ranking | ColetaML (lite) | ranking de mais vendidos + ficha dos produtos → R2 |
| `20 3 * * *` | collect_trends | ColetaML (lite) | buscas em alta → R2 |
| `40 3 * * 1` | discover_categories | ColetaML (lite) | categorias-folha em `state/leaves.json` |
| `30 5 * * *` | load_d1 | CargaD1 (basic) | R2 → D1, com orçamento de escrita |

O `ColetaML` tem uma instância só, então dois jobs que tocam o token do ML nunca
rodam juntos. Cada container sobe, roda um job e sai. Medido em 23/12: a coleta de
ranking leva 8 min, com pico de 101 MB de memória e 6 s de CPU. Tudo cabe no incluído
do Workers Paid (US$ 5/mês), com limite de gasto de US$ 1 além disso em Workers e
Durable Objects.

Nenhum container fica ligado esquecido: o próprio container se encerra no prazo do
job (`timeout`), um alarme do Durable Object o destrói se passar do prazo, uma
varredura a cada 30 min faz o mesmo, e o workflow `vigia-cloudflare`, de fora da
Cloudflare, confere a cada 3 h se há algo ligado ou algum recurso inesperado na conta.

Workflows do GitHub Actions:

| cron (UTC) | workflow | o que faz | estado |
|---|---|---|---|
| em push na main | deploy-cloudflare | testes + `wrangler deploy` do `orus-etl` | ativo |
| `17 */3 * * *` | vigia-cloudflare | para container vencido e confere o inventário da conta | ativo |
| (manual) | collect-ranking | ranking de mais vendidos + ficha dos produtos → R2 | contingência |
| (sem cron) | collect-market | bestsellers + ofertas + reputação de seller → R2 | standby (403) |
| (manual) | collect-trends | buscas em alta no site → R2 | contingência |
| (manual) | discover-categories | atualiza as categorias-folha em `state/leaves.json` | contingência |
| (manual) | load-d1 | R2 → D1, com orçamento de escrita | contingência |
| `0 4 * * *` | check-data-health | idade e saúde dos datasets, e-mail se `red` | desligado |
| em push/PR | tests | pytest de `etl/` | ativo |

## Decisões de engenharia

**Uma coleta por vez, por causa do token.** O `refresh_token` do Mercado Livre só
pode ser usado uma vez: cada renovação devolve um par novo e invalida o anterior.
Dois processos renovando ao mesmo tempo derrubam um ao outro. Por isso todo
workflow que toca o token tem `concurrency` próprio, e o R2 (`state/tokens.json`) é
a fonte de verdade do token entre execuções, já que o Actions não guarda estado.

**O custo disso foi tempo, e depois dado.** Com chamadas sequenciais, a coleta foi
de 29 min (agosto) para 40 min (outubro) conforme a cobertura cresceu, e passou a
estourar o `timeout-minutes: 60`. Das 75 execuções até 02/11, 18 foram canceladas
em ~60 min cravados, e cada uma virou um dia sem dado: 57 dias de coleta numa
janela de 73. O teto agora é 120 min, e minuto de Actions é gratuito em repositório
público, mas isso só adia o problema. A correção de verdade é renovar o token uma
vez no começo e paralelizar as chamadas de dado.

**Corte de chamada morta.** A coleta de 02/11 fez 16.727 chamadas. 3.276 eram
`/visits` e `/reviews`, que respondiam 403 desde outubro e só traziam coluna nula.
Saíram em 12/2026. As colunas continuam no snapshot, nulas, para o schema da série
não mudar no meio.

**Coleta vazia falha.** No primeiro run depois da reativação, todas as 1.133
chamadas de ofertas deram 403 e o job terminou verde, sem gravar nada. Agora zero
linhas levanta erro e o Actions fica vermelho.

**Carga com orçamento.** O D1 gratuito aceita 100 mil linhas escritas por dia, e
desde 01/09/2026 falha as queries da conta quando passa disso. O loader calcula
exatamente quantas linhas vai escrever antes de gravar, e não toca no dia se não
couber. Na primeira carga real, a previsão foi de 75.028 escritas e o D1 contou
75.028.

**Qualidade tratada no modelo, não no relatório.** Três problemas do dado bruto
ficaram resolvidos na estrutura das tabelas:
- 38 produtos aparecem em duas categorias no mesmo dia, com as ofertas repetidas.
  Sem tratamento, elas contariam em dobro.
- 0,03% das ofertas têm preço absurdo, como um item de R$ 27 com concorrente a
  R$ 399.900.000. O agregado exclui o que passa de 20× a mediana do produto, e a
  fato guarda o preço bruto.
- 8.518 de 14 mil "mudanças" de reputação eram falha do enrichment, não mudança do
  vendedor. Esses casos não entram no histórico de reputação.

## Descobertas da API do Mercado Livre

- `/sites/MLB/search` foi restringido (403). Não usar.
- `/products/search` devolve produtos "filho" sem página e sem `/items` (404).
- **O caminho que funciona**: `/highlights/MLB/category/{id}` devolve os mais
  vendidos, e `/products/{id}/items` devolve todas as ofertas concorrentes.
- `buy_box_winner` em `/products/{id}` vem `null` quase sempre. O vencedor é a
  posição 0 de `/products/{id}/items`.
- `/highlights` devolve `PRODUCT` (catálogo, com disputa de buy box) e
  `USER_PRODUCT` (anúncio próprio, sem concorrente na página). Os dois são
  coletados.
- Parte das categorias dá 404 em `/highlights` (43 de 214 em setembro, 24 de 198
  em 02/11), mas o conjunto muda
  (MLB455298 sumiu em 24/08 e voltou em 10/09) e inclui sazonais de Natal. Não
  podar: o `highlights_tracker` só registra quem saiu e quem voltou.
- `/visits/items` aceita um id por chamada, e `/visits` e `/reviews` respondem 403
  desde outubro de 2026.
- Endpoints de outros vendedores (`/users/{id}/items/search`, `/items/{id}` de
  terceiro) dão 403.
- A autorização offline (`refresh_token`) precisa ser habilitada explicitamente
  no painel do app. Sem ela o token expira em 6 h.
- `403 PA_UNAUTHORIZED_RESULT_FROM_POLICIES` (PolicyAgent) vem de uma camada de
  política do Mercado Livre, antes do endpoint. Desde 23/11/2026 ele pega todo
  `/products/{id}/items`. Testar sem token não prova nada: o gateway devolve o
  mesmo código quando falta o token. Não mascarar IP: o risco é banir o app.

## Estrutura

```
etl/                     o pipeline (cwd de todo job)
  jobs/                  collect_ranking, collect_market, collect_trends, discover_categories,
                         load_d1, check_data_health, test_email
  services/              cliente do ML e token, coleta, enrichment, categorias,
                         tracker de 404, data health, job status, loader do D1, e-mail
  storage/               R2 (boto3), escrita de Parquet, D1 (REST ou SQLite local)
  d1/                    migrations e documentação do modelo
  src/                   config e webhook OAuth
  tests/
admin/                   painel de operação em Streamlit (runs, snapshots, saúde)
legado/                  produto de repricer, desligado em 02/11/2026
.github/workflows/       agendamento
```

## Rodando

Python 3.12, com cwd em `etl/`. Todos os imports são relativos a essa pasta.

```
cd etl
pip install -r requirements.txt

python -m jobs.collect_ranking
python -m jobs.collect_market --max-per-cat 10      # standby: 403 em /items
python -m jobs.collect_trends
python -m jobs.discover_categories --max-depth 2
python -m jobs.load_d1 --orcamento 90000            # ou --local ../data/d1.sqlite
python -m pytest -q
```

O `.env` fica na raiz do repositório. As variáveis são as do ML (`ML_APP_ID`,
`ML_CLIENT_SECRET`, `ML_REDIRECT_URI`, `ML_WEBHOOK_SECRET`), as do R2
(`R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`) e as do D1
(`D1_API_TOKEN`, `D1_ACCOUNT_ID`, `D1_DATABASE_ID`). Sem as do R2 a coleta grava em
disco local. No Actions, essas mesmas variáveis vão como secrets.

**Autorizar ou reautorizar o app no Mercado Livre** usa o webhook em FastAPI e um
túnel público:

```
pip install -r requirements-oauth.txt
uvicorn src.webhook:app --host 0.0.0.0 --port 8000      # terminal 1, em etl/
cloudflared tunnel --url http://localhost:8000          # terminal 2
```

Depois aponte o redirect URI do app para `<túnel>/oauth/callback` e abra
`<túnel>/oauth/start`. No cadastro do app, habilite o acesso offline e não marque
tópico de notificação: o pipeline não usa nenhum. O callback grava o token novo em
`state/tokens.json` no R2, por cima do anterior. Se o app mudou, troque
`ML_APP_ID` e `ML_CLIENT_SECRET` nos secrets do Actions antes de autorizar.

## Pendências

- Validação do app no Mercado Livre, para voltar a ler `/products/{id}/items`.
- Renovar o token uma vez no começo da coleta e paralelizar as chamadas, para
  resolver o timeout de vez.
- Consultar a reputação de cada vendedor uma vez por semana em vez de todo dia:
  são 8.725 das ~13 mil chamadas restantes.
- Padronizar fuso: a partição do R2 é em horário de Brasília e os crons são em UTC.
