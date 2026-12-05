#!/usr/bin/env python
"""Build the fixed prompts of the router benchmark's jobs phase from three public datasets.

    uv run --no-project --with pyarrow python scripts/bench_datasets.py      # needs pyarrow, once

reads, from `--raw` (default ~/.dex/bench-data/raw), the files as Hugging Face serves them:

- hotpot_validation.parquet: hotpotqa/hotpot_qa, distractor/validation-00000-of-00001.parquet
- longbench_data.zip: THUDM/LongBench, data.zip (its data/gov_report.jsonl)
- longbook_sum_eng.jsonl: xinrongzhang2022/InfiniteBench, longbook_sum_eng.jsonl

and writes `--out` (default ~/.dex/bench-data/jobs.jsonl): one line per prompt, {bucket, dataset, id,
effort, max_tokens, prompt}, `--examples` of each bucket (64 by default), picked with a fixed seed,
so every run, and every Mac built from the same files, asks the same questions:

- small: about 1k tokens in, about 100 out, no reasoning: a HotpotQA question over its ten
  paragraphs (the two that answer it and eight distractors), answered in a sentence or two;
- medium: about 10k in, about 1k out, reasoning medium: a LongBench gov_report government report
  (those nearest 7,500 words), summarised on about a page (LongBench's own instruction);
- large: about 100k in, about 10k out, reasoning high: an InfiniteBench novel, cut to about 100k
  tokens (its start and end kept, as InfiniteBench truncates), summarised chapter by chapter.

The answers are written naturally, not forced to any length: the sizes are orders of magnitude.
"""

from __future__ import annotations

import argparse
import json
import random
import zipfile
from pathlib import Path

SEED = 20261205
#: Per bucket: the reasoning effort, and the reply cap (thinking budget plus room to answer,
#: dex's LOCAL_THINKING budgets for none, medium and high, and the models' 16k output limit).
BUCKETS = {"small": ("none", 1024), "medium": ("medium", 2048 + 4096), "large": ("high", 16384)}
#: About four characters a token in English prose.
LARGE_CHARS = 400_000


def hotpot(raw: Path, n: int, rng: random.Random) -> list[dict]:
    import pyarrow.parquet as pq  # only this script needs it

    rows = pq.read_table(raw / "hotpot_validation.parquet").to_pylist()
    out = []
    for r in rng.sample(rows, n):
        ctx = r["context"]
        paras = "\n\n".join(f"{t}: {''.join(s)}" for t, s in zip(ctx["title"], ctx["sentences"]))
        prompt = (f"Answer the question using the paragraphs below. Give the answer, then one or two "
                  f"sentences saying which facts it rests on.\n\n{paras}\n\nQuestion: {r['question']}")
        out.append({"dataset": "hotpot_qa", "id": r["id"], "prompt": prompt})
    return out


def gov_report(raw: Path, n: int, rng: random.Random) -> list[dict]:
    with zipfile.ZipFile(raw / "longbench_data.zip") as z:
        rows = [json.loads(line) for line in z.read("data/gov_report.jsonl").decode().splitlines() if line.strip()]
    # The n reports nearest 7,500 words (about 10k tokens), in an order of their own.
    fit = sorted(rows, key=lambda r: (abs(r["length"] - 7500), r["_id"]))[:n]
    out = []
    for r in rng.sample(fit, len(fit)):
        prompt = ("You are given a report by a government agency. Write a one-page summary of the report.\n\n"
                  f"Report:\n{r['context']}\n\nNow, write a one-page summary of the report.\n\nSummary:")
        out.append({"dataset": "longbench_gov_report", "id": r["_id"], "prompt": prompt})
    return out


def novels(raw: Path, n: int, rng: random.Random) -> list[dict]:
    rows = [json.loads(line) for line in (raw / "longbook_sum_eng.jsonl").read_text().splitlines() if line.strip()]
    fit = [r for r in rows if len(r["context"]) >= LARGE_CHARS]
    out = []
    for r in rng.sample(fit, min(n, len(fit))):
        text = r["context"]
        half = LARGE_CHARS // 2
        book = text if len(text) <= LARGE_CHARS else text[:half] + "\n\n[...]\n\n" + text[-half:]
        prompt = (f"{book}\n\nSummarize the book above in detail: chapter by chapter, the events, the "
                  "characters and how they change, then the book's themes.")
        out.append({"dataset": "infinitebench_longbook_sum_eng", "id": str(r["id"]), "prompt": prompt})
    return out


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--raw", default="~/.dex/bench-data/raw")
    ap.add_argument("--out", default="~/.dex/bench-data/jobs.jsonl")
    ap.add_argument("--examples", type=int, default=64, help="prompts per bucket (at most 128)")
    a = ap.parse_args()
    raw, out = Path(a.raw).expanduser(), Path(a.out).expanduser()
    n = min(a.examples, 128)
    lines = []
    for bucket, build in (("small", hotpot), ("medium", gov_report), ("large", novels)):
        effort, cap = BUCKETS[bucket]
        got = build(raw, n, random.Random(f"{SEED}-{bucket}"))
        lines += [{"bucket": bucket, **g, "effort": effort, "max_tokens": cap} for g in got]
        chars = sorted(len(g["prompt"]) for g in got)
        print(f"{bucket}: {len(got)} prompts, {chars[0] // 4:,} to {chars[-1] // 4:,} tokens (about)")
    out.write_text("".join(json.dumps(x) + "\n" for x in lines))
    print(f"wrote {out}")


if __name__ == "__main__":
    main()
