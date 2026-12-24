"""Ranking, fichas de produto e buscas em alta do R2 para o D1 (tabelas da 0002_mercado).

Cada dia de cada dataset entra de uma vez ou nao entra: as escritas sao calculadas antes e,
se passarem do orcamento, o dia fica para a proxima execucao (como em d1_loader).
"""
from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone

import polars as pl

from storage.d1 import insert_statements, lit

log = logging.getLogger("mercado_loader")
DATASETS = ("ranking", "products", "trends")


@dataclass
class Resultado:
    carregado: bool
    escritas_previstas: int
    motivo: str = ""


def _col(df: pl.DataFrame, nome: str) -> pl.Series:
    return df[nome] if nome in df.columns else pl.Series(nome, [None] * len(df))


def _linhas(dataset: str, df: pl.DataFrame, dia: int, nomes: dict) -> tuple[list[str], int]:
    """Instrucoes SQL do dia e o maximo de linhas que elas escrevem."""
    if dataset == "ranking":
        chaves = {}
        for r in df.iter_rows(named=True):
            if r.get("position") is not None and r.get("entity_id"):
                chaves[(r["category_id"], dia, int(r["position"]))] = (str(r["entity_id"]), str(r["entity_type"]))
        rows = [(c, d, p, mid, tipo) for (c, d, p), (mid, tipo) in chaves.items()]
        cats = sorted({r[0] for r in rows})
        cat_rows = [(c, (nomes.get(c) or {}).get("name"), (nomes.get(c) or {}).get("path")) for c in cats]
        sql = insert_statements("ranking_daily", ["category_id", "captured_date", "position", "ml_id", "entity_type"], rows)
        sql += insert_statements(
            "category", ["category_id", "name", "path"], cat_rows,
            on_conflict="(category_id) DO UPDATE SET name = excluded.name, path = excluded.path "
                        "WHERE category.name IS NOT excluded.name OR category.path IS NOT excluded.path",
        )
        return sql, len(rows) + len(cat_rows)
    if dataset == "products":
        cols = ["catalog_product_id", "product_name", "brand", "model", "domain_id", "attributes_json", "picture_url", "pictures_count"]
        vistos, rows = set(), []
        for r in pl.DataFrame([_col(df, c) for c in cols]).iter_rows():
            if r[0] and r[0] not in vistos:
                vistos.add(r[0])
                rows.append((*r, dia))
        sql = insert_statements(
            "market_product",
            ["ml_product_id", "name", "brand", "model", "domain_id", "attributes_json", "picture_url", "pictures_count", "updated_date"],
            rows,
            on_conflict="(ml_product_id) DO UPDATE SET name = excluded.name, brand = excluded.brand, model = excluded.model, "
                        "domain_id = excluded.domain_id, attributes_json = excluded.attributes_json, picture_url = excluded.picture_url, "
                        "pictures_count = excluded.pictures_count, updated_date = excluded.updated_date "
                        "WHERE market_product.attributes_json IS NOT excluded.attributes_json OR market_product.name IS NOT excluded.name "
                        "OR market_product.pictures_count IS NOT excluded.pictures_count",
        )
        return sql, len(rows)
    if dataset == "trends":
        chaves = {}
        for r in df.iter_rows(named=True):
            if r.get("keyword") and r.get("rank") is not None:
                escopo = r["category_id"] if r.get("scope") == "category" and r.get("category_id") else "site"
                chaves[(escopo, dia, int(r["rank"]))] = str(r["keyword"])
        rows = [(e, d, k, kw) for (e, d, k), kw in chaves.items()]
        return insert_statements("trend_daily", ["scope_key", "captured_date", "rank", "keyword"], rows), len(rows)
    raise ValueError(f"dataset desconhecido: {dataset}")


def carregar_dia(db, dataset: str, df: pl.DataFrame, dia: int, source_key: str, nomes: dict | None = None,
                 orcamento: int | None = None) -> Resultado:
    sql, previstas = _linhas(dataset, df, dia, nomes or {})
    previstas += 1                                    # a linha de mercado_load
    if orcamento is not None and previstas > orcamento:
        return Resultado(False, previstas, f"precisa de {previstas} escritas, restam {orcamento}")
    for s in sql:
        db.execute(s)
    agora = datetime.now(timezone.utc).isoformat()
    db.execute(
        "INSERT INTO mercado_load (dataset, captured_date, source_key, linhas, loaded_at) VALUES "
        f"({lit(dataset)}, {dia}, {lit(source_key)}, {previstas - 1}, {lit(agora)}) "
        "ON CONFLICT (dataset, captured_date) DO UPDATE SET source_key = excluded.source_key, linhas = excluded.linhas, loaded_at = excluded.loaded_at"
    )
    log.info("mercado %s %s: %s escritas previstas", dataset, dia, previstas)
    return Resultado(True, previstas)
