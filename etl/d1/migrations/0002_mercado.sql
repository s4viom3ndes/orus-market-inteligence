-- Mercado para a aplicacao (telas Concorrencia, Ranking e Tendencias): ranking diario por
-- categoria, fichas dos produtos do ranking e buscas em alta. Vem dos datasets ranking/,
-- products/ e trends/ do R2, carregados pelo load_d1 depois das ofertas.

-- Uma linha por categoria x dia x posicao. ml_id e o produto de catalogo (PRODUCT), o
-- anuncio proprio (USER_PRODUCT) ou o anuncio (ITEM), como o /highlights devolve.
CREATE TABLE ranking_daily (
    category_id   TEXT NOT NULL,
    captured_date INTEGER NOT NULL,          -- yyyymmdd
    position      INTEGER NOT NULL,
    ml_id         TEXT NOT NULL,
    entity_type   TEXT NOT NULL,
    PRIMARY KEY (category_id, captured_date, position)
) WITHOUT ROWID;

-- Ficha mais recente de cada produto de catalogo que apareceu no ranking. So muda quando a
-- ficha muda (o upsert com WHERE nao conta escrita quando nada difere).
CREATE TABLE market_product (
    ml_product_id   TEXT PRIMARY KEY,
    name            TEXT,
    brand           TEXT,
    model           TEXT,
    domain_id       TEXT,
    attributes_json TEXT,
    picture_url     TEXT,
    pictures_count  INTEGER,
    updated_date    INTEGER NOT NULL
) WITHOUT ROWID;

-- Buscas em alta: scope_key = 'site' (Brasil) ou o id da categoria.
CREATE TABLE trend_daily (
    scope_key     TEXT NOT NULL,
    captured_date INTEGER NOT NULL,
    rank          INTEGER NOT NULL,
    keyword       TEXT NOT NULL,
    PRIMARY KEY (scope_key, captured_date, rank)
) WITHOUT ROWID;

-- Controle de carga por dataset e dia (o load_run das ofertas continua separado).
CREATE TABLE mercado_load (
    dataset       TEXT NOT NULL,
    captured_date INTEGER NOT NULL,
    source_key    TEXT NOT NULL,
    linhas        INTEGER NOT NULL,
    loaded_at     TEXT NOT NULL,
    PRIMARY KEY (dataset, captured_date)
) WITHOUT ROWID;
