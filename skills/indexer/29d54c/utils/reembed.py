#!/usr/bin/env python3
"""Re-embed-uarea indexului local cu bge-m3 prin shim (studio).

Copia locală (copy_mail_slice.py) aduce vectorii calculați pe server; dacă
aceștia nu sunt din același spațiu ca side-ul de interogare (bge-m3 din
studio), căutarea degradează. Acest script recalculează vectorii la față:
ia conținutul fiecărei părți, îl trimite în loturi prin shim
(/v1/embeddings → studio, bge-m3, 1024 dim) și face UPDATE în
rag.chunk_embeddings.embedding. HNSW-ul se menține singur; la final, ANALYZE.

Loturile mari contează: 2048/parte e ritmul dovedit al routerului (~120
părți/s); --concurrency 2 trimite două loturi în paralel (studio-ul le
primește). Fără index HNSW pe embedding, UPDATE-urile sunt ieftine — dacă
indexul există, șterge-l înainte și repornește-l la final.

Reluabil: progresul în state/reembed-<mailbox>.json (ultimul id + numărător);
--fresh începe de la capăt. Rulat fără parolă de server (datele sunt locale,
embeddings prin shim) — poate fi rulat și de un power task.

Rulare:
    ~/Projects/mail-rag-local/.venv/bin/python reembed.py [--mailbox 3]
        [--batch 2048] [--concurrency 2] [--fresh]

Verificare după: spot_check.py (cosinus ~1.0) + search.py cu întrebări reale.
"""
from __future__ import annotations

import argparse
import json
import os
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import psycopg

DSN = os.environ.get(
    "MAIL_RAG_DSN", "host=127.0.0.1 port=5432 dbname=mail_rag user=adrianparadovschi"
)
SHIM = os.environ.get("MAILRAG_SHIM", "http://127.0.0.1:8181").rstrip("/")
MODEL = os.environ.get("EMBED_MODEL", "bge-m3")
STATE_DIR = Path.home() / "Projects" / "mail-rag-local" / "state"


def embed_batch(texts: list[str]) -> list[list[float]]:
    req = urllib.request.Request(
        f"{SHIM}/v1/embeddings",
        data=json.dumps({"model": MODEL, "input": texts}).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=900) as r:
        data = json.loads(r.read())["data"]
    return [d["embedding"] for d in data]


def main() -> None:
    ap = argparse.ArgumentParser(description="Re-embed local cu bge-m3 (studio)")
    ap.add_argument("--mailbox", type=int, default=3)
    ap.add_argument("--batch", type=int, default=2048, help="câte texte într-un request (2048 = ritmul dovedit)")
    ap.add_argument("--concurrency", type=int, default=2, help="câte loturi în paralel (studio-ul primește 2)")
    ap.add_argument("--fresh", action="store_true", help="ia de la capăt, nu relua")
    args = ap.parse_args()

    state_path = STATE_DIR / f"reembed-{args.mailbox}.json"
    last_id, done = 0, 0
    if state_path.is_file() and not args.fresh:
        st = json.loads(state_path.read_text())
        last_id, done = int(st.get("last_id", 0)), int(st.get("done", 0))
        print(f"reluare de la id {last_id} ({done} refăcute anterior)")
    else:
        STATE_DIR.mkdir(parents=True, exist_ok=True)

    window = args.batch * max(1, args.concurrency)
    with psycopg.connect(DSN, autocommit=True) as conn:
        total = conn.execute(
            "select count(*) from rag.chunk_embeddings where mailbox_id = %s",
            (args.mailbox,),
        ).fetchone()[0]
        print(f"rânduri în index (mailbox {args.mailbox}): {total}; lot {args.batch} × {args.concurrency} în paralel")

        t0 = time.time()
        step = 0
        while True:
            rows = conn.execute(
                """
                SELECT id, content FROM rag.chunk_embeddings
                WHERE mailbox_id = %s AND id > %s
                ORDER BY id LIMIT %s
                """,
                (args.mailbox, last_id, window),
            ).fetchall()
            if not rows:
                break
            chunks = [rows[i:i + args.batch] for i in range(0, len(rows), args.batch)]
            with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
                results = list(pool.map(lambda ch: embed_batch([r[1] for r in ch]), chunks))
            for chunk, vecs in zip(chunks, results):
                if len(vecs) != len(chunk):
                    raise SystemExit(f"shim-ul a întors {len(vecs)} embeddings pt {len(chunk)} texte — opresc")
            with conn.transaction():
                for chunk, vecs in zip(chunks, results):
                    for (rid, _content), vec in zip(chunk, vecs):
                        conn.execute(
                            "UPDATE rag.chunk_embeddings SET embedding = %s::vector WHERE id = %s",
                            (json.dumps(vec), rid),
                        )
            last_id = rows[-1][0]
            done += len(rows)
            step += 1
            if step % 5 == 0 or len(rows) < window:
                rate = done / max(time.time() - t0, 1)
                eta = (total - done) / rate if rate else 0
                print(f"  {done}/{total} (id {last_id}, {rate:.0f} părți/s, ETA {eta/60:.0f} min)")
                state_path.write_text(json.dumps({"last_id": last_id, "done": done}))

        conn.execute("ANALYZE rag.chunk_embeddings")

    state_path.write_text(json.dumps({"last_id": last_id, "done": done, "gata": True}))
    print(f"gata: {done} rânduri re-embed-uite în {(time.time()-t0)/60:.0f} min")

    # auto-verificare: 3 rânduri aleatorii, re-embed individual, cos ~1.0
    with psycopg.connect(DSN, autocommit=True) as conn:
        rows = conn.execute(
            """
            SELECT id, content, embedding::text FROM rag.chunk_embeddings
            WHERE mailbox_id = %s ORDER BY md5(id::text) LIMIT 3
            """,
            (args.mailbox,),
        ).fetchall()
        for rid, content, vec_text in rows:
            fresh = embed_batch([content[:4000]])[0]
            stored = json.loads(vec_text)
            dot = sum(a * b for a, b in zip(stored, fresh))
            na = sum(a * a for a in stored) ** 0.5
            nb = sum(b * b for b in fresh) ** 0.5
            print(f"  verificare rand {rid}: cos={dot / (na * nb):.4f}")


if __name__ == "__main__":
    main()