#!/usr/bin/env python3
"""Statistici de topuri din corpusul local de mailuri (prin daemonul MailRAG).

Găsește despre ce se scrie recent în arhivă: activitate, expeditori, cuvinte
frecvente în subiecte, histogramă lunară, dosare — și clusterii publicai de
skill-ul `clusters`, dacă există. Punct de plecare pentru ideation: întrebările
se nasc din aici.

Utilizare:
    python3 topics.py [--json] [--mailbox 3] [--daemon URL]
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
    ap = argparse.ArgumentParser(description="Topuri din corpusul local de mailuri")
    ap.add_argument("--mailbox", type=int, default=None, help="id-ul căsuței (implicit 3)")
    ap.add_argument("--json", action="store_true", help="ieșire JSON")
    ap.add_argument("--daemon", default=DAEMON, help="adresa daemonului")
    args = ap.parse_args()

    url = f"{args.daemon.rstrip('/')}/topics"
    if args.mailbox is not None:
        url += f"?mailbox={args.mailbox}"
    try:
        with urllib.request.urlopen(url, timeout=120) as r:
            data = json.loads(r.read())
    except urllib.error.URLError as exc:
        print(f"daemonul MailRAG nu răspunde pe {args.daemon}: {exc}", file=sys.stderr)
        print("Verifică serviciile locale: pm2 list (mailrag-indexer)", file=sys.stderr)
        sys.exit(2)

    if args.json:
        print(json.dumps(data, ensure_ascii=False, indent=1))
        return

    mb = data.get("mailbox")
    print(f"== Topuri corpus (mailbox {mb}) ==")
    print(f"Activitate 90 zile: {data.get('activitate_90z')}")
    print(f"Cel mai nou mesaj: {data.get('cel_mai_nou_mesaj')}")
    print(f"Atașamente în copie: {data.get('atașamente')}")

    print("\n== Expeditori frecvenți (90 zile) ==")
    for sender, n in data.get("expeditori_90z") or []:
        print(f"  {n:>5}  {sender}")

    print("\n== Cuvinte frecvente în subiecte (90 zile) ==")
    words = data.get("cuvinte_frecvente_subiecte") or []
    if words:
        line = "  ".join(f"{w}({n})" for w, n in words)
        print(f"  {line}")

    print("\n== Histogramă lunară (12 luni) ==")
    for luna, n in data.get("histograma_lunara") or []:
        bar = "#" * min(40, max(1, n // max(1, (data.get('histograma_lunara') or [[None, 1]])[0][1] // 40 or 1)))
        print(f"  {luna}  {n:>5}  {bar}")

    print("\n== Dosare ==")
    for folder, n in data.get("dosare") or []:
        print(f"  {n:>6}  {folder}")

    clusteri = data.get("clusteri")
    if clusteri:
        print("\n== Clusteri publicați (skill-ul clusters) ==")
        if isinstance(clusteri, dict):
            print(f"  generați: {clusteri.get('generat_la', '?')} | k={clusteri.get('k', '?')}")
            for c in clusteri.get("clusteri", [])[:20]:
                eticheta = c.get("eticheta") or "(neetichetat)"
                print(f"  {c.get('id', '?'):>3}  {c.get('marime', '?'):>6} msg  {eticheta}")
        else:
            print(f"  {clusteri}")
    else:
        print("\n== Clusteri: niciun fișier state/clusters.json (rulează skill-ul clusters) ==")


if __name__ == "__main__":
    main()