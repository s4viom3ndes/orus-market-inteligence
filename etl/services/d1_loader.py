"""Carrega um snapshot de market_offers (Parquet do R2) no schema do D1.

A carga roda em etapas porque as chaves substitutas so existem depois do insert:

  1. leitura: quais produtos, sellers, itens e categorias do snapshot ja existem
     (consulta so os ids do snapshot, nunca a tabela inteira - a cota de leitura
     e de 5 milhoes/dia e a tabela de itens cresce todo dia);
  2. orcamento: conta exatamente quantas linhas vao ser escritas. Se nao cabe
     no que sobrou da cota do dia, nao escreve nada;
  3. dimensoes; 4. leitura das chaves; 5. fatos e load_run.

Tudo e idempotente (ON CONFLICT DO NOTHING), entao uma carga interrompida no
meio e retomada sem duplicar nem gastar escrita com o que ja entrou. O dia so
conta como carregado quando a linha em load_run e gravada, por ultimo.
"""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass, field

import polars as pl

from storage.d1 import insert_statements, lit

log = logging.getLogger(__name__)

LOADER_VERSION = "1"
OUTLIER_X_MEDIANA = 20
IN_CHUNK = 3000            # ids por clausula IN, abaixo do teto de 100 KB

# kind no enum_value -> coluna no snapshot
ENUMS = {
    "listing_type": "listing_type_id",
    "logistic_type": "shipping_logistic_type",
    "shipping_mode": "shipping_mode",
    "reputation_level": "seller_reputation_level",
    "power_status": "seller_power_status",
}
# escritas por linha inserida: tabela com UNIQUE alem da PK grava o indice tambem
CUSTO = {"enum_value": 2, "product": 2}


@dataclass
class Resultado:
    captured_date: int
    carregado: bool
    escritas_previstas: int
    contagens: dict = field(default_factory=dict)
    motivo: str = ""


# --- preparo ----------------------------------------------------------------

def _garante(df: pl.DataFrame, col: str, dtype) -> pl.DataFrame:
    return df if col in df.columns else df.with_columns(pl.lit(None, dtype=dtype).alias(col))


def preparar(df: pl.DataFrame) -> pl.DataFrame:
    """Normaliza snapshots de versoes diferentes (colunas de seller so existem
    desde 27/08) e converte o que vai virar inteiro."""
    for col, dt in [("product_type", pl.Utf8), ("seller_nickname", pl.Utf8),
                    ("seller_reputation_level", pl.Utf8), ("seller_power_status", pl.Utf8),
                    ("seller_tx_total", pl.Int64), ("visits_30d", pl.Int64),
                    ("reviews_count", pl.Int64), ("reviews_avg_rating", pl.Float64),
                    ("questions_count", pl.Int64), ("original_price", pl.Float64),
                    ("shipping_cost", pl.Float64), ("official_store_id", pl.Int64),
                    ("brand", pl.Utf8), ("model", pl.Utf8), ("line", pl.Utf8),
                    ("family_name", pl.Utf8), ("domain_id", pl.Utf8), ("product_name", pl.Utf8),
                    ("warranty", pl.Utf8), ("state", pl.Utf8), ("city", pl.Utf8),
                    ("shipping_free", pl.Boolean)]:
        df = _garante(df, col, dt)
    cents = lambda c: (pl.col(c).cast(pl.Float64) * 100).round().cast(pl.Int64)
    return df.with_columns(
        pl.col("item_id").str.slice(3).cast(pl.Int64).alias("item_num"),
        pl.when(pl.col("product_type").is_null())
          .then(pl.when(pl.col("catalog_product_id").str.starts_with("MLBU"))
                  .then(pl.lit("USER_PRODUCT")).otherwise(pl.lit("PRODUCT")))
          .otherwise(pl.col("product_type")).alias("product_type"),
        cents("price").alias("price_cents"),
        cents("original_price").alias("original_price_cents"),
        cents("shipping_cost").alias("shipping_cost_cents"),
        pl.col("shipping_free").fill_null(False).cast(pl.Int8).alias("shipping_free"),
        pl.col("seller_id").cast(pl.Int64),
    ).filter(pl.col("item_num").is_not_null() & pl.col("price_cents").is_not_null())


def _ofertas(df: pl.DataFrame) -> pl.DataFrame:
    """Uma linha por produto x anuncio. O mesmo produto pode vir de duas
    categorias no mesmo snapshot, com as mesmas ofertas repetidas."""
    return df.sort("rank").unique(subset=["catalog_product_id", "item_num"], keep="first")


def resumo_produto(of: pl.DataFrame) -> pl.DataFrame:
    """Agregado por produto, com o guard rail de outlier de preco."""
    med = of.group_by("catalog_product_id").agg(pl.col("price_cents").median().alias("_med"))
    of = of.join(med, on="catalog_product_id").with_columns(
        (pl.col("price_cents") > pl.col("_med") * OUTLIER_X_MEDIANA).alias("_outlier"))
    limpo = pl.col("price_cents").filter(~pl.col("_outlier"))
    return of.sort("rank").group_by("catalog_product_id").agg(
        pl.len().alias("n_offers"),
        pl.col("_outlier").sum().cast(pl.Int64).alias("n_offers_outlier"),
        pl.col("item_num").first().alias("winner_item_num"),
        pl.col("price_cents").first().alias("winner_price_cents"),
        limpo.min().alias("min_price_cents"),
        limpo.median().round().cast(pl.Int64).alias("median_price_cents"),
        limpo.max().alias("max_price_cents"),
        (pl.col("shipping_logistic_type") == "fulfillment").sum().cast(pl.Int64).alias("n_fulfillment"),
        pl.col("questions_count").max().alias("questions_count"),
        pl.col("visits_30d").max().alias("visits_30d"),
        pl.col("reviews_count").max().alias("reviews_count"),
        pl.col("reviews_avg_rating").max().alias("reviews_avg_rating"),
    )


# --- leitura -----------------------------------------------------------------

def _select_in(db, sql_prefixo: str, ids: list) -> list[dict]:
    out = []
    for i in range(0, len(ids), IN_CHUNK):
        chunk = ids[i:i + IN_CHUNK]
        out += db.execute(f"{sql_prefixo} IN ({', '.join(lit(x) for x in chunk)})")
    return out


def _rows(df: pl.DataFrame, cols: list[str]) -> list[tuple]:
    return list(df.select(cols).iter_rows())


# --- carga -------------------------------------------------------------------

def carregar(db, df_bruto: pl.DataFrame, captured_date: int, source_key: str,
             captured_at: int, nomes_categoria: dict, orcamento: int | None = None) -> Resultado:
    df = preparar(df_bruto)
    of = _ofertas(df)
    tem_status = "seller_power_status" in df_bruto.columns

    # 1. o que ja existe
    enum_ids = {(r["kind"], r["value"]): r["enum_id"]
                for r in db.execute("SELECT enum_id, kind, value FROM enum_value")}
    prods = of.unique("catalog_product_id", keep="first")
    sellers = of.unique("seller_id", keep="first")
    itens = of.unique("item_num", keep="first")
    cats = df.select("category_id").unique()

    prod_exist = {r["ml_product_id"] for r in _select_in(
        db, "SELECT ml_product_id FROM product WHERE ml_product_id", prods["catalog_product_id"].to_list())}
    seller_exist = {r["seller_id"]: r["nickname"] for r in _select_in(
        db, "SELECT seller_id, nickname FROM seller WHERE seller_id", sellers["seller_id"].to_list())}
    item_exist = {r["item_num"] for r in _select_in(
        db, "SELECT item_num FROM item WHERE item_num", itens["item_num"].to_list())}
    cat_exist = {r["category_id"] for r in _select_in(
        db, "SELECT category_id FROM category WHERE category_id", cats["category_id"].to_list())}

    novos_enum = sorted({(k, v) for k, col in ENUMS.items() for v in df[col].drop_nulls().unique().to_list()}
                        - set(enum_ids))
    novos_prod = prods.filter(~pl.col("catalog_product_id").is_in(list(prod_exist)))
    novos_seller = sellers.filter(~pl.col("seller_id").is_in(list(seller_exist)))
    # snapshots anteriores a 27/08 nao tinham seller_nickname; quem entrou ali
    # recebe o nome no primeiro snapshot que trouxer
    sem_nome = [(sid, nick) for sid, nick in sellers.select("seller_id", "seller_nickname").iter_rows()
                if sid in seller_exist and seller_exist[sid] is None and nick is not None]
    novos_item = itens.filter(~pl.col("item_num").is_in(list(item_exist)))
    novas_cat = [c for c in cats["category_id"].to_list() if c not in cat_exist]

    # SCD2 de reputacao: so grava quando muda em relacao ao ultimo estado conhecido
    # (comparado pelo texto do enum, para a conta ser exata antes de inserir)
    pend_status: list[tuple] = []
    if tem_status:
        valor = {i: v for (_, v), i in enum_ids.items()}
        atual: dict[int, tuple] = {}
        for r in sorted(_select_in(db, "SELECT seller_id, valid_from, reputation_level_id, power_status_id "
                                       "FROM seller_status WHERE seller_id", sellers["seller_id"].to_list()),
                        key=lambda r: r["valid_from"]):
            if r["valid_from"] <= captured_date:
                atual[r["seller_id"]] = (valor.get(r["reputation_level_id"]), valor.get(r["power_status_id"]))
        # reputation_level nulo = enrichment do seller falhou naquele dia, nao
        # mudanca. Sem esse filtro, 8.518 das 14.073 "mudancas" de 13/09 a 02/11
        # envolviam null, 1.860 delas no padrao A -> null -> A. power_status nulo
        # com reputacao preenchida e real: o seller nao e MercadoLider.
        pend_status = [r for r in sellers.select("seller_id", "seller_reputation_level",
                                                 "seller_power_status", "seller_tx_total").iter_rows()
                       if r[1] is not None and atual.get(r[0]) != (r[1], r[2])]

    pcd = df.select("category_id", "catalog_product_id").unique()
    resumo = resumo_produto(of)

    # 2. orcamento exato
    previstas = (len(novos_enum) * CUSTO["enum_value"] + len(novas_cat)
                 + novos_prod.height * CUSTO["product"] + novos_seller.height + len(sem_nome)
                 + novos_item.height + len(pend_status) + pcd.height
                 + of.height + resumo.height + 1)
    contagens = {"ofertas": of.height, "produtos": prods.height, "produtos_novos": novos_prod.height,
                 "sellers_novos": novos_seller.height, "sellers_nomeados": len(sem_nome), "itens_novos": novos_item.height}
    if orcamento is not None and previstas > orcamento:
        return Resultado(captured_date, False, previstas, contagens,
                         f"{previstas} escritas previstas > {orcamento} disponiveis")

    # 3. dimensoes
    stmts: list[str] = []
    stmts += insert_statements("enum_value", ["kind", "value"], novos_enum)
    stmts += insert_statements("category", ["category_id", "name", "path"],
                               [(c, (nomes_categoria.get(c) or {}).get("name"),
                                 (nomes_categoria.get(c) or {}).get("path")) for c in novas_cat])
    stmts += insert_statements(
        "product", ["ml_product_id", "product_type", "name", "domain_id", "family_name",
                    "brand", "model", "line", "first_seen_date"],
        [r + (captured_date,) for r in _rows(novos_prod, [
            "catalog_product_id", "product_type", "product_name", "domain_id", "family_name",
            "brand", "model", "line"])],
        on_conflict="(ml_product_id) DO NOTHING")
    stmts += insert_statements("seller", ["seller_id", "nickname", "first_seen_date"],
                               [r + (captured_date,) for r in _rows(novos_seller, ["seller_id", "seller_nickname"])])
    stmts += insert_statements("seller", ["seller_id", "nickname", "first_seen_date"],
                               [(sid, nick, captured_date) for sid, nick in sem_nome],
                               on_conflict="(seller_id) DO UPDATE SET nickname = excluded.nickname")
    for s in stmts:
        db.execute(s)

    # 4. chaves
    enum_ids = {(r["kind"], r["value"]): r["enum_id"]
                for r in db.execute("SELECT enum_id, kind, value FROM enum_value")}
    pkey = {r["ml_product_id"]: r["product_key"] for r in _select_in(
        db, "SELECT product_key, ml_product_id FROM product WHERE ml_product_id",
        prods["catalog_product_id"].to_list())}
    e = lambda kind, v: enum_ids.get((kind, v)) if v is not None else None

    # 5. itens, status, fatos
    stmts = insert_statements(
        "item", ["item_num", "product_key", "seller_id", "official_store_id", "warranty",
                 "state", "city", "first_seen_date"],
        [(i, pkey[p], s, o, w, st, c, captured_date) for i, p, s, o, w, st, c in _rows(
            novos_item, ["item_num", "catalog_product_id", "seller_id", "official_store_id",
                         "warranty", "state", "city"])])

    stmts += insert_statements(
        "seller_status", ["seller_id", "valid_from", "reputation_level_id", "power_status_id", "tx_total"],
        [(sid, captured_date, e("reputation_level", rep), e("power_status", pw), tx)
         for sid, rep, pw, tx in pend_status])

    stmts += insert_statements(
        "product_category_daily", ["category_id", "captured_date", "product_key"],
        [(c, captured_date, pkey[p]) for c, p in _rows(pcd, ["category_id", "catalog_product_id"])])

    stmts += insert_statements(
        "offer_daily", ["product_key", "captured_date", "item_num", "rank", "price_cents",
                        "original_price_cents", "shipping_cost_cents", "shipping_free",
                        "listing_type_id", "logistic_type_id", "shipping_mode_id"],
        [(pkey[p], captured_date, i, rk, pc, opc, sc, sf,
          e("listing_type", lt), e("logistic_type", lg), e("shipping_mode", sm))
         for p, i, rk, pc, opc, sc, sf, lt, lg, sm in _rows(of, [
             "catalog_product_id", "item_num", "rank", "price_cents", "original_price_cents",
             "shipping_cost_cents", "shipping_free", "listing_type_id",
             "shipping_logistic_type", "shipping_mode"])])

    cols_resumo = ["n_offers", "n_offers_outlier", "winner_item_num", "winner_price_cents",
                   "min_price_cents", "median_price_cents", "max_price_cents", "n_fulfillment",
                   "questions_count", "visits_30d", "reviews_count", "reviews_avg_rating"]
    stmts += insert_statements(
        "product_daily", ["product_key", "captured_date"] + cols_resumo,
        [(pkey[r[0]], captured_date) + r[1:] for r in _rows(resumo, ["catalog_product_id"] + cols_resumo)])

    for s in stmts:
        db.execute(s)

    db.execute(
        "INSERT INTO load_run (captured_date, source_key, snapshot_captured_at, n_offers, n_products, "
        "rows_written, loaded_at, loader_version) VALUES "
        f"({captured_date}, {lit(source_key)}, {int(captured_at)}, {of.height}, {prods.height}, "
        f"{previstas}, {int(time.time())}, {lit(LOADER_VERSION)}) ON CONFLICT DO NOTHING")

    contagens["status_novos"] = len(pend_status)
    log.info("D1 %s: %s escritas previstas | %s", captured_date, previstas, contagens)
    return Resultado(captured_date, True, previstas, contagens)
