# Camada estruturada no Cloudflare D1

O R2 guarda cada coleta de mercado como veio: um Parquet por dia em
`market_offers/`, com as 39 colunas do snapshot. É o arquivo bruto, e continua
sendo. O D1 é a camada modelada em cima dele: um esquema estrela pequeno,
consultável por SQL, desenhado para caber no plano gratuito da Cloudflare.

A separação é deliberada. O Parquet não muda e pode ser reprocessado a qualquer
momento. O D1 é derivado, e se o modelo mudar dá para apagar o banco e recarregar
os dias a partir do R2, porque a carga é idempotente e cada dia guarda o caminho do
snapshot de origem.

## Fluxo

```mermaid
flowchart LR
    ML["API do Mercado Livre<br/>/highlights + /products/{id}/items"]
    CM["collect_market<br/>03:00 UTC"]
    R2[("R2<br/>market_offers/date=…/snapshot-*.parquet<br/>bruto, todas as colunas")]
    LD["load_d1<br/>orçamento de escrita"]
    D1[("D1<br/>esquema estrela<br/>modelado e compacto")]
    CN[("R2<br/>state/category_names.json")]

    ML --> CM --> R2 --> LD --> D1
    CN --> LD
```

## Modelo

```mermaid
erDiagram
    category ||--o{ product_category_daily : "lista entre os mais vendidos"
    product  ||--o{ product_category_daily : ""
    product  ||--o{ item                   : "anunciado em"
    seller   ||--o{ item                   : "publica"
    seller   ||--o{ seller_status          : "histórico de reputação (SCD2)"
    product  ||--o{ offer_daily            : ""
    item     ||--o{ offer_daily            : "oferta do dia"
    product  ||--o{ product_daily          : "agregado do dia"
    enum_value ||--o{ offer_daily          : "listing / logística / frete"
    enum_value ||--o{ seller_status        : "nível / power status"

    category {
        TEXT category_id PK "MLB193633"
        TEXT name
        TEXT path
    }
    product {
        INTEGER product_key PK "chave substituta"
        TEXT ml_product_id UK "MLB… ou MLBU…"
        TEXT product_type "PRODUCT | USER_PRODUCT"
        TEXT name
        TEXT domain_id
        TEXT brand
        INTEGER first_seen_date
    }
    seller {
        INTEGER seller_id PK
        TEXT nickname
        INTEGER first_seen_date
    }
    seller_status {
        INTEGER seller_id PK, FK
        INTEGER valid_from PK "yyyymmdd"
        INTEGER reputation_level_id FK
        INTEGER power_status_id FK
        INTEGER tx_total
    }
    item {
        INTEGER item_num PK "MLB7848155458 -> 7848155458"
        INTEGER product_key FK
        INTEGER seller_id FK
        INTEGER official_store_id
        TEXT warranty
        TEXT state
        TEXT city
        INTEGER first_seen_date
    }
    product_category_daily {
        TEXT category_id PK, FK
        INTEGER captured_date PK
        INTEGER product_key PK, FK
    }
    offer_daily {
        INTEGER product_key PK, FK
        INTEGER captured_date PK
        INTEGER item_num PK, FK
        INTEGER rank "0 = buy box"
        INTEGER price_cents
        INTEGER original_price_cents
        INTEGER shipping_cost_cents
        INTEGER shipping_free
        INTEGER listing_type_id FK
        INTEGER logistic_type_id FK
        INTEGER shipping_mode_id FK
    }
    product_daily {
        INTEGER product_key PK, FK
        INTEGER captured_date PK
        INTEGER n_offers
        INTEGER n_offers_outlier
        INTEGER winner_item_num
        INTEGER winner_price_cents
        INTEGER min_price_cents
        INTEGER median_price_cents
        INTEGER max_price_cents
        INTEGER n_fulfillment
        INTEGER questions_count
    }
    enum_value {
        INTEGER enum_id PK
        TEXT kind UK
        TEXT value UK
    }
```

`load_run` fica fora do diagrama porque não se liga a nada: é uma linha por dia
carregado, com o snapshot de origem, quantas linhas entraram e quantas escritas
custou.

| tabela | grão | tipo | linhas após 57 dias |
|---|---|---|---|
| `offer_daily` | produto × dia × anúncio | fato | 928.583 |
| `product_daily` | produto × dia | fato agregada | 84.864 |
| `product_category_daily` | categoria × dia × produto | ponte | 87.156 |
| `item` | anúncio | dimensão | 84.282 |
| `seller` | vendedor | dimensão | 27.834 |
| `seller_status` | vendedor × mudança de reputação | dimensão SCD2 | 24.204 |
| `product` | produto de catálogo ou anúncio próprio | dimensão | 8.078 |
| `category` | categoria | dimensão | 176 |
| `enum_value` | valor categórico | lookup | 23 |
| `load_run` | dia carregado | linhagem | 57 |

## Decisões de modelagem

**O grão da fato é produto × dia × anúncio, e categoria fica fora dele.** O
snapshot tem uma linha por (categoria, produto, anúncio), porque a coleta parte dos
mais vendidos de cada categoria. Só que 38 produtos aparecem em duas categorias no
mesmo dia (snapshot de 02/11/2026), com as mesmas ofertas repetidas. Com a
categoria no grão, essas ofertas contariam em dobro em qualquer média de mercado. A
relação produto–categoria vai para `product_category_daily`, e a fato fica com uma
linha por oferta.

**Os tipos são escolhidos pelo tamanho.** Com cerca de 17 mil ofertas por dia,
cada byte a mais por linha custa uns 6 MB por ano, e o banco gratuito tem 500 MB.
Por isso preço é guardado em centavos inteiros (2 a 4 bytes, contra 8 de um REAL,
e sem erro de ponto flutuante), data como inteiro `yyyymmdd` (4 bytes contra 10 de
um texto ISO, e ainda legível), e `listing_type`, `logistic_type` e `shipping_mode`
viram ids de `enum_value` em vez de repetir `"gold_special"` e `"fulfillment"` em
toda linha. O id do anúncio perde o prefixo `MLB` e vira inteiro. O id de produto
não dá pra converter assim, porque catálogo é `MLB123`, anúncio próprio é `MLBU123`
e os números colidem. Daí a chave substituta `product_key`.

**A chave primária segue o padrão de consulta, e a fato não tem índice
secundário.** As fatos são `WITHOUT ROWID`, com a chave começando por
`product_key`: o histórico de um produto é uma leitura contígua, sem índice extra.
No D1 cada índice conta como uma escrita a mais por linha, então um índice por data
na `offer_daily` dobraria o custo da carga. Consulta de mercado inteiro num dia usa
`product_daily` (85 mil linhas, não 930 mil) ou entra por categoria via
`product_category_daily`, cuja chave começa por `category_id`.

**A reputação do seller é SCD tipo 2, e null não é mudança.** Reputação é fator
do modelo de buy box, então a história importa, mas gravar 8,7 mil sellers por dia
para registrar quase nenhuma mudança gastaria 9% da cota diária. `seller_status`
só ganha linha quando nível ou power status mudam. A primeira carga gerou 14 mil
"mudanças" em 50 dias, das quais 8.518 envolviam null e 1.860 seguiam o padrão
A → null → A: o enrichment do seller falhou naquele dia, e o seller não mudou nada.
A regra ficou assim: `reputation_level` nulo significa enrichment ausente e não
gera linha. `power_status` nulo com reputação preenchida é real (o seller não é
MercadoLíder) e gera. Com isso a tabela caiu de 36,8 mil para 24,2 mil linhas.

**Dimensões guardam o primeiro valor visto.** `item`, `product` e `seller` são
só-inserção. O que muda e explica a buy box (preço, frete, tipo de logística,
listing) mora na fato, dia a dia. Garantia e cidade do anúncio ficam como vistas na
primeira vez. A exceção é `seller.nickname`, que não existia nos snapshots
anteriores a 27/08: seller que entrou ali recebe o nome no primeiro snapshot que
trouxer.

**O agregado já aplica o guard rail de outlier, e a fato não.** Cerca de 0,03% das
ofertas têm preço absurdo (um item de R$ 27 com concorrente a R$ 399.900.000). Na
carga dos 57 dias foram 273 de 928.583. `offer_daily` guarda o preço bruto,
porque filtrar é decisão de análise. `product_daily` calcula mínimo, mediana e
máximo sem as ofertas acima de 20× a mediana do produto, e registra quantas foram
excluídas em `n_offers_outlier`.

**O que fica só no R2.** `tags` (2.821 combinações distintas num dia só), moeda e
condição (constantes: BRL e new), `tier` (sempre vazio) e `seller_ratings_negative`
(nunca veio preenchido). Visitas e reviews entram em `product_daily`, porque são
atributo do produto e não da oferta, mas com uma ressalva: vieram preenchidos até o
fim de setembro e chegam nulos desde outubro. Visitas só existem para o vencedor,
porque `/visits/items` aceita um id por chamada.

## Carga

`python -m jobs.load_d1` carrega os dias do R2 que ainda não estão em `load_run`,
do mais antigo para o mais novo, até acabar o que falta ou o orçamento de escrita.

O orçamento existe porque, desde 01/09/2026, o D1 gratuito **falha as queries** da
conta quando passa de 100 mil linhas escritas no dia, até 00:00 UTC. Antes de
escrever qualquer coisa, o loader consulta quais produtos, sellers, anúncios e
categorias do snapshot já existem (só os ids do snapshot, nunca a tabela inteira,
para não gastar a cota de leitura) e calcula exatamente quantas linhas vai gravar,
contando a escrita extra dos índices `UNIQUE`. Se não cabe, o dia não é tocado.
Na carga dos 57 dias a previsão bateu com o SQLite local até a última linha, e na
primeira carga no D1 de verdade (06/12/2026, dois dias) foram 75.028 escritas
previstas contra 75.028 contadas pelo próprio D1.

A ordem é estritamente cronológica porque o SCD2 compara cada dia com o estado
anterior. Quando há mais de um snapshot no mesmo dia (rerun manual, coleta parcial
com `--categories`), fica o maior, que é sempre a coleta completa.

Tudo é `ON CONFLICT DO NOTHING`. Uma carga interrompida no meio é retomada sem
duplicar e sem pagar de novo pelo que já entrou. O dia só conta como carregado
quando a linha de `load_run` é gravada, por último.

## Números medidos

Os 57 dias de histórico (22/08 a 02/11/2026) carregados num SQLite local, que é o
mesmo motor do D1:

| | |
|---|---|
| tamanho do banco | 53 MB |
| crescimento | ~0,93 MB por dia de coleta, ~340 MB/ano |
| escritas por dia de coleta | ~21,7 mil (média dos últimos 14 dias) |
| dia mais caro | 46,3 mil (o primeiro: tudo é novo) |
| backfill completo | 1,27 milhão de escritas, ~14 execuções com orçamento de 90 mil |

O limite que aperta primeiro é o de 500 MB por banco, em cerca de um ano e meio.
Quando chegar perto, há duas saídas que continuam gratuitas: abrir um banco por
ano (o plano permite 10 bancos e 5 GB na conta) ou manter em `offer_daily` só uma
janela recente, porque o Parquet no R2 já guarda tudo. Nenhuma das duas é
necessária agora.

## Consultas

Histórico de preço da buy box de um produto. Lê uma linha de `product` e uma de
`product_daily` por dia:

```sql
SELECT pd.captured_date,
       pd.winner_price_cents / 100.0 AS buy_box,
       pd.min_price_cents   / 100.0 AS menor_preco,
       pd.n_offers
FROM product_daily pd
JOIN product p USING (product_key)
WHERE p.ml_product_id = 'MLB24665401'
ORDER BY pd.captured_date;
```

Uma categoria ao longo do tempo: quantos produtos no ranking, concorrência média e
participação do Full. Entra pela chave de `product_category_daily`:

```sql
SELECT pcd.captured_date,
       count(*)                                         AS produtos,
       round(avg(pd.n_offers), 1)                       AS ofertas_por_produto,
       round(1.0 * sum(pd.n_fulfillment) / sum(pd.n_offers), 3) AS share_full
FROM product_category_daily pcd
JOIN product_daily pd
  ON pd.product_key = pcd.product_key AND pd.captured_date = pcd.captured_date
WHERE pcd.category_id = 'MLB193633'
GROUP BY 1
ORDER BY 1;
```

Quem segurou a buy box de um produto, dia a dia:

```sql
SELECT o.captured_date, s.nickname, o.price_cents / 100.0 AS preco, lt.value AS logistica
FROM offer_daily o
JOIN item i       ON i.item_num  = o.item_num
JOIN seller s     ON s.seller_id = i.seller_id
LEFT JOIN enum_value lt ON lt.enum_id = o.logistic_type_id
WHERE o.product_key = (SELECT product_key FROM product WHERE ml_product_id = 'MLB24665401')
  AND o.rank = 0
ORDER BY o.captured_date;
```

Reputação vigente de um seller numa data (consulta *as-of* do SCD2):

```sql
SELECT rl.value AS reputacao, ps.value AS power_status, s.valid_from
FROM seller_status s
LEFT JOIN enum_value rl ON rl.enum_id = s.reputation_level_id
LEFT JOIN enum_value ps ON ps.enum_id = s.power_status_id
WHERE s.seller_id = 450679177 AND s.valid_from <= 20261015
ORDER BY s.valid_from DESC
LIMIT 1;
```

Consulta que agrega o mercado inteiro sem filtro de produto ou categoria varre
`product_daily` toda. Hoje são 85 mil linhas, e a cota é de 5 milhões lidas por
dia. Vale ficar de olho quando o painel passar a ler daqui.

## Rodando

Com cwd em `etl/`:

```
python -m jobs.load_d1 --local ../data/d1.sqlite          # tudo num SQLite local
python -m jobs.load_d1 --migrar-apenas                   # só aplica as migrations no D1
python -m jobs.load_d1 --orcamento 90000                 # carga real
```

Precisa de `D1_API_TOKEN` (permissão D1:Edit) e `D1_DATABASE_ID`. O account id
vem de `D1_ACCOUNT_ID` ou, sem ele, do subdomínio do `R2_ENDPOINT`. As
migrations usam a mesma tabela `d1_migrations` do `wrangler d1 migrations apply`,
então os dois caminhos convivem.

## Limitações conhecidas

- Em 2 dos 84.864 produto-dias, dois anúncios aparecem com `rank = 0`. O produto
  veio de duas categorias em momentos diferentes da mesma coleta, e a ordem das
  ofertas mudou entre uma chamada e outra. `product_daily` fica com um só vencedor.
- 5.416 sellers só aparecem em snapshots anteriores a 27/08, que não tinham
  nickname, e nunca mais voltaram. Ficam sem nome.
- `captured_date` é a data da partição no R2, que o `parquet_writer` grava no
  horário de São Paulo. A coleta começa às 03:00 UTC, meia-noite em Brasília, então
  bate com o dia BRT. Já `snapshot_captured_at` em `load_run` é epoch, e os
  workflows agendam em UTC: é a mistura de fusos que o CLAUDE.md já aponta.

## Mercado para a aplicação (migration 0002)

O `load_d1` tem uma segunda fase, depois das ofertas: carrega os datasets `ranking/`,
`products/` e `trends/` do R2, um dia por vez e do mais antigo para o mais novo, com o que
sobrou do orçamento de escrita (`services/mercado_loader.py`). A aplicação (repositório privado
`orus-api`) lê essas tabelas pelo binding `MERCADO` do gateway, do orus-insights e do orus-sync,
para as telas de Concorrência, Ranking, Tendências, a posição no ranking da visão geral e a
comparação de título, ficha e fotos com os líderes da categoria (otimização de margem e análise
da IA).

| Tabela | Linha | Escritas |
|---|---|---|
| `ranking_daily` | categoria × dia × posição (`ml_id` = produto de catálogo, anúncio próprio ou anúncio) | uma por posição |
| `market_product` | ficha mais recente de cada produto de catálogo do ranking | só quando a ficha muda (upsert com `WHERE`) |
| `trend_daily` | busca em alta por escopo (`site` ou categoria) × dia × posição | uma por termo |
| `mercado_load` | controle: dataset × dia carregado | uma por dia |

Os nomes de categoria do ranking vão para a tabela `category` que já existia, a partir do
`state/category_names.json`.
