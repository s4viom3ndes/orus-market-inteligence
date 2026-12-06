"""Cliente do Cloudflare D1, com um backend SQLite local de mesma interface.

Remoto usa a API REST (`/d1/database/{id}/query`), nao um Worker: o loader roda
no GitHub Actions e so precisa de um token com permissao D1:Edit. Local usa o
sqlite3 da stdlib - o D1 e SQLite, entao a mesma migration e o mesmo SQL rodam
nos dois, e e assim que os testes e a medicao de tamanho funcionam.

`execute()` devolve as linhas da ultima instrucao e soma `rows_written`, porque
no plano gratuito passar de 100 mil escritas/dia faz a query falhar ate 00:00 UTC.

Env (CLOUDFLARE_API_TOKEN / CLOUDFLARE_ACCOUNT_ID tambem sao aceitos):
  D1_API_TOKEN     token com D1:Edit
  D1_ACCOUNT_ID    opcional; sem ele sai do subdominio do R2_ENDPOINT
  D1_DATABASE_ID   uuid do banco
  D1_LOCAL_PATH    se definido, usa SQLite local nesse arquivo
"""
from __future__ import annotations

import os
import re
import sqlite3
from pathlib import Path

import httpx

API = "https://api.cloudflare.com/client/v4"
MIGRATIONS_DIR = Path(__file__).resolve().parent.parent / "d1" / "migrations"


class D1Error(RuntimeError):
    pass


class LocalD1:
    def __init__(self, path: str | Path = ":memory:"):
        self.conn = sqlite3.connect(str(path))
        self.conn.execute("PRAGMA foreign_keys = ON")   # D1 aplica FK por padrao
        self.rows_written = 0

    def execute(self, sql: str) -> list[dict]:
        antes = self.conn.total_changes
        cur = self.conn.cursor()
        rows: list[dict] = []
        for stmt in _split(sql):
            cur.execute(stmt)
            if cur.description:
                cols = [d[0] for d in cur.description]
                rows = [dict(zip(cols, r)) for r in cur.fetchall()]
        self.conn.commit()
        self.rows_written += self.conn.total_changes - antes
        return rows


class RemoteD1:
    def __init__(self, account_id: str, database_id: str, token: str, timeout: float = 60):
        self.url = f"{API}/accounts/{account_id}/d1/database/{database_id}/query"
        self.http = httpx.Client(timeout=timeout, headers={"Authorization": f"Bearer {token}"})
        self.rows_written = 0
        self.rows_read = 0

    def execute(self, sql: str) -> list[dict]:
        r = self.http.post(self.url, json={"sql": ";\n".join(_split(sql))})
        body = r.json() if r.headers.get("content-type", "").startswith("application/json") else {}
        if r.status_code != 200 or not body.get("success"):
            raise D1Error(f"D1 {r.status_code}: {body.get('errors') or r.text[:300]}")
        resultados = body.get("result") or []
        for res in resultados:
            meta = res.get("meta") or {}
            self.rows_written += meta.get("rows_written") or 0
            self.rows_read += meta.get("rows_read") or 0
        return (resultados[-1].get("results") or []) if resultados else []


def account_id_from_env() -> str:
    acc = (os.getenv("D1_ACCOUNT_ID") or os.getenv("CLOUDFLARE_ACCOUNT_ID") or "").strip()
    if acc:
        return acc
    m = re.match(r"https://([0-9a-f]{32})\.", os.getenv("R2_ENDPOINT", ""))
    if not m:
        raise D1Error("sem D1_ACCOUNT_ID e R2_ENDPOINT nao tem o account id")
    return m.group(1)


def get_d1():
    local = os.getenv("D1_LOCAL_PATH")
    if local:
        return LocalD1(local)
    token = (os.getenv("D1_API_TOKEN") or os.getenv("CLOUDFLARE_API_TOKEN") or "").strip()
    db = (os.getenv("D1_DATABASE_ID") or "").strip()
    if not (token and db):
        raise D1Error("defina D1_API_TOKEN e D1_DATABASE_ID (ou D1_LOCAL_PATH)")
    return RemoteD1(account_id_from_env(), db, token)


def apply_migrations(db) -> list[str]:
    """Aplica as migrations ainda nao aplicadas, em ordem. Usa a mesma tabela
    que o `wrangler d1 migrations apply` usa, entao os dois caminhos convivem."""
    db.execute("CREATE TABLE IF NOT EXISTS d1_migrations ("
               "id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT UNIQUE, "
               "applied_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP NOT NULL)")
    feitas = {r["name"] for r in db.execute("SELECT name FROM d1_migrations")}
    aplicadas = []
    for f in sorted(MIGRATIONS_DIR.glob("*.sql")):
        if f.name in feitas:
            continue
        db.execute(f.read_text(encoding="utf-8"))
        db.execute(f"INSERT INTO d1_migrations (name) VALUES ({lit(f.name)})")
        aplicadas.append(f.name)
    return aplicadas


# --- SQL literal -----------------------------------------------------------
# A API do D1 aceita no maximo 100 parametros por instrucao, o que daria ~8
# ofertas por chamada. Com literais cabem ~1.000 por instrucao (teto de 100 KB).
# Os valores vem do nosso proprio Parquet; texto passa por lit(), que dobra aspas.

def lit(v) -> str:
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "1" if v else "0"
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        if v != v:                      # NaN
            return "NULL"
        return repr(v)
    s = str(v).replace("\x00", "").replace("'", "''")
    return f"'{s}'"


def insert_statements(table: str, cols: list[str], rows: list[tuple],
                      on_conflict: str = "DO NOTHING", max_bytes: int = 90_000) -> list[str]:
    """INSERTs multi-linha, cada um abaixo do teto de tamanho de instrucao."""
    head = f"INSERT INTO {table} ({', '.join(cols)}) VALUES "
    tail = f" ON CONFLICT {on_conflict}" if on_conflict else ""
    out, buf, size = [], [], len(head) + len(tail)
    for row in rows:
        v = "(" + ", ".join(lit(x) for x in row) + ")"
        if buf and size + len(v) + 2 > max_bytes:
            out.append(head + ", ".join(buf) + tail)
            buf, size = [], len(head) + len(tail)
        buf.append(v)
        size += len(v) + 2
    if buf:
        out.append(head + ", ".join(buf) + tail)
    return out


def _split(sql: str) -> list[str]:
    """Separa instrucoes por ';' fora de string literal (o sqlite3 local executa
    uma por vez; a API do D1 aceita o bloco inteiro)."""
    out, buf, i, n = [], [], 0, len(sql)
    while i < n:
        ch = sql[i]
        if ch == "-" and sql.startswith("--", i):         # comentario ate o fim da linha
            fim = sql.find("\n", i)
            i = n if fim == -1 else fim
            continue
        if ch == "'":                                     # string; '' e aspa escapada
            fim = i + 1
            while fim < n:
                if sql[fim] == "'":
                    if sql.startswith("''", fim):
                        fim += 2
                        continue
                    break
                fim += 1
            buf.append(sql[i:fim + 1])
            i = fim + 1
            continue
        if ch == ";":
            stmt = "".join(buf).strip()
            if stmt:
                out.append(stmt)
            buf = []
        else:
            buf.append(ch)
        i += 1
    stmt = "".join(buf).strip()
    if stmt:
        out.append(stmt)
    return out
