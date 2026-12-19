---
name: judge
description: Evaluează calitatea preluării și a răspunsurilor din arhiva MailRAG: relevanța fragmentelor, acoperirea întrebării, ancorarea răspunsului pe dovezi, halucinații; metrici pentru reformulări. Evaluează cu modelul propriu al task-ului, fără apeluri externe.
---

# Judge — calitatea preluării și a răspunsurilor

Judecata se face cu **modelul tău** (cel al task-ului): citești fragmentele
recuperate și răspunsul, le evaluezi cu rubrica de mai jos și scrii rezultatele
în JSONL. Nu faci apeluri la niciun LLM extern — tu ești jurorul.

## Rubrica

Pentru fiecare fragment recuperat, notează relevanța față de întrebare:
`2` = răspunde direct parțial sau integral; `1` = context util, tangențial;
`0` = irelevant. Pentru răspunsul generat (dacă există):

- `grounded` — fiecare afirmație factuale se regăsește în fragmente;
- `coverage` — 0..1, cât din întrebare e acoperit de răspuns/fragment;
- `citations_ok` — sursele citate (subiect/expeditor/data) corespund;
- `hallucinations` — lista afirmațiilor fără corespondent în fragmente.

## Formatul JSONL (o linie per evaluare)

Cheile JSON sunt în engleză (le citește `judge_report.py`), observațiile în
română:

```json
{"question": "facturile neplătite ale clientului X", "reformulare": 0,
 "retrieval": {"top_scores": [0.62, 0.55, 0.41], "relevant_hits": 4, "total_hits": 10},
 "answer": {"grounded": true, "coverage": 0.8, "citations_ok": true,
            "hallucinations": [], "notes": "rspunsul omite a treia factură"}}
```

- `reformulare`: iterația (0 = întrebarea inițială, 1..n = reformulările).
- `top_scores`: scorurile de similaritate ale fragmentelor (le iei din
  `search.py --json` — câmpul `score`), nu relevanța 0-2 (aceea o judeci tu).
- `relevant_hits`/`total_hits`: câte fragmente au relevanță ≥1 după rubrica ta.
- `answer` se completează doar dacă ai evaluat și un răspuns generat; altfel
  omite cheia.

## Fluxul de lucru (bucla de reformulare)

1. Întrebarea inițială → `search.py "întrebarea" --json` (skill-ul `indexer`).
2. Evaluează fragmentele (rubrica) → linia JSON cu `"reformulare": 0`.
3. Reformulează întrebarea (synonime, termeni din subiecte/expeditori din
   `topics.py`, decompoziție în sub-întrebări, generalizare/specificare) →
   caută din nou → evaluează → linie cu `"reformulare": 1`. Iterează de 2-3
   ori sau până când relevanța nu mai crește.
4. (Opțional) răspuns generat: prin API-ul local `/api/chat` sau prin
   modelul tău pe fragmente — evaluează și el.
5. Scriu totul într-un fișier `ideas/mailrag/judge/<data>-<subiect>.jsonl`.

## Raportul

```
python3 ~/dex/assets/mailrag/utils/judge_report.py ideas/mailrag/judge/ --out ideas/mailrag/judge/RAPORT.md
```

Dă: relevanță medie, proporția de răspunsuri ancorate, halucinații și —
esențial — **câștigul de relevanță între prima și ultima reformulare** per
întrebare. Aici se vede dacă reformularea îmbunătățește preluarea; întrebările
cu câștig mare merită reformulate în production, cele cu câștig zero — aruncate
sau reformulate fundamental.

## Reguli

- Scoruri comparabile între iterații: aceeași rubrică, același top-k.
- Nu inventa dovezi: o afirmație e „grounded" doar dacă vezi fragmentul.
- Română la note și în întrebări; cheile JSON rămân cele din format.
## În lanț

Ești veriga **evaluării**. Dacă nu ai întrebarea și fragmentele, pornește
task-ul de preluare: `start_task(skill="indexer", ...)`. Dacă după evaluare
e ceva de extras în graf, pornește `start_task(skill="ontology", ...)` — nu
faci extragerea (nici preluarea) tu. Copilul rulează în thread-ul lui, tu
devii dependent de el și citesști rezultatul. Alte combinații — ghidul
proiectului, «Împărțirea muncii pe skill-uri».

> Scriptele (utils) există în directorul skill-ului (`skills/<nume>/<versiune>/utils/`) și materializate în `~/dex/assets/mailrag/utils/` — oricare drum merge.
