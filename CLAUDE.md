# Orus

Pipeline de dados de mercado do Mercado Livre: coleta diária dos mais vendidos por
categoria e de todas as ofertas concorrentes, bruto em Parquet no R2, modelado em
esquema estrela no D1. O consumidor previsto é um workflow de agentes de IA lendo
o D1.

Repositório **público**: nada de dado de cliente, credencial ou pesquisa comercial
aqui dentro.

O foco é arquitetura de ETL. O produto de repricer (monitor de buy box, modelo de
preço, MDP, painel do cliente) foi desligado em 02/11/2026 e está em `legado/`.
Não evoluir esse código. A tag `produto-repricer-v1` guarda o estado em que ele
rodava inteiro.

**Teto de custo: US$ 5/mês.** Desde 23/12/2026 a conta tem o Workers Paid; todo desenho
tem que caber no incluído dele (e no gratuito do GitHub Actions), sem excedente. O
limite de gasto da Cloudflare (US$ 1 além do incluído, com aviso a US$ 0,50) só cobre
Workers e Durable Objects: Containers, D1, R2, KV, Queues e Workers AI precisam de teto
no próprio desenho. Antes de propor algo, conferir os limites atuais na documentação e
medir o volume real contra eles.

## Stack

- Python 3.12, com cwd sempre em `etl/` (imports relativos a essa pasta)
- polars (Parquet sem pyarrow), httpx, boto3 → R2, sqlite3/REST → D1
- Cloudflare Workers + Containers para o agendamento dos jobs (`cloudflare/etl`),
  publicado pelo GitHub Actions (`deploy-cloudflare`)
- FastAPI + uvicorn só para reautorizar o OAuth (`requirements-oauth.txt`)
- Streamlit no `admin/` (painel de operação)

## Estrutura

```
etl/
  jobs/
    collect_ranking.py      ranking de mais vendidos + ficha dos produtos -> R2
    collect_market.py       bestsellers + ofertas + reputacao de seller -> R2 (standby)
    collect_trends.py       buscas em alta -> R2
    discover_categories.py  categorias-folha -> state/leaves.json
    load_d1.py              R2 -> D1, cronologico, com orcamento: ofertas e depois ranking/fichas/tendencias
    check_data_health.py    idade/saude dos datasets, email se red (workflow desligado)
    test_email.py           CLI para testar SMTP
  services/
    ml_client.py            HTTP com auto-refresh de token por expires_at
    token_store.py          tokens.json local + espelho em state/tokens.json no R2
    search.py               iter_highlights, iter_product_items, normalize_offer
    categories.py           walker da arvore por max_depth
    category_names.py       cache {cat_id: {name, path}}
    enrichment.py           questions por produto + reputacao por seller
    highlights_tracker.py   registra categorias sem ranking, sem podar
    data_health.py          metricas green/yellow/red por dataset
    job_status.py           context manager track() -> state/job_status/
    d1_loader.py            snapshot -> tabelas do D1, escritas calculadas antes
    mercado_loader.py       ranking, fichas e buscas em alta -> D1 (lido pela aplicacao)
    email_notifier.py       SMTP + destinatarios extras via NOTIFY_EMAILS
  storage/
    r2.py                   cliente boto3
    parquet_writer.py       write_snapshot (particao em horario de Sao Paulo)
    d1.py                   D1 via REST ou SQLite local, mesma interface
  d1/
    migrations/             schema do D1
    README.md               diagrama, modelagem, numeros medidos, consultas
  src/
    config.py               .env da raiz, WATCHLIST_CATEGORIES, USE_REMOTE_STORAGE
    webhook.py              FastAPI: /oauth/start, /oauth/callback, /webhook/ml/{secret}
  tests/
  requirements.txt          so o pipeline
  requirements-oauth.txt    + fastapi/uvicorn
cloudflare/etl/              Worker orus-etl: crons + containers ColetaML (lite) e CargaD1 (basic)
arquitetura/                 diagrama da arquitetura (.drawio e .drawio.svg)
admin/                      Streamlit de ops: runs, snapshots, config, notificacoes, data health
legado/                     produto de repricer arquivado (ver legado/README.md)
```

## Workflows

Os jobs rodam no cron do Worker `orus-etl` (Cloudflare), um container por execucao:

| cron (UTC) | job | container |
|---|---|---|
| `0 3 * * *` | collect_ranking (~8 min) | ColetaML, lite |
| `20 3 * * *` | collect_trends | ColetaML, lite |
| `40 3 * * 1` | discover_categories --max-depth 2 | ColetaML, lite |
| `30 5 * * *` | load_d1 --orcamento 90000 | CargaD1, basic |

O cron do Worker tem 15 min de relogio: job do ML que passe disso precisa ser
quebrado. Execucao manual: `POST /run/<job>` no `orus-etl` com o header `x-chave`
(`ETL_RUN_KEY` no `.env` e nos secrets). O `ColetaML` usa um unico Durable Object
("ml") e recusa um segundo job enquanto um roda. Rotas protegidas: `POST /run/<job>`,
`GET /status`, `POST /parar`.

A entrada `Leitura` (`estado()`, por service binding, sem URL) entrega ao painel de operacao o
ultimo status de cada job, a agenda e o estado dos containers. E so leitura, com lista fechada de
campos: nao expor nela o resto do R2, onde fica `state/tokens.json`.

Nenhum container fica ligado esquecido. Cada trava funciona sozinha:

1. `timeout` do Linux dentro do container: SIGTERM no prazo do job, SIGKILL 20 s depois.
2. Alarme do Durable Object, marcado na largada: destroi o container no prazo + 60 s,
   mesmo que a invocacao que o iniciou tenha morrido.
3. Varredura no cron `*/30 * * * *` do Worker: destroi container alem do prazo.
4. Workflow `vigia-cloudflare` no GitHub Actions, a cada 3 h: `GET /status`, `POST
   /parar` no que estiver vencido, e confere se a conta so tem o Worker e os
   containers esperados. Qualquer achado falha o workflow, e o GitHub avisa por e-mail.

Prazos: collect_ranking 13 min, collect_trends 5 min, discover_categories e load_d1
10 min. Inactivity timeout de 60 s: Durable Object ocioso derruba o container.

GitHub Actions:

| cron (UTC) | workflow | estado |
|---|---|---|
| push na main | deploy-cloudflare | testes + `wrangler deploy` do `orus-etl` e dos segredos |
| `17 */3 * * *` | vigia-cloudflare | trava externa: para container vencido, confere inventario |
| (manual) | collect-ranking | contingencia, so com o Worker fora do ar |
| (sem cron) | collect-market | standby desde 23/12/2026: 403 em `/items` (cron comentado + disabled na API) |
| (manual) | collect-trends | contingencia |
| (manual) | discover-categories | contingencia |
| (manual) | load-d1 | contingencia; orcamento 90 mil escritas |
| `0 4 * * *` | check-data-health | desligado (cron comentado + disabled na API) |
| push/PR | tests | ativo |

Todo workflow que toca o token do ML usa `concurrency: <nome>` com
`cancel-in-progress: false`: o **refresh_token e single-use**, e dois runs
renovando ao mesmo tempo quebram um ao outro. O `load-d1` nao toca no token.

Secrets: `CLOUDFLARE_API_TOKEN` (so deploy: Workers Scripts, Containers, Account
Settings Read), `CLOUDFLARE_ACCOUNT_ID`, `ETL_RUN_KEY`, `ETL_WORKER_URL`, `ML_APP_ID`, `ML_CLIENT_SECRET`, `ML_REDIRECT_URI`, `ML_WEBHOOK_SECRET`,
`R2_ENDPOINT`, `R2_ACCESS_KEY_ID`, `R2_SECRET_ACCESS_KEY`, `R2_BUCKET`,
`D1_API_TOKEN`, `D1_ACCOUNT_ID`, `D1_DATABASE_ID`, e `SMTP_*`/`NOTIFY_EMAILS` para
o health check.

## Camadas de dado

O Parquet no R2 e o bruto e nunca e reescrito. O D1 e derivado: da para apagar e
recarregar do R2, porque a carga e idempotente (`ON CONFLICT DO NOTHING`) e
`load_run` guarda o snapshot de origem de cada dia.

D1 gratuito: 100 mil linhas escritas/dia, 5 milhoes lidas, 500 MB por banco, e
**desde 01/09/2026 a query falha ao estourar**, ate 00:00 UTC. Indice conta como
escrita extra. Daí: o loader calcula as escritas antes de gravar e para quando o
orcamento acaba; fato `WITHOUT ROWID` sem indice secundario; preco em centavos,
data `yyyymmdd`, enum em lookup. A carga e estritamente cronologica porque a
reputacao de seller e SCD2. Detalhe em `etl/d1/README.md`.

Token do D1 e de conta (`cfat_`): `/user/tokens/verify` recusa, use
`/accounts/{id}/tokens/verify`.

## Descobertas da API do ML

- `/sites/MLB/search` foi **restringido** (403). Nao usar.
- `/products/search` devolve produtos "filho" sem PDP e sem `/items` (404).
- **Caminho que funciona**: `/highlights/{site}/category/{cat_id}` → bestsellers,
  dai `/products/{id}/items` → todas as ofertas. Posicao 0 = vencedor da buy box
  (`buy_box_winner` no `/products/{id}` vem `null` quase sempre).
- `/highlights` devolve `PRODUCT` e `USER_PRODUCT` (anuncio proprio, sem
  concorrente). Os dois sao coletados.
- Parte das categorias da 404 em `/highlights` a cada run, com rotatividade
  medida e sazonais de Natal. **Nao podar**: `highlights_tracker` so registra.
- `/visits/items` e `/reviews/item/{id}` dao 403 desde outubro/2026 e sairam da
  coleta em 12/2026. As colunas seguem no snapshot, nulas.
- `reviews_*` e `questions_count` sao do **produto**, iguais para todo concorrente.
  Quem diferencia vendedor e a reputacao por seller (desde 27/08; snapshots
  anteriores nao tem as colunas).
- ~0,03% das ofertas tem preco absurdo (R$27 contra R$399.900.000). Qualquer
  estatistica de preco relativo precisa cortar acima de 20x a mediana do produto.
- O mesmo produto pode vir de duas categorias no mesmo snapshot, com as ofertas
  repetidas. Deduplicar por (produto, anuncio) antes de contar.
- Endpoints de outros sellers (`/users/{id}/items/search`, `/items/{id}` alheio)
  dao 403.
- Autorizacao offline (`refresh_token`) tem que ser habilitada **explicitamente**
  no painel do app. Sem isso o token expira em 6h.
- 403 `PA_UNAUTHORIZED_RESULT_FROM_POLICIES` (PolicyAgent) aparece quando
  IP/app/token esta em estado ruim. Desde 23/11/2026 pega todo `/products/{id}/items`
  enquanto o resto responde 200, e outros devs relatam o mesmo. App novo nao resolveu
  (testado em 23/12); a hipotese e exigencia de app certificado. O collect-ranking
  sonda o endpoint uma vez por dia (`ofertas_http_status`).

## Fluxo de token

`tokens.json` guarda `access_token`, `refresh_token`, `expires_at`.
`ml_client.get_access_token()` renova com margem de 5 min via `/oauth/token`. Como
o Actions nao tem disco persistente, `state/tokens.json` no R2 e a fonte de verdade
na pratica; `token_store` grava local tambem.

## Rodando localmente

```
cd etl
pip install -r requirements.txt
python -m jobs.collect_ranking
python -m jobs.collect_market --max-per-cat 10    # standby
python -m jobs.collect_trends
python -m jobs.discover_categories --max-depth 2
python -m jobs.load_d1 --orcamento 90000          # --local <arquivo.sqlite> para testar
python -m pytest -q
```

Rodar um job localmente com as credenciais do R2 no `.env` grava
`state/job_status/` no R2 (o `track()` nao distingue local de producao).

Reautorizar no ML: `pip install -r requirements-oauth.txt`, depois
`uvicorn src.webhook:app --port 8000` em `etl/` e `cloudflared tunnel --url
http://localhost:8000` em outro terminal.

## Datasets

```
R2
  ranking/date=.../snapshot-*.parquet                      1 linha = categoria x posicao (PRODUCT, USER_PRODUCT e ITEM)
  products/date=.../snapshot-*.parquet                     1 linha = produto de catalogo unico no dia
  market_offers/date=YYYY-MM-DD/snapshot-<epoch>.parquet   1 linha = oferta (categoria x produto x seller); parado em 02/11/2026
  trends/date=.../snapshot-*.parquet
  state/tokens.json, leaves.json, highlights_404.json, category_names.json
  state/job_status/<job>_latest.json + history/
  state/data_health/
  reprice_suggestions/, price_optimizer/, buy_box_history/, state/clients/   (legado, congelados)

D1 (orus-market)
  offer_daily, product_daily, product_category_daily, item, product, seller,
  seller_status (SCD2), category, enum_value, load_run
  ranking_daily, market_product, trend_daily, mercado_load   (mercado da aplicacao, 0002)
```

## Nao fazer

- Nao usar `/sites/MLB/search`.
- Nao commitar `.env`, `tokens.json`, `client_*.yaml`, `docs/` nem nada com dado de
  cliente. **O repo e publico.**
- Nao mascarar IP para contornar o PolicyAgent: risco de banir o app.
- Nao chamar `/products/{id}/items` em produto com `parent_id`.
- Nao podar categoria que da 404 em `/highlights`.
- Nao rodar dois jobs que tocam token ao mesmo tempo, nem disparar um workflow de
  coleta do Actions com o `orus-etl` ativo.
- Nao carregar o D1 fora de ordem cronologica nem sem orcamento.
- Nao evoluir o codigo de `legado/`.
