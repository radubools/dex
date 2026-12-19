#!/usr/bin/env python3
"""Raport de metrici pentru evaluările făcute de skill-ul `judge`.

Citește fișierele JSONL cu rezultatele evaluării (un JSON pe linie, formatul
din SKILL.md) și produce un tabel markdown: scor mediu de relevanță a preluării,
proporția de răspunsuri ancorate (grounded), acoperire, citări corecte,
halucinații detectate — și, pentru întrebările reformulate, câștigul de scor
între prima și ultima reformulare.

Utilizare:
    python3 judge_report.py IDEI_MAILRAG/judge/*.jsonl [--out RAPORT.md]
    python3 judge_report.py IDEI_MAILRAG/judge/            # toate *.jsonl din director
"""
from __future__ import annotations

import argparse
import glob
import json
import os
import sys
from collections import defaultdict


def gather(paths: list[str]) -> list[dict]:
    rows = []
    for p in paths:
        with open(p, encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rows.append(json.loads(line))
                except json.JSONDecodeError:
                    print(f"linie invalidă în {p}: {line[:80]}", file=sys.stderr)
    return rows


def mean(vals: list[float]) -> float | None:
    vals = [v for v in vals if isinstance(v, (int, float))]
    return sum(vals) / len(vals) if vals else None


def fmt(v: float | None, nd: int = 2) -> str:
    return "—" if v is None else f"{v:.{nd}f}"


def main() -> None:
    ap = argparse.ArgumentParser(description="Metrici aggregate ale evaluării (judge)")
    ap.add_argument("paths", nargs="+", help="fișiere .jsonl sau directoare cu .jsonl")
    ap.add_argument("--out", default=None, help="scrie raportul în fișier (markdown)")
    args = ap.parse_args()

    files: list[str] = []
    for p in args.paths:
        if os.path.isdir(p):
            files.extend(sorted(glob.glob(os.path.join(p, "*.jsonl"))))
        else:
            files.append(p)
    if not files:
        print("Niciun fișier .jsonl găsit.", file=sys.stderr)
        sys.exit(1)

    rows = gather(files)
    if not rows:
        print("Nicio evaluare găsită.", file=sys.stderr)
        sys.exit(1)

    # per întrebare: cea mai bună și ultima reformulare
    per_question: dict[str, dict] = defaultdict(lambda: {"scores": [], "last": None, "first": None})
    rel_all, grounded, coverage, citations, halluc_all, n_ans = [], [], [], [], 0, 0

    for r in rows:
        q = r.get("question") or r.get("întrebare") or "?"
        rel = r.get("retrieval", {}) or {}
        ans = r.get("answer", {}) or {}
        top = rel.get("top_scores") or []
        avg_rel = mean([t for t in top if isinstance(t, (int, float))])
        if avg_rel is not None:
            rel_all.append(avg_rel)
        pq = per_question[q]
        if avg_rel is not None:
            pq["scores"].append((r.get("reformulare", 0) or 0, avg_rel))
        if ans:
            n_ans += 1
            g = ans.get("grounded")
            if g is not None:
                grounded.append(1.0 if g else 0.0)
            c = ans.get("coverage")
            if isinstance(c, (int, float)):
                coverage.append(float(c))
            cit = ans.get("citations_ok")
            if cit is not None:
                citations.append(1.0 if cit else 0.0)
            h = ans.get("hallucinations")
            if isinstance(h, list):
                halluc_all.append(len(h))

    # câștigul reformulării: per întrebare, primul vs ultimul scor de relevanță
    gains = []
    for q, pq in per_question.items():
        scored = sorted(pq["scores"])
        if len(scored) >= 2:
            gains.append(scored[-1][1] - scored[0][1])

    lines = [
        "# Raport judge",
        "",
        f"Evaluări: **{len(rows)}** din {len(files)} fișiere, întrebări distincte: **{len(per_question)}**.",
        "",
        "## Metrici globale",
        "",
        "| metrică | valoare |",
        "|---|---|",
        f"| relevanță medie a preluării (top-k) | {fmt(mean(rel_all), 3)} |",
        f"| răspunsuri ancorate pe fragmente (grounded) | {fmt(mean(grounded), 2) if grounded else '—'} |",
        f"| acoperire medie | {fmt(mean(coverage), 2)} |",
        f"| citări corecte | {fmt(mean(citations), 2) if citations else '—'} |",
        f"| halucinații / răspuns | {fmt(mean(halluc_all), 2) if halluc_all else '—'} |",
        f"| câștig mediu de relevanță la reformularea iterativă | {fmt(mean(gains), 3)} |",
        "",
    ]
    if gains:
        lines += [
            "## Câștigul pe întrebare (prima → ultima reformulare)",
            "",
            "| întrebare | iter. | relev. prima | relev. ultima | câștig |",
            "|---|---|---|---|---|",
        ]
        for q, pq in sorted(per_question.items(), key=lambda kv: -len(kv[1]["scores"]))[:25]:
            scored = sorted(pq["scores"])
            if len(scored) < 2:
                continue
            first, last = scored[0][1], scored[-1][1]
            lines.append(
                f"| {q[:70]} | {len(scored)} | {fmt(first, 3)} | {fmt(last, 3)} | {fmt(last - first, 3)} |"
            )
        lines.append("")

    report = "\n".join(lines)
    if args.out:
        with open(args.out, "w", encoding="utf-8") as fh:
            fh.write(report + "\n")
        print(f"raport scris în {args.out}")
    else:
        print(report)


if __name__ == "__main__":
    main()