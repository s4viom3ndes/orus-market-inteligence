import argparse
import json
import logging
import time
from pathlib import Path
from src.config import PROJECT_ROOT, WATCHLIST_SELLERS, WATCHLIST_CATEGORIES, USE_REMOTE_STORAGE
from services.ml_client import MLClient
from services.search import iter_highlights, get_product_safe, iter_product_items, normalize_offer
from services.enrichment import get_visits_for, get_reviews_summary, get_questions_count, get_seller_info
from services.job_status import track
from services import category_names
from services import highlights_tracker
from storage.parquet_writer import write_snapshot

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s | %(message)s",
)
log = logging.getLogger("collect_market")

DATA_DIR = PROJECT_ROOT / "data"
LEAVES_LOCAL = PROJECT_ROOT / "state_leaves.json"
LEAVES_KEY = "state/leaves.json"


def _is_404(exc: Exception) -> bool:
    """True se a excecao for um HTTP 404 (httpx.HTTPStatusError ou similar)."""
    resp = getattr(exc, "response", None)
    return getattr(resp, "status_code", None) == 404


def load_leaf_categories() -> list[str]:
    """Merge WATCHLIST_CATEGORIES (prioridade) + folhas descobertas do R2/local.

    Isso garante que as categorias especificas do cliente sao SEMPRE coletadas,
    mesmo que o walker com max_depth limitado nao chegue nelas.
    """
    cats: list[str] = list(WATCHLIST_CATEGORIES)

    if USE_REMOTE_STORAGE:
        from storage.r2 import download_bytes
        raw = download_bytes(LEAVES_KEY)
        if raw:
            data = json.loads(raw)
            cats.extend(l["id"] for l in data.get("leaves", []))
            log.info("carreguei %s folhas do R2", len(data.get("leaves", [])))
    elif LEAVES_LOCAL.exists():
        data = json.loads(LEAVES_LOCAL.read_text(encoding="utf-8"))
        cats.extend(l["id"] for l in data.get("leaves", []))
        log.info("carreguei %s folhas do arquivo local", len(data.get("leaves", [])))
    else:
        log.warning("nenhum arquivo de folhas encontrado, so usando WATCHLIST_CATEGORIES")

    deduped = list(dict.fromkeys(cats))
    log.info("total categorias efetivas: %s (%s da watchlist + %s outras)",
             len(deduped), len(WATCHLIST_CATEGORIES), len(deduped) - len(WATCHLIST_CATEGORIES))
    return deduped


def run(categories: list[str], dataset: str, enrich: bool = True, max_per_cat: int | None = None) -> dict:
    watch = set(WATCHLIST_SELLERS)
    log.info("coleta: %s categorias | watchlist=%s | enrich=%s", len(categories), watch, enrich)
    captured_at = int(time.time())

    rows = []
    watched_hits = 0
    cats_ok = 0
    cats_sem_ranking: list[str] = []
    cats_com_ranking: list[str] = []
    client = MLClient()
    seller_cache: dict[int, dict] = {}

    try:
        category_names.ensure(categories, client)
    except Exception as e:
        log.warning("category_names.ensure falhou: %s", e)

    try:
        for ci, cat_id in enumerate(categories, 1):
            try:
                destaques = list(iter_highlights(cat_id, client=client))
            except Exception as e:
                # 404 aqui e resposta esperada: o ML nao monta ranking de bestseller
                # pra toda folha (buckets "Outros", nicho, sazonal fora de temporada).
                # Nao e anomalia - so vira ruido e esconde 403/429/5xx de verdade.
                if _is_404(e):
                    cats_sem_ranking.append(cat_id)
                    log.debug("[%s/%s cat=%s] sem highlights (404)", ci, len(categories), cat_id)
                else:
                    log.warning("[%s/%s cat=%s] highlights falhou: %s", ci, len(categories), cat_id, e)
                continue

            if max_per_cat:
                destaques = destaques[:max_per_cat]

            if not destaques:
                continue

            n_proprios = sum(1 for d in destaques if d["type"] == "USER_PRODUCT")
            log.info("[%s/%s] cat=%s -> %s produtos (%s anuncio proprio)",
                     ci, len(categories), cat_id, len(destaques), n_proprios)
            cats_ok += 1
            cats_com_ranking.append(cat_id)

            cat_offers: list[tuple[dict, dict, str]] = []
            for d in destaques:
                pid, ptype = d["id"], d["type"]
                try:
                    product = get_product_safe(pid, ptype, client)
                    offers = list(iter_product_items(pid, client))
                except Exception as e:
                    log.debug("falha em %s: %s", pid, e)
                    continue
                for offer in offers:
                    cat_offers.append((product, offer, ptype))

            visits_map = {}
            if enrich and cat_offers:
                winner_item_ids = [o["item_id"] for _, o, _ in cat_offers
                                   if o.get("_rank") == 0 and o.get("item_id")]
                visits_map = get_visits_for(winner_item_ids, client)

            reviews_cache: dict[str, dict] = {}
            questions_cache: dict[str, int | None] = {}

            for product, offer, ptype in cat_offers:
                iid = offer.get("item_id")
                pid_key = product.get("id")
                sid = offer.get("seller_id")

                reviews = None
                questions = None
                if enrich and pid_key:
                    if pid_key not in reviews_cache:
                        reviews_cache[pid_key] = get_reviews_summary(iid, client)
                        questions_cache[pid_key] = get_questions_count(iid, client)
                    reviews = reviews_cache[pid_key]
                    questions = questions_cache[pid_key]

                sinfo = None
                if enrich and sid is not None:
                    if sid not in seller_cache:
                        seller_cache[sid] = get_seller_info(sid, client)
                    sinfo = seller_cache[sid]

                row = normalize_offer(
                    product, offer, captured_at,
                    watchlist_sellers=watch, category_id=cat_id,
                    visits_30d=visits_map.get(iid),
                    reviews_count=(reviews or {}).get("count"),
                    reviews_avg=(reviews or {}).get("avg_rating"),
                    questions_count=questions,
                    product_type=ptype,
                    seller_info=sinfo,
                )
                rows.append(row)
                if row["is_watched_seller"]:
                    watched_hits += 1
    finally:
        client.close()

    if cats_sem_ranking:
        log.info("%s/%s categorias com highlights (%s sem ranking no ML)",
                 cats_ok, len(categories), len(cats_sem_ranking))
        log.debug("sem ranking: %s", ", ".join(cats_sem_ranking))

    rastreio = highlights_tracker.record(cats_sem_ranking, cats_com_ranking)

    log.info("coleta concluida: %s linhas | %s da watchlist", len(rows), watched_hits)

    counts = {
        "categories_ok": cats_ok,
        "categories_sem_ranking": len(cats_sem_ranking),
        "categories_recuperadas": len(rastreio.get("recovered", [])),
        "rows": len(rows),
        "watched_hits": watched_hits,
        "unique_products": len({r["catalog_product_id"] for r in rows}),
        "rows_anuncio_proprio": sum(1 for r in rows if r["product_type"] == "USER_PRODUCT"),
        "unique_sellers": len({r["seller_id"] for r in rows}),
        "sellers_enriched": sum(1 for v in seller_cache.values() if v.get("nickname")),
    }

    if rows:
        out = write_snapshot(rows, dataset=dataset, base_dir=DATA_DIR)
        log.info("arquivo: %s", out)
        counts["output"] = out

    return counts


def main():
    p = argparse.ArgumentParser(description="Coleta bestsellers do ML + ofertas + enrichment consumidor")
    p.add_argument("--categories", nargs="+", help="IDs de categorias (default: folhas descobertas)")
    p.add_argument("--dataset", default="market_offers")
    p.add_argument("--no-enrich", action="store_true", help="pula visits/reviews/questions")
    p.add_argument("--max-per-cat", type=int, help="limita N produtos por categoria")
    args = p.parse_args()

    cats = args.categories or load_leaf_categories()
    with track("collect_market") as job:
        job["counts"] = run(categories=cats, dataset=args.dataset,
                            enrich=not args.no_enrich, max_per_cat=args.max_per_cat)
        # Zero linhas nao e sucesso. Em 06/12/2026 o /products/{id}/items passou
        # a dar 403 do PolicyAgent em toda chamada e o job saia verde sem gravar
        # snapshot - um buraco na serie que so apareceria olhando o R2.
        if job["counts"]["rows"] == 0:
            raise RuntimeError("coleta terminou com 0 linhas; nenhum snapshot gravado")


if __name__ == "__main__":
    main()
