# Legado: o produto de repricer

O Orus foi construído primeiro como produto para vendedores do Mercado Livre:
monitor de buy box, sugestão de preço por regra, um modelo de preço ótimo (logit
condicional da buy box mais um MDP com value iteration) e dois painéis em
Streamlit. Rodou em produção de 22/08 a 02/11/2026 e foi desligado com o pipeline
saudável. Depois disso o foco do repositório passou a ser só o pipeline de dados
(ver o [README da raiz](../README.md)).

O código ficou aqui porque ainda é a parte mais densa do trabalho: o modelo de
preço, a estimação no notebook e o raciocínio de produto. Ele não roda no lugar.
Os imports são relativos a `etl/`, e as peças de base que ele usa (cliente do ML,
R2, job status) continuaram em `etl/`. Para rodar o produto como era:

```
git checkout produto-repricer-v1
```

A tag aponta para o último commit com tudo em `etl/`, e o
[`PRODUTO.md`](PRODUTO.md) é o README daquela época, com setup, modelo de preço,
configuração de cliente e troubleshooting.

| caminho | o que era |
|---|---|
| `etl/jobs/` | `monitor_buy_box`, `run_repricer`, `optimize_prices`, `track_client_history`, `scheduler` (loop de dev) |
| `etl/services/price_model.py` | probabilidade de buy box e margem, funções puras |
| `etl/services/price_optimizer.py` | argmax de lucro esperado, estático ou MDP |
| `etl/services/market_insights.py` | OLS pooled dos fatores de buy box, uso interno |
| `etl/services/` (resto) | repricer por regra, monitor, config e histórico de cliente |
| `etl/models/` | modelos pydantic do multi-tenant, nunca ligados |
| `etl/scripts/` | custo de infra por cliente, market insights sob demanda |
| `etl/tests/` | testes desse código (o CI não roda mais) |
| `dashboard/` | painel do cliente em Streamlit |
| `auth/` | scaffold multi-tenant (SQLite, login), nunca ligado |
| `notebooks/` | `01_buy_box_e_margem.ipynb`, de onde saem os coeficientes do modelo |
| `workflows/` | os quatro workflows de cliente, desabilitados desde 02/11 |
| `_design/` | handoff do redesign do painel |
| `ROADMAP.md` | o que faltava para o produto |
| `requirements.txt` | dependências que só esse código usa |

Uma dívida conhecida ficou registrada aqui: produção rodou com os coeficientes de
12/09 (+96,1% de preço-sombra para quem já tem a buy box), e a reestimação de 20/09
dá +72,2%. O número a citar é o de 20/09.

Se o painel do cliente estiver publicado no Streamlit Cloud, o arquivo principal
agora é `legado/dashboard/app.py`.
