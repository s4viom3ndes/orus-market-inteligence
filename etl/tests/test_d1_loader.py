import polars as pl
import pytest

from services.d1_loader import carregar
from storage.d1 import LocalD1, _split, apply_migrations, insert_statements, lit


def _oferta(prod, item, rank, price, cat="MLB1", seller=10, rep="5_green", power="gold", **kw):
    base = {
        "captured_at": 1, "category_id": cat, "catalog_product_id": prod, "product_type": "PRODUCT",
        "product_name": f"Produto {prod}", "domain_id": "MLB-X", "family_name": None, "brand": "B",
        "model": None, "line": None, "rank": rank, "is_buy_box_winner": rank == 0,
        "item_id": f"MLB{item}", "seller_id": seller, "official_store_id": None, "price": price,
        "original_price": None, "currency_id": "BRL", "condition": "new",
        "listing_type_id": "gold_special", "shipping_free": True, "shipping_mode": "me2",
        "shipping_logistic_type": "fulfillment", "shipping_cost": 0.0, "state": "SP", "city": "SP",
        "warranty": None, "questions_count": 3, "seller_nickname": f"S{seller}",
        "seller_reputation_level": rep, "seller_power_status": power, "seller_tx_total": 100,
    }
    base.update(kw)
    return base


@pytest.fixture
def db():
    d = LocalD1(":memory:")
    apply_migrations(d)
    return d


def _carrega(db, linhas, dia=20260101, orcamento=None):
    return carregar(db, pl.DataFrame(linhas), dia, f"market_offers/date={dia}/s.parquet", 1, {}, orcamento)


def _um(db, sql):
    return list(db.execute(sql)[0].values())[0]


def test_produto_em_duas_categorias_nao_duplica_oferta(db):
    linhas = [_oferta("MLB1", 101, 0, 10.0, cat="MLB1"), _oferta("MLB1", 102, 1, 11.0, cat="MLB1"),
              _oferta("MLB1", 101, 0, 10.0, cat="MLB2"), _oferta("MLB1", 102, 1, 11.0, cat="MLB2")]
    _carrega(db, linhas)
    assert _um(db, "SELECT count(*) FROM offer_daily") == 2
    assert _um(db, "SELECT count(*) FROM product_category_daily") == 2
    assert _um(db, "SELECT n_offers FROM product_daily") == 2


def test_preco_em_centavos_e_vencedor(db):
    _carrega(db, [_oferta("MLB1", 101, 1, 19.99, seller=11), _oferta("MLB1", 102, 0, 18.14)])
    r = db.execute("SELECT winner_item_num, winner_price_cents, min_price_cents FROM product_daily")[0]
    assert r == {"winner_item_num": 102, "winner_price_cents": 1814, "min_price_cents": 1814}


def test_outlier_fica_na_fato_mas_fora_do_agregado(db):
    linhas = [_oferta("MLB1", 100 + i, i, 27.0 + i, seller=10 + i) for i in range(3)]
    linhas.append(_oferta("MLB1", 200, 3, 399_900_000.0, seller=99))
    _carrega(db, linhas)
    assert _um(db, "SELECT count(*) FROM offer_daily") == 4
    r = db.execute("SELECT n_offers_outlier, max_price_cents FROM product_daily")[0]
    assert r == {"n_offers_outlier": 1, "max_price_cents": 2900}


def test_orcamento_insuficiente_nao_escreve_nada(db):
    r = _carrega(db, [_oferta("MLB1", 101, 0, 10.0)], orcamento=3)
    assert not r.carregado and r.escritas_previstas > 3
    assert _um(db, "SELECT count(*) FROM product") == 0
    assert _um(db, "SELECT count(*) FROM load_run") == 0


def test_previsao_bate_com_o_escrito(db):
    antes = db.rows_written
    r = _carrega(db, [_oferta("MLB1", 101, 0, 10.0), _oferta("MLB2", 102, 0, 5.0, seller=11)])
    # o SQLite local nao conta a escrita do indice UNIQUE; o D1 conta
    indices = _um(db, "SELECT count(*) FROM product") + _um(db, "SELECT count(*) FROM enum_value")
    assert r.escritas_previstas == db.rows_written - antes + indices


def test_recarga_do_mesmo_dia_nao_duplica(db):
    linhas = [_oferta("MLB1", 101, 0, 10.0)]
    _carrega(db, linhas)
    _carrega(db, linhas)
    assert _um(db, "SELECT count(*) FROM offer_daily") == 1
    assert _um(db, "SELECT count(*) FROM product") == 1


def test_dimensoes_reaproveitadas_no_dia_seguinte(db):
    _carrega(db, [_oferta("MLB1", 101, 0, 10.0)], dia=20260101)
    r = _carrega(db, [_oferta("MLB1", 101, 0, 9.0)], dia=20260102)
    assert r.contagens["produtos_novos"] == 0 and r.contagens["itens_novos"] == 0
    assert _um(db, "SELECT count(*) FROM offer_daily") == 2


def test_scd2_ignora_reputacao_nula(db):
    _carrega(db, [_oferta("MLB1", 101, 0, 10.0, rep="5_green", power="gold")], dia=20260101)
    _carrega(db, [_oferta("MLB1", 101, 0, 10.0, rep=None, power=None)], dia=20260102)
    _carrega(db, [_oferta("MLB1", 101, 0, 10.0, rep="5_green", power="gold")], dia=20260103)
    assert _um(db, "SELECT count(*) FROM seller_status") == 1


def test_scd2_registra_perda_de_power_status(db):
    _carrega(db, [_oferta("MLB1", 101, 0, 10.0, power="gold")], dia=20260101)
    _carrega(db, [_oferta("MLB1", 101, 0, 10.0, power=None)], dia=20260102)
    assert [r["valid_from"] for r in db.execute(
        "SELECT valid_from FROM seller_status ORDER BY valid_from")] == [20260101, 20260102]


def test_snapshot_antigo_sem_colunas_de_seller(db):
    linhas = [_oferta("MLB1", 101, 0, 10.0)]
    df = pl.DataFrame(linhas).drop("seller_reputation_level", "seller_power_status", "seller_tx_total")
    carregar(db, df, 20260101, "k", 1, {})
    assert _um(db, "SELECT count(*) FROM seller_status") == 0
    assert _um(db, "SELECT count(*) FROM offer_daily") == 1


def test_lit_escapa_aspas_e_nulos():
    assert lit("D'Avila") == "'D''Avila'"
    assert lit(None) == "NULL" and lit(float("nan")) == "NULL"
    assert lit(True) == "1" and lit(3) == "3"


def test_split_respeita_comentario_e_string():
    sql = "-- comentario; com ponto e virgula e d'aspas\nSELECT 'a;b';\nSELECT 2; -- fim;"
    assert _split(sql) == ["SELECT 'a;b'", "SELECT 2"]


def test_insert_statements_respeita_teto():
    stmts = insert_statements("t", ["a"], [(i,) for i in range(5000)], max_bytes=1000)
    assert len(stmts) > 1 and all(len(s) <= 1000 for s in stmts)


def test_seller_sem_nickname_ganha_nome_depois(db):
    df = pl.DataFrame([_oferta("MLB1", 101, 0, 10.0)]).drop("seller_nickname")
    carregar(db, df, 20260101, "k", 1, {})
    r = _carrega(db, [_oferta("MLB1", 101, 0, 10.0)], dia=20260102)
    assert r.contagens["sellers_nomeados"] == 1
    assert _um(db, "SELECT nickname FROM seller") == "S10"
    r = _carrega(db, [_oferta("MLB1", 101, 0, 10.0)], dia=20260103)
    assert r.contagens["sellers_nomeados"] == 0
