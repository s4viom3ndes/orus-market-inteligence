import polars as pl
import pytest

from services.mercado_loader import carregar_dia
from storage.d1 import LocalD1, apply_migrations


@pytest.fixture
def db():
    d = LocalD1(":memory:")
    apply_migrations(d)
    return d


def test_ranking_grava_posicoes_e_nome_da_categoria(db):
    df = pl.DataFrame({"captured_at": [1, 1], "category_id": ["MLB1", "MLB1"], "position": [1, 2],
                       "entity_id": ["MLB10", "MLB20"], "entity_type": ["PRODUCT", "ITEM"]})
    r = carregar_dia(db, "ranking", df, 20261224, "ranking/x", {"MLB1": {"name": "Luminárias", "path": "Casa > Luz"}})
    assert r.carregado
    assert db.execute("SELECT position, ml_id FROM ranking_daily ORDER BY position") == [
        {"position": 1, "ml_id": "MLB10"}, {"position": 2, "ml_id": "MLB20"}]
    assert db.execute("SELECT name FROM category WHERE category_id = 'MLB1'") == [{"name": "Luminárias"}]
    assert db.execute("SELECT linhas FROM mercado_load") == [{"linhas": 3}]


def test_orcamento_curto_deixa_o_dia_para_depois(db):
    df = pl.DataFrame({"captured_at": [1], "scope": ["site"], "category_id": [None], "rank": [0], "keyword": ["luminária"]},
                      schema_overrides={"category_id": pl.Utf8})
    r = carregar_dia(db, "trends", df, 20261224, "trends/x", orcamento=1)
    assert not r.carregado
    assert db.execute("SELECT COUNT(*) AS n FROM trend_daily") == [{"n": 0}]
    assert carregar_dia(db, "trends", df, 20261224, "trends/x").carregado
    assert db.execute("SELECT scope_key, keyword FROM trend_daily") == [{"scope_key": "site", "keyword": "luminária"}]


def test_ficha_igual_nao_reescreve(db):
    df = pl.DataFrame({"catalog_product_id": ["MLB10"], "product_name": ["Luminária"], "brand": ["Luma"], "model": [None],
                       "domain_id": ["MLB-LAMPS"], "attributes_json": ['{"VOLTAGE": "Bivolt"}'], "picture_url": [None],
                       "pictures_count": [7]}, schema_overrides={"model": pl.Utf8, "picture_url": pl.Utf8})
    carregar_dia(db, "products", df, 20261223, "products/a")
    carregar_dia(db, "products", df, 20261224, "products/b")
    assert db.execute("SELECT updated_date FROM market_product") == [{"updated_date": 20261223}]
