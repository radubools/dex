#!/usr/bin/env python3
"""Clusterizare pe vectorii arhivei locale (proiectul MailRAG, fork dex-local).

Citește vectorii din baza LOCALĂ `mail_rag` (rag.chunk_embeddings, căsuța
Adrian), îi clusterizează (KMeans pe vectori normalizați = cosine; k automat
prin silhouette sau fix) și scrie rezultatul în
~/Projects/mail-rag-local/state/clusters.json — daemonul îl publică la /topics.

Date DOAR locale: nu atinge niciodată Qdrant-ul sau serverul.

Rulare cu python-ul din venv-ul mail-rag-local (necesită numpy + scikit-learn):
    ~/Projects/mail-rag-local/.venv/bin/python utils/cluster.py [--k auto] [--sample 60000]

Opțiuni:
    --k auto|N        automat (silhouette pe un eșantion) sau un număr fix
    --sample N        câte vectori ia la întâmplare (implicit 60000)
    --mailbox N       id-ul căsuței (implicit 3)
    --out FISIER      unde scrie JSON-ul (implicit state/clusters.json)
    --etichete JSON   fișier cu etichetele în română {"0": "facturi", ...},
                      comasate în clusteri după id — pune-le după ce le-ai ales

Ieșire (JSON): {generat_la, mailbox, esantion, k, clusteri: [{id, marime,
cuvinte: [...], reprezentativi: [{chunk_id, message_id, subject, sent_at,
excerpt, dist}], eticheta?}]}
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

DSN = os.environ.get(
    "MAIL_RAG_DSN", "host=127.0.0.1 port=5432 dbname=mail_rag user=adrianparadovschi"
)
DEFAULT_OUT = Path.home() / "Projects" / "mail-rag-local" / "state" / "clusters.json"

STOPWORDS = set("""
si de la in cu pentru care sau din dar de ce a sa se nu este sunt fost au au
mai ca o ni ne da di de le fi din la lui ele ei ele noi voi ei mi te l i
the and for with from that this have had are was were not you your their they
email mail reply forward re fw fwd sent subject phone tel www http https
""".split())


def parse_vec(text: str):
    import numpy as np
    return np.fromstring(text.strip()[1:-1], sep=",", dtype=np.float32)


def words_of(subject: str | None, excerpt: str | None) -> list[str]:
    t = f"{subject or ''} {excerpt or ''}".lower()
    return [w for w in re.findall(r"[a-zăâîșț]{4,}", t) if w not in STOPWORDS]


def main() -> None:
    ap = argparse.ArgumentParser(description="Clusterizare pe copia locală mail_rag")
    ap.add_argument("--k", default="auto")
    ap.add_argument("--sample", type=int, default=60000)
    ap.add_argument("--mailbox", type=int, default=3)
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--etichete", default="")
    ap.add_argument("--reps", type=int, default=8, help="câte fragmente reprezentative per cluster")
    ap.add_argument("--terms", type=int, default=10, help="câte cuvinte distinctive per cluster")
    args = ap.parse_args()

    try:
        import numpy as np
        from sklearn.cluster import KMeans
        from sklearn.metrics import silhouette_score
    except ImportError as exc:
        raise SystemExit(
            f"numpy/scikit-learn lipsă: {exc}\n"
            "Rulează cu python-ul din venv-ul mail-rag-local și instalează-le acolo:\n"
            "  uv pip install --python ~/Projects/mail-rag-local/.venv/bin/python numpy scikit-learn"
        )

    import psycopg

    print(f"citeșc vectori din {DSN.split('dbname=')[-1].split()[0]} (mailbox {args.mailbox})...")
    with psycopg.connect(DSN, autocommit=True) as conn:
        rows = conn.execute(
            """
            SELECT e.chunk_id, e.embedding::text, c.message_id, m.subject,
                   m.sent_at::text, left(c.content, 400)
            FROM rag.chunk_embeddings e
            JOIN rag.chunks c ON c.id = e.chunk_id
            JOIN rag.messages m ON m.id = c.message_id
            WHERE e.mailbox_id = %s
            ORDER BY md5(e.chunk_id::text) LIMIT %s
            """,
            (args.mailbox, args.sample),
        ).fetchall()
    if not rows:
        raise SystemExit("niciun vector în copie — copia e goală sau mailbox greșit")
    print(f"  {len(rows)} fragmente")

    X = np.vstack([parse_vec(r[1]) for r in rows])
    norms = np.linalg.norm(X, axis=1, keepdims=True)
    norms[norms == 0] = 1
    X = X / norms

    if args.k == "auto":
        sub = X[np.random.default_rng(42).choice(len(X), size=min(10000, len(X)), replace=False)]
        best_k, best_s = 2, -2
        for k in (6, 8, 10, 12, 16, 20, 24):
            km = KMeans(n_clusters=k, n_init="auto", random_state=42).fit(sub)
            s = silhouette_score(sub, km.labels_, metric="euclidean")
            print(f"  k={k}: silhouette {s:.4f}")
            if s > best_s:
                best_k, best_s = k, s
        k = best_k
        print(f"  k ales: {k} (silhouette {best_s:.4f})")
    else:
        k = int(args.k)

    km = KMeans(n_clusters=k, n_init="auto", random_state=42).fit(X)
    labels = km.labels_

    global_tf: Counter = Counter()
    cluster_docs: list[list[int]] = [[] for _ in range(k)]
    for i, (chunk_id, _v, message_id, subject, sent_at, excerpt) in enumerate(rows):
        ws = words_of(subject, excerpt)
        global_tf.update(set(ws))
        cluster_docs[labels[i]].append(i)

    etichete = {}
    if args.etichete:
        etichete = {str(key): val for key, val in
                    json.loads(Path(args.etichete).read_text(encoding="utf-8")).items()}

    clusteri = []
    for cid in sorted(range(k), key=lambda c: -len(cluster_docs[c])):
        idx = cluster_docs[cid]
        if not idx:
            continue
        centroid = km.cluster_centers_[cid]
        centroid = centroid / (np.linalg.norm(centroid) or 1)
        dists = 1 - X[idx] @ centroid
        order = np.argsort(dists)[: args.reps]
        reps = []
        for j in order:
            i = idx[j]
            chunk_id, _v, message_id, subject, sent_at, excerpt = rows[i]
            reps.append({
                "chunk_id": chunk_id, "message_id": message_id,
                "subject": subject, "sent_at": (sent_at or "")[:10],
                "excerpt": (excerpt or "").replace("\n", " ")[:220],
                "dist": round(float(dists[j]), 3),
            })
        tf = Counter()
        for i in idx:
            tf.update(set(words_of(rows[i][3], rows[i][5])))
        scored = []
        for w, n in tf.items():
            g = global_tf.get(w, 0)
            lift = (n / len(idx)) / ((g / len(rows)) + 1e-6)
            if n >= 5:
                scored.append((-(round(math.log(lift) * math.log1p(n))), w))
        scored.sort()
        cuvinte = [w for _s, w in scored[: args.terms]]
        entry = {"id": cid, "marime": len(idx), "cuvinte": cuvinte, "reprezentativi": reps}
        if str(cid) in etichete:
            entry["eticheta"] = etichete[str(cid)]
        clusteri.append(entry)

    out = {
        "generat_la": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "mailbox": args.mailbox,
        "esantion": len(rows),
        "k": k,
        "clusteri": clusteri,
    }
    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".tmp")
    tmp.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(out_path)

    print(f"\nscris în {out_path}")
    for c in clusteri:
        et = f"  «{c['eticheta']}»" if c.get("eticheta") else ""
        print(f"  cluster {c['id']:>2}: {c['marime']:>6} fragmente{et} — {', '.join(c['cuvinte'][:6])}")


if __name__ == "__main__":
    main()