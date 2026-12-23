"""Pipeline de ranking: o ranking sobrevive a falha nas fichas, e falha nao passa por verde."""
import json

import httpx
import pytest

from jobs import collect_ranking as cr
from services.search import get_ranking, normalize_product


def _erro(status):
    req = httpx.Request("GET", "https://api.mercadolibre.com/x")
    return httpx.HTTPStatusError(str(status), request=req, response=httpx.Response(status, request=req))


class FakeClient:
    def __init__(self, rotas):
        self.rotas, self.chamadas = rotas, []

    def get(self, path, **params):
        self.chamadas.append(path)
        r = self.rotas.get(path, _erro(404))
        if isinstance(r, Exception):
            raise r
        return r

    def close(self):
        pass


def _ranking(*itens):
    return {"content": [{"id": i, "position": p, "type": t} for p, i, t in itens]}


H = "/highlights/MLB/category/"


@pytest.fixture
def rodar(monkeypatch):
    def _rodar(rotas, cats):
        client, gravados, counts = FakeClient(rotas), {}, {}
        monkeypatch.setattr(cr, "MLClient", lambda: client)
        monkeypatch.setattr(cr, "PAUSA_SEC", 0)
        monkeypatch.setattr(cr.category_names, "ensure", lambda *a: {})
        monkeypatch.setattr(cr.highlights_tracker, "record", lambda *a: {})
        monkeypatch.setattr(cr, "write_snapshot",
                            lambda rows, dataset, base_dir: gravados.setdefault(dataset, rows) and dataset)
        erro = None
        try:
            cr.run(cats, counts)
        except RuntimeError as e:
            erro = str(e)
        return client, gravados, counts, erro
    return _rodar


def test_ranking_guarda_posicao_e_todos_os_tipos():
    c = FakeClient({H + "C1": _ranking((1, "U1", "USER_PRODUCT"), (2, "I1", "ITEM"), (3, "P1", "PRODUCT"))})
    assert [(r["position"], r["entity_type"]) for r in get_ranking("C1", c)] == [
        (1, "USER_PRODUCT"), (2, "ITEM"), (3, "PRODUCT")]


def test_produto_repetido_e_buscado_uma_vez_e_so_product_tem_ficha(rodar):
    client, gravados, counts, erro = rodar({
        H + "C1": _ranking((1, "P1", "PRODUCT"), (2, "U1", "USER_PRODUCT")),
        H + "C2": _ranking((1, "P1", "PRODUCT")),
        "/products/P1": {"id": "P1", "name": "x"},
        "/products/P1/items": _erro(403),
    }, ["C1", "C2"])
    assert erro is None
    assert len(gravados["ranking"]) == 3 and len(gravados["products"]) == 1
    assert client.chamadas.count("/products/P1") == 1
    assert "/products/U1" not in client.chamadas
    assert counts["ofertas_http_status"] == 403


def test_falha_nas_fichas_preserva_ranking_e_falha_o_job(rodar):
    _, gravados, counts, erro = rodar({
        H + "C1": _ranking((1, "P1", "PRODUCT")), "/products/P1": _erro(403)}, ["C1"])
    assert "ranking" in gravados and "products" not in gravados
    assert "produtos falharam" in erro
    assert counts["rows"] == 1 and counts["products_falha"] == 1


def test_404_nao_e_falha_mas_403_e(rodar):
    base = {H + "C1": _ranking((1, "U1", "USER_PRODUCT"))}
    _, _, counts, erro = rodar(base, ["C1", "C2", "C3"])
    assert erro is None and counts["categories_sem_ranking"] == 2
    _, gravados, _, erro = rodar({**base, H + "C2": _erro(403)}, ["C1", "C2"])
    assert "categorias falharam" in erro and "ranking" in gravados


def test_ranking_vazio_falha_sem_gravar(rodar):
    _, gravados, _, erro = rodar({}, ["C1"])
    assert "0 linhas" in erro and not gravados


def test_normalize_product():
    r = normalize_product({
        "id": "P1", "name": "Luminária", "parent_id": "P0",
        "attributes": [{"id": "BRAND", "value_name": "Rezzet"}, {"id": "COLOR", "value_name": "Azul"}],
        "pictures": [{"url": "http://a"}, {"url": "http://b"}],
        "short_description": {"content": "desc"}}, 10)
    assert (r["brand"], r["model"], r["picture_url"], r["pictures_count"]) == ("Rezzet", None, "http://a", 2)
    assert json.loads(r["attributes_json"])["COLOR"] == "Azul"
    assert normalize_product({"id": "P2"}, 10)["picture_url"] is None
