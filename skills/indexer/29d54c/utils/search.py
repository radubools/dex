#!/usr/bin/env python3
"""Căutare semantică în arhiva locală de mailuri, prin daemonul MailRAG.

Daemonul (127.0.0.1:4461) caută în copia LOCALĂ (bază de date `mail_rag` pe
această mașină) și face embeddings local (ollama, bge-m3). Nu se atinge
niciodată serverul, Qdrant-ul sau LLM-ul de acolo.

Utilizare:
    python3 search.py "întrebarea" [--top-k 10] [--days 30] [--min-score 0.3]
                          [--mailbox 3] [--json] [--daemon URL]

Exemple:
    python3 search.py "facturi neplătite ale clientului X" --days 90
    python3 search.py "contract de furnizare" --top-k 5 --json
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
import urllib.request

DAEMON = os.environ.get("MAILRAG_DAEMON", "http://127.0.0.1:4461")


def main() -> None:
    ap = argparse.ArgumentParser(description="Căutare în arhiva locală de mailuri")
    ap.add_argument("question", help="întrebarea (sau fraza de căutare)")
    ap.add_argument("--top-k", type=int, default=10, help="câte fragmente (implicit 10)")
    ap.add_argument("--days", type=int, default=None,
                    help="doar mesaje din ultimele N zile (implicit: oricând)")
    ap.add_argument("--min-score", type=float, default=None,
                    help="scor minim de similaritate (0-1)")
    ap.add_argument("--mailbox", type=int, default=None,
                    help="id-ul căsuței (implicit 3 = Adrian)")
    ap.add_argument("--json", action="store_true", help="ieșire JSON, nu text")
    ap.add_argument("--daemon", default=DAEMON, help="adresa daemonului")
    args = ap.parse_args()

    payload = {
        "question": args.question,
        "top_k": args.top_k,
        "days": args.days,
        "min_score": args.min_score,
        "mailbox": args.mailbox,
    }
    req = urllib.request.Request(
        f"{args.daemon.rstrip('/')}/search",
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            data = json.loads(r.read())
    except urllib.error.URLError as exc:
        print(f"daemonul MailRAG nu răspunde pe {args.daemon}: {exc}", file=sys.stderr)
        print("Verifică că serviciile locale pornesc: pm2 list (mailrag-indexer)", file=sys.stderr)
        sys.exit(2)
    except urllib.error.HTTPError as exc:
        print(f"daemonul a răspuns cu eroare {exc.code}: {exc.read().decode('utf-8', 'replace')[:300]}",
              file=sys.stderr)
        sys.exit(3)

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return

    print(f'{"Căutare":<10} {data["question"]}')
    print(f'{"Rezultate":<10} {data["count"]} (mailbox {data.get("mailbox")}, '
          f'{data.get("elapsed_ms")} ms)')
    if not data["results"]:
        print("\nNiciun fragment relevant. Încearcă reformularea întrebării "
              "(alte cuvinte-cheie, synonyme, termeni din domeniul mesajelor).")
        return
    for i, r in enumerate(data["results"], 1):
        sent = (r.get("sent_at") or "?")[:10]
        subj = (r.get("subject") or "(fără subiect)").strip() or "(fără subiect)"
        print(f"\n{i}. [scor {r['score']:.3f}] {subj}")
        print(f"   din: {r.get('sender') or '?'} | {sent} | dosar: {r.get('folder') or '?'}")
        excerpt = (r.get("excerpt") or "").replace("\n", " ")
        print(f"   {excerpt[:400]}")
        print(f"   chunk_id={r['chunk_id']} message_id={r['message_id']}")


if __name__ == "__main__":
    main()