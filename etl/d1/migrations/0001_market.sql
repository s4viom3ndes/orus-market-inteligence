-- Camada estruturada da serie de mercado, em Cloudflare D1 (SQLite).
--
-- O R2 continua sendo o arquivo bruto: cada snapshot de market_offers fica la
-- em Parquet, com todas as colunas. Aqui entra o recorte modelado, pensado para
-- caber no plano gratuito do D1:
--
--   100.000 linhas escritas/dia   (indice conta como escrita extra)
--   5.000.000 linhas lidas/dia
--   500 MB por banco, 10 bancos, 5 GB na conta
--   desde 01/09/2026 a query FALHA ao passar do limite, ate 00:00 UTC
--
-- Daí as escolhas que se repetem abaixo:
--   * data como INTEGER yyyymmdd e preco em centavos: inteiro pequeno ocupa
--     2-4 bytes, REAL ocupa 8, e cada byte por oferta custa ~6 MB/ano;
--   * enums em tabela de lookup em vez de texto repetido em toda linha;
--   * tabelas fato WITHOUT ROWID com a chave comecando pelo que se consulta.
--     Nao ha indice secundario em fato: cada indice dobraria a escrita.

-- Valores categoricos de baixa cardinalidade (listing_type, logistic_type...).
CREATE TABLE enum_value (
    enum_id INTEGER PRIMARY KEY,
    kind    TEXT NOT NULL,
    value   TEXT NOT NULL,
    UNIQUE (kind, value)
);

CREATE TABLE category (
    category_id TEXT PRIMARY KEY,           -- MLB193633
    name        TEXT,
    path        TEXT                        -- "Casa > Cozinha > ..."
) WITHOUT ROWID;   -- chave TEXT em tabela com rowid criaria indice implicito: 2 escritas por linha

-- Chave substituta porque o id do ML nao cabe num inteiro sem ambiguidade:
-- catalogo e "MLB123", anuncio proprio e "MLBU123", e os numeros colidem.
CREATE TABLE product (
    product_key     INTEGER PRIMARY KEY,
    ml_product_id   TEXT NOT NULL UNIQUE,
    product_type    TEXT NOT NULL CHECK (product_type IN ('PRODUCT', 'USER_PRODUCT')),
    name            TEXT,
    domain_id       TEXT,
    family_name     TEXT,
    brand           TEXT,
    model           TEXT,
    line            TEXT,
    first_seen_date INTEGER NOT NULL
);

CREATE TABLE seller (
    seller_id       INTEGER PRIMARY KEY,
    nickname        TEXT,
    first_seen_date INTEGER NOT NULL
);

-- Reputacao como SCD tipo 2: linha nova so quando nivel ou power_status mudam.
-- E fator do modelo de buy box, entao precisa da historia, mas gravar 8,7 mil
-- sellers por dia para registrar quase nenhuma mudanca gastaria ~9% da cota.
CREATE TABLE seller_status (
    seller_id           INTEGER NOT NULL REFERENCES seller (seller_id),
    valid_from          INTEGER NOT NULL,   -- yyyymmdd
    reputation_level_id INTEGER REFERENCES enum_value (enum_id),
    power_status_id     INTEGER REFERENCES enum_value (enum_id),
    tx_total            INTEGER,            -- valor no dia da mudanca
    PRIMARY KEY (seller_id, valid_from)
) WITHOUT ROWID;

-- Anuncio (item). Atributos gravados como vistos na primeira vez; o que muda
-- e importa para a buy box (preco, frete, logistica) mora na fato.
CREATE TABLE item (
    item_num          INTEGER PRIMARY KEY, -- MLB7848155458 -> 7848155458
    product_key       INTEGER NOT NULL REFERENCES product (product_key),
    seller_id         INTEGER NOT NULL REFERENCES seller (seller_id),
    official_store_id INTEGER,
    warranty          TEXT,
    state             TEXT,
    city              TEXT,
    first_seen_date   INTEGER NOT NULL
);

-- Quais categorias listaram o produto entre os mais vendidos naquele dia.
-- Separado da fato porque 38 produtos aparecem em duas categorias no mesmo
-- snapshot (02/11/2026); na fato eles contariam as ofertas em dobro.
CREATE TABLE product_category_daily (
    category_id   TEXT    NOT NULL REFERENCES category (category_id),
    captured_date INTEGER NOT NULL,
    product_key   INTEGER NOT NULL REFERENCES product (product_key),
    PRIMARY KEY (category_id, captured_date, product_key)
) WITHOUT ROWID;

-- Fato: uma oferta (anuncio) de um produto num dia. rank 0 = buy box.
-- Preco bruto, sem filtro de outlier: o filtro e decisao de analise, e quem
-- consome a fato direto precisa aplicar (ver product_daily).
CREATE TABLE offer_daily (
    product_key         INTEGER NOT NULL,
    captured_date       INTEGER NOT NULL,
    item_num            INTEGER NOT NULL,
    rank                INTEGER NOT NULL,
    price_cents         INTEGER NOT NULL,
    original_price_cents INTEGER,
    shipping_cost_cents INTEGER,
    shipping_free       INTEGER NOT NULL CHECK (shipping_free IN (0, 1)),
    listing_type_id     INTEGER REFERENCES enum_value (enum_id),
    logistic_type_id    INTEGER REFERENCES enum_value (enum_id),
    shipping_mode_id    INTEGER REFERENCES enum_value (enum_id),
    PRIMARY KEY (product_key, captured_date, item_num),
    FOREIGN KEY (product_key) REFERENCES product (product_key),
    FOREIGN KEY (item_num)    REFERENCES item (item_num)
) WITHOUT ROWID;

-- Agregado por produto-dia, para painel e analise sem varrer a fato.
-- Estatisticas de preco ja excluem ofertas acima de 20x a mediana do produto
-- (~0,03% do total, ex.: item de R$27 com concorrente a R$399.900.000).
CREATE TABLE product_daily (
    product_key              INTEGER NOT NULL REFERENCES product (product_key),
    captured_date            INTEGER NOT NULL,
    n_offers                 INTEGER NOT NULL,
    n_offers_outlier         INTEGER NOT NULL,
    winner_item_num          INTEGER,
    winner_price_cents       INTEGER,
    min_price_cents          INTEGER,
    median_price_cents       INTEGER,
    max_price_cents          INTEGER,
    n_fulfillment            INTEGER NOT NULL,
    questions_count          INTEGER,
    visits_30d               INTEGER,
    reviews_count            INTEGER,
    reviews_avg_rating       REAL,
    PRIMARY KEY (product_key, captured_date)
) WITHOUT ROWID;

-- Linhagem: de qual snapshot do R2 veio cada dia carregado. Tambem e o que
-- torna a carga idempotente: dia presente aqui nao e recarregado.
CREATE TABLE load_run (
    captured_date        INTEGER PRIMARY KEY,
    source_key           TEXT    NOT NULL,  -- market_offers/date=.../snapshot-*.parquet
    snapshot_captured_at INTEGER NOT NULL,  -- epoch do snapshot
    n_offers             INTEGER NOT NULL,
    n_products           INTEGER NOT NULL,
    rows_written         INTEGER,           -- medido pelo D1, para acompanhar a cota
    loaded_at            INTEGER NOT NULL,
    loader_version       TEXT    NOT NULL
);
