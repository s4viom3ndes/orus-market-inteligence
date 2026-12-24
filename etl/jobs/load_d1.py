"""Carrega os snapshots de market_offers do R2 no D1, em ordem cronologica, e depois o
mercado para a aplicacao (ranking, fichas e buscas em alta; ver services/mercado_loader.py).

Roda depois do collect-market. Cada execucao carrega o dia mais antigo ainda
nao carregado, depois o seguinte, ate acabar o que falta ou o orcamento de
escrita do dia. Com ~25 mil escritas por dia de coleta, um orcamento de 90 mil
carrega uns 3-4 dias por execucao: o historico de 08/2026 em diante entra em
cerca de duas semanas sem passar da cota gratuita (100 mil/dia, e desde
01/09/2026 a query falha ao estourar).

A ordem e estritamente cronologica porque a reputacao de seller e SCD tipo 2:
carregar um dia novo antes do backfill terminar gravaria a historia fora de ordem.

Quando ha mais de um snapshot no mesmo dia (rerun manual, coleta parcial com
--categories), fica o maior - a coleta completa e sempre a maior.

    python -m jobs.load_d1 --orcamento 90000
    python -m jobs.load_d1 --local ../data/d1_local.sqlite --max-dias 3
    python -m jobs.load_d1 --migrar-apenas
"""
import argparse
import io
import json
import logging
import os
import re

import polars as pl

from services.d1_loader import carregar
from services.mercado_loader import DATASETS, carregar_dia
from services.job_status import track
from src.config import R2_BUCKET
from storage.d1 import apply_migrations, get_d1

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s | %(message)s")
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("load_d1")

PREFIXO = "market_offers/"
COTA_DIARIA = 100_000


def snapshots_por_dia(prefixo: str = PREFIXO) -> dict[int, dict]:
    """{yyyymmdd: objeto do R2} escolhendo o maior snapshot de cada dia."""
    from storage.r2 import get_client
    pag = get_client().get_paginator("list_objects_v2")
    escolhido: dict[int, dict] = {}
    for page in pag.paginate(Bucket=R2_BUCKET, Prefix=prefixo):
        for o in page.get("Contents", []):
            m = re.search(r"date=(\d{4})-(\d{2})-(\d{2})/snapshot-(\d+)\.parquet$", o["Key"])
            if not m:
                continue
            dia = int(m.group(1) + m.group(2) + m.group(3))
            if dia not in escolhido or o["Size"] > escolhido[dia]["Size"]:
                escolhido[dia] = {**o, "captured_at": int(m.group(4))}
    return escolhido


def main():
    p = argparse.ArgumentParser(description="R2 market_offers -> Cloudflare D1")
    p.add_argument("--orcamento", type=int, default=90_000,
                   help=f"maximo de linhas escritas nesta execucao (cota gratuita: {COTA_DIARIA}/dia)")
    p.add_argument("--max-dias", type=int, help="carrega no maximo N dias")
    p.add_argument("--local", help="usa SQLite local nesse caminho em vez do D1")
    p.add_argument("--migrar-apenas", action="store_true", help="aplica migrations e sai")
    args = p.parse_args()
    if args.local:
        os.environ["D1_LOCAL_PATH"] = args.local

    with track("load_d1") as job:
        db = get_d1()
        aplicadas = apply_migrations(db)
        if aplicadas:
            log.info("migrations aplicadas: %s", aplicadas)
        if args.migrar_apenas:
            job["counts"] = {"migrations": len(aplicadas)}
            return

        from storage.r2 import download_bytes
        nomes = json.loads(download_bytes("state/category_names.json") or b"{}")
        feitos = {r["captured_date"] for r in db.execute("SELECT captured_date FROM load_run")}
        disponiveis = snapshots_por_dia()
        pendentes = sorted(d for d in disponiveis if d not in feitos)
        if feitos and pendentes and pendentes[0] < max(feitos):
            # dia que chegou atrasado no R2: nao quebra nada alem da ordem do SCD2
            log.warning("dias anteriores ao ultimo carregado: %s", [d for d in pendentes if d < max(feitos)])
        log.info("%s dias no R2, %s carregados, %s pendentes", len(disponiveis), len(feitos), len(pendentes))

        restante, carregados, previstas_total = args.orcamento, [], 0
        for dia in pendentes[: args.max_dias]:
            obj = disponiveis[dia]
            df = pl.read_parquet(io.BytesIO(download_bytes(obj["Key"])))
            r = carregar(db, df, dia, obj["Key"], obj["captured_at"], nomes, orcamento=restante)
            if not r.carregado:
                log.info("parando em %s: %s", dia, r.motivo)
                break
            restante -= r.escritas_previstas
            previstas_total += r.escritas_previstas
            carregados.append(dia)

        # Segunda fase: mercado para a aplicacao (ranking, fichas, buscas em alta), com o que
        # sobrou do orcamento. Cada dataset vai do dia mais antigo pendente para o mais novo.
        mercado: dict[str, int] = {}
        feitos_m = {(r["dataset"], r["captured_date"]) for r in db.execute("SELECT dataset, captured_date FROM mercado_load")}
        for dataset in DATASETS:
            disp = snapshots_por_dia(f"{dataset}/")
            for dia in sorted(d for d in disp if (dataset, d) not in feitos_m):
                obj = disp[dia]
                df = pl.read_parquet(io.BytesIO(download_bytes(obj["Key"])))
                r = carregar_dia(db, dataset, df, dia, obj["Key"], nomes, orcamento=restante)
                if not r.carregado:
                    log.info("mercado %s parando em %s: %s", dataset, dia, r.motivo)
                    break
                restante -= r.escritas_previstas
                previstas_total += r.escritas_previstas
                mercado[dataset] = mercado.get(dataset, 0) + 1

        job["counts"] = {
            "mercado_dias": mercado,
            "dias_carregados": len(carregados),
            "dias_pendentes": len(pendentes) - len(carregados),
            "escritas_previstas": previstas_total,
            "escritas_medidas": db.rows_written,
            "ultimo_dia": carregados[-1] if carregados else None,
        }
        log.info("fim: %s", job["counts"])


if __name__ == "__main__":
    main()
