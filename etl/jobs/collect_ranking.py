"""Coleta o ranking de mais vendidos e a ficha dos produtos, sem ofertas.

Existe porque /products/{id}/items responde 403 (PolicyAgent) desde 23/11/2026 e
o collect_market, que depende dele, ficou em standby. Ranking nao se recupera
depois: dia sem coleta e buraco na serie.

Dois datasets no R2:
  ranking   1 linha = categoria x posicao, com todos os tipos de destaque
  products  1 linha = produto de catalogo unico no dia

O ranking e gravado antes de buscar as fichas: se /products/{id} cair, o dia do
ranking ja esta salvo e so o job fica vermelho.

    python -m jobs.collect_ranking
    python -m jobs.collect_ranking --categories MLB1586 MLB193807
"""
import argparse
import logging
import time

from jobs.collect_market import load_leaf_categories
from services import category_names, highlights_tracker
from services.job_status import track
from services.ml_client import MLClient
from services.search import get_product, get_ranking, normalize_product
from src.config import PROJECT_ROOT
from storage.parquet_writer import write_snapshot

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s | %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("collect_ranking")

DATA_DIR = PROJECT_ROOT / "data"
PAUSA_SEC = 0.05
# Acima disso o dia esta incompleto demais para passar por verde.
MAX_TAXA_FALHA = 0.2


def _status(exc: Exception) -> int | None:
    return getattr(getattr(exc, "response", None), "status_code", None)


def coletar_ranking(categories: list[str], client, captured_at: int) -> tuple[list[dict], dict]:
    rows: list[dict] = []
    com, sem, falhas = [], [], 0
    for cat_id in categories:
        try:
            destaques = get_ranking(cat_id, client)
        except Exception as e:
            # 404 = o ML nao monta ranking para a folha; esperado, nao e falha.
            if _status(e) == 404:
                sem.append(cat_id)
            else:
                falhas += 1
                log.warning("cat=%s highlights falhou: %s", cat_id, e)
            continue
        finally:
            time.sleep(PAUSA_SEC)
        if destaques:
            com.append(cat_id)
        rows.extend({"captured_at": captured_at, "category_id": cat_id, **d} for d in destaques)
    return rows, {"com": com, "sem": sem, "falhas": falhas}


def coletar_produtos(product_ids: list[str], client, captured_at: int) -> tuple[list[dict], int]:
    rows: list[dict] = []
    falhas = 0
    for i, pid in enumerate(product_ids, 1):
        try:
            rows.append(normalize_product(get_product(pid, client), captured_at))
        except Exception as e:
            falhas += 1
            log.debug("produto %s falhou: %s", pid, e)
        if i % 250 == 0:
            log.info("produtos: %s/%s (%s falhas)", i, len(product_ids), falhas)
        time.sleep(PAUSA_SEC)
    return rows, falhas


def sondar_ofertas(product_id: str, client) -> int | None:
    """Uma chamada por dia a /items, so para saber quando o bloqueio cair."""
    try:
        client.get(f"/products/{product_id}/items", limit=1)
    except Exception as e:
        return _status(e)
    log.warning("/products/{id}/items voltou a responder 200: da para religar o collect-market")
    return 200


def run(categories: list[str], counts: dict) -> None:
    """Preenche `counts` ao longo do caminho, para o status sobreviver a uma falha."""
    captured_at = int(time.time())
    client = MLClient()
    try:
        try:
            category_names.ensure(categories, client)
        except Exception as e:
            log.warning("category_names.ensure falhou: %s", e)

        ranking, cats = coletar_ranking(categories, client, captured_at)
        counts.update(
            categories_ok=len(cats["com"]),
            categories_sem_ranking=len(cats["sem"]),
            categories_falha=cats["falhas"],
            rows=len(ranking),
        )
        if not ranking:
            raise RuntimeError("ranking terminou com 0 linhas; nenhum snapshot gravado")
        counts["output"] = write_snapshot(ranking, dataset="ranking", base_dir=DATA_DIR)
        highlights_tracker.record(cats["sem"], cats["com"])

        # So PRODUCT tem ficha: /products/{id} da 403 para USER_PRODUCT e ITEM.
        ids = list(dict.fromkeys(r["entity_id"] for r in ranking if r["entity_type"] == "PRODUCT"))
        produtos, falhas = coletar_produtos(ids, client, captured_at)
        counts.update(products=len(produtos), products_falha=falhas)
        if produtos:
            counts["output_products"] = write_snapshot(produtos, dataset="products", base_dir=DATA_DIR)
        if ids:
            counts["ofertas_http_status"] = sondar_ofertas(ids[0], client)
    finally:
        client.close()

    if cats["falhas"] > len(categories) * MAX_TAXA_FALHA:
        raise RuntimeError(f"{cats['falhas']} de {len(categories)} categorias falharam; ranking parcial gravado")
    if falhas > len(ids) * MAX_TAXA_FALHA:
        raise RuntimeError(f"{falhas} de {len(ids)} produtos falharam; ranking gravado, fichas parciais")


def main():
    p = argparse.ArgumentParser(description="Ranking de mais vendidos + ficha dos produtos -> R2")
    p.add_argument("--categories", nargs="+", help="IDs de categorias (default: watchlist + folhas)")
    args = p.parse_args()

    with track("collect_ranking") as job:
        run(args.categories or load_leaf_categories(), job["counts"])


if __name__ == "__main__":
    main()
