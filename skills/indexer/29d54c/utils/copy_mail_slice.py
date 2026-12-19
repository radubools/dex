#!/usr/bin/env python3
"""Copie manuală a căsuței poștale de pe serverul mail_rag în PostgreSQL-ul local.

Nu face parte din skill-urile MailRAG: se rulează manual (sau periodic, la
dorință) pentru a reîmprospăta copia locală. Copy-ul este integral pentru
căsuța configurată (implicit 3 = Adrian) și idempotent: șterge felia locală
și o recopiază.

Utilizare:
    PGPASSWORD=... python3 copy_mail_slice.py            # copy complet
    MAILBOX_ID=3 BATCH=500 python3 copy_mail_slice.py    # batchuri mai mici

Drumuri (toate prin indici, fără seq-scan pe chunk_embeddings):
    messages:         mailbox_id (messages_mailbox_idx)
    chunks:           mailbox_id (chunks_mailbox_idx)
    chunk_embeddings: chunk_id în loturi de BATCH (idx_chunk_embeddings_chunk_id)
    attachments:      message_id în căsuța dată
"""
from __future__ import annotations

import os
import subprocess
import sys
import time

PSQL = "/Applications/Postgres.app/Contents/Versions/latest/bin/psql"
REMOTE = os.environ.get(
    "REMOTE_DSN", "host=100.88.254.63 port=5432 dbname=mail_rag user=rag_app"
)
LOCAL = os.environ.get(
    "LOCAL_DSN", "host=127.0.0.1 port=5432 dbname=mail_rag user=adrianparadovschi"
)
MAILBOX = int(os.environ.get("MAILBOX_ID", "3"))
BATCH = int(os.environ.get("BATCH", "1000"))
REMOTE_TIMEOUT = int(os.environ.get("REMOTE_TIMEOUT_MS", "900000"))


def run(dsn: str, sql: str, *, timeout_ms: int | None = None) -> str:
    """o singură interogare, întoarce ieșirea standard (tA)."""
    env = dict(os.environ)
    if timeout_ms is not None:
        env["PGOPTIONS"] = f"-cstatement_timeout={timeout_ms}"
    r = subprocess.run(
        [PSQL, dsn, "-v", "ON_ERROR_STOP=1", "-tA", "-c", sql],
        capture_output=True, text=True, timeout=timeout_ms and timeout_ms // 1000 + 30,
        env=env,
    )
    if r.returncode != 0:
        raise RuntimeError(f"psql eșuat: {r.stderr.strip()[:500]}")
    return r.stdout.strip()


def remote(sql: str, *, timeout_ms: int | None = None) -> str:
    return run(REMOTE, sql, timeout_ms=timeout_ms or REMOTE_TIMEOUT)


def local(sql: str) -> str:
    return run(LOCAL, sql, timeout_ms=900000)


def columns(table: str) -> str:
    cols = remote(
        "select column_name from information_schema.columns "
        f"where table_schema='rag' and table_name='{table}' order by ordinal_position"
    ).split()
    if not cols:
        raise RuntimeError(f"niciun coloană pentru rag.{table}")
    return ", ".join(cols)


def pipe_copy(select_sql: str, table: str, cols: str, label: str) -> int:
    """stream `\\copy (select) TO STDOUT` de la server -> `\\copy ... FROM STDIN` local."""
    reader = subprocess.Popen(
        [PSQL, REMOTE, "-v", "ON_ERROR_STOP=1",
         "-c", f"\\copy ({select_sql}) TO STDOUT WITH (FORMAT text)"],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        env={**os.environ, "PGOPTIONS": f"-cstatement_timeout={REMOTE_TIMEOUT}"},
    )
    writer = subprocess.run(
        [PSQL, LOCAL, "-v", "ON_ERROR_STOP=1",
         "-c", f"\\copy rag.{table} ({cols}) FROM STDIN WITH (FORMAT text)"],
        stdin=reader.stdout, capture_output=True, text=True, timeout=3600,
    )
    reader.stdout.close()
    rerr = reader.stderr.read()
    rc = reader.wait()
    if rc != 0:
        raise RuntimeError(f"copy remote eșuat pentru {label}: {_real_error(rerr)}")
    if writer.returncode != 0:
        raise RuntimeError(f"copy local eșuat pentru {label}: {_real_error(writer.stderr)}")
    return 0


def _real_error(stderr: str) -> str:
    """Prinde linia de eroare adevărată, printre NOTICE-uri de tip tsvector."""
    lines = [
        ln for ln in (stderr or "").splitlines()
        if ln.strip() and "word is too long" not in ln and "Words longer" not in ln
    ]
    return " | ".join(lines[:4])[:400] or "(stderr gol)"


def main() -> None:
    t0 = time.time()
    ver = remote("select version()", timeout_ms=15000)
    print(f"server: {ver.split(',')[0]}")
    mb = remote(
        f"select count(*) from rag.mailboxes where id = {MAILBOX}", timeout_ms=15000
    )
    if mb == "0":
        print(f"ATENȚIE: mailbox {MAILBOX} nu există în rag.mailboxes — continui oricum")

    print(f"\n== golire felie locală (mailbox {MAILBOX}) ==")
    local("delete from rag.chunk_embeddings where mailbox_id = %d" % MAILBOX)
    local("delete from rag.chunks where mailbox_id = %d" % MAILBOX)
    local(
        "delete from rag.attachments where message_id in "
        "(select id from rag.messages where mailbox_id = %d)" % MAILBOX
    )
    local("delete from rag.messages where mailbox_id = %d" % MAILBOX)
    print("golit")

    print("\n== mailboxes + index_runs (rânduri mici, înlocuite) ==")
    for table in ("mailboxes", "index_runs"):
        cols = columns(table)
        remote_ids = remote(
            f"select id from rag.{table} order by id"
            if table == "mailboxes"
            else "select id from rag.index_runs where id in "
                 "(select index_run_id from rag.messages where mailbox_id = %d "
                 "and index_run_id is not null)" % MAILBOX
        ).split()
        if remote_ids:
            ids = ",".join(remote_ids)
            local(f"delete from rag.{table} where id in ({ids})")
            pipe_copy(
                f"select {cols} from rag.{table} where id in ({ids})",
                table, cols, table,
            )
        print(f"{table}: {len(remote_ids)} rânduri")

    print("\n== messages ==")
    cols = columns("messages")
    t = time.time()
    pipe_copy(
        f"select {cols} from rag.messages where mailbox_id = {MAILBOX} order by id",
        "messages", cols, "messages",
    )
    print(f"messages: {time.time()-t:.0f}s")

    # attachments ÎNAINTE de chunks: chunks.attachment_id are FK către attachments.
    print("\n== attachments ==")
    cols = columns("attachments")
    t = time.time()
    pipe_copy(
        f"select {cols} from rag.attachments where message_id in "
        f"(select id from rag.messages where mailbox_id = {MAILBOX})",
        "attachments", cols, "attachments",
    )
    print(f"attachments: {time.time()-t:.0f}s")

    print("\n== chunks ==")
    cols = ", ".join(c for c in columns("chunks").split(", ") if c != "tsv")
    t = time.time()
    pipe_copy(
        f"select {cols} from rag.chunks where mailbox_id = {MAILBOX} order by id",
        "chunks", cols, "chunks",
    )
    print(f"chunks: {time.time()-t:.0f}s")

    print("\n== chunk_embeddings (loturi de %d chunk_id) ==" % BATCH)
    chunk_ids = remote(
        f"select id from rag.chunks where mailbox_id = {MAILBOX} order by id"
    ).split()
    print(f"{len(chunk_ids)} chunk_id de copiat")
    cols = columns("chunk_embeddings")
    t = time.time()
    copied = 0
    for i in range(0, len(chunk_ids), BATCH):
        batch = chunk_ids[i:i + BATCH]
        ids = ",".join(batch)
        pipe_copy(
            f"select {cols} from rag.chunk_embeddings "
            f"where chunk_id in ({ids})",
            "chunk_embeddings", cols, f"chunk_embeddings[{i}]",
        )
        copied += len(batch)
        if (i // BATCH) % 10 == 0 or i + BATCH >= len(chunk_ids):
            print(f"  {copied}/{len(chunk_ids)} chunks ({time.time()-t:.0f}s)")

    print("\n== secvențe + ANALYZE ==")
    for table in ("messages", "chunks", "chunk_embeddings", "attachments"):
        mx = local(f"select coalesce(max(id), 0) from rag.{table}")
        if mx and int(mx) > 0:
            local(f"select setval(pg_get_serial_sequence('rag.{table}', 'id'), {mx})")
    for table in ("messages", "chunks", "chunk_embeddings", "attachments"):
        local(f"analyze rag.{table}")

    print("\n== verificare (local vs server) ==")
    checks = [
        ("messages", f"select count(*) from rag.messages where mailbox_id = {MAILBOX}"),
        ("chunks", f"select count(*) from rag.chunks where mailbox_id = {MAILBOX}"),
        ("chunk_embeddings", f"select count(*) from rag.chunk_embeddings where mailbox_id = {MAILBOX}"),
        ("attachments", f"select count(*) from rag.attachments a join rag.messages m on m.id = a.message_id where m.mailbox_id = {MAILBOX}"),
    ]
    ok = True
    for name, q in checks:
        lc = local(q)
        rc = remote(q, timeout_ms=300000)
        mark = "OK " if lc == rc else "DIFERĂ"
        if lc != rc:
            ok = False
        print(f"  {mark} {name}: local={lc} server={rc}")
    print(f"\ngata în {time.time()-t0:.0f}s" + ("" if ok else " — VERIFICĂ DIFERENȚELE"))
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()