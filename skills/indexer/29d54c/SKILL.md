---
name: indexer
description: Preluare din arhiva locală de mailuri (copia căsuței Adrian, PostgreSQL pe această mașină): căutare semantică prin daemon local, statistici de topuri pentru ideation, acces direct la tabelele rag. Nu atinge serverul sau Qdrant.
---

# Indexer — arhiva locală de mailuri

Arhiva e o **copie locală** a căsuței Adrian (mailbox 3), în PostgreSQL-ul de
pe această mașină. Căutarea face embeddings prin shim-ul local (`bge-m3`,
același model cu indexarea serverului) și caută în pgvector-ul local.

**Regula de aur: totul e local.** Nu se interoghează niciodată serverul
(192.168.2.x), Qdrant-ul sau LLM-ul de acolo. Dacă ai nevoie de ceva ce nu e
în copie, spune asta în raport — copia e refresh-uită manual de operator.

## Harta accesului local

| Ce | Unde |
|---|---|
| Daemon (căutare + statistici) | `http://127.0.0.1:4461` — `/search`, `/topics`, `/health` |
| Baza de date | `psql -h 127.0.0.1 -d mail_rag` (Postgres.app; utilizatorul din SESSION, fără parolă) |
| Tabele | `rag.messages` (subject, sender, sent_at, folder), `rag.chunks` (content, message_id, document_date), `rag.chunk_embeddings` (embedding vector(1024), chunk_id, mailbox_id), `rag.attachments` |
| Răspunsuri complete (opțional) | API-ul mail-rag local: `http://127.0.0.1:8180` (`/api/chat` — LLM prin studio; folosește-l doar când vreți răspunsul generat, nu fragmentele) |
| Shim LLM (intern) | `http://127.0.0.1:8181` — `/tokenize`, `/api/embeddings`, `/v1/*` → studio |

## Căutare

```
python3 ~/dex/assets/mailrag/utils/search.py "întrebarea" [--top-k 10] [--days 30] [--min-score 0.3] [--json]
```

Întoarce fragmente cu scor, subiect, expeditor, dată și un extras de ~400
caractere, plus `chunk_id`/`message_id` (pentru dovezi în graf sau citări).
`--days N` limitează la mesaje din ultimele N zile; fără el, căutarea e pe
toată arhiva. Fragmentul complet al unui `chunk_id`:
`SELECT content FROM rag.chunks WHERE id = <chunk_id>;`

## Topuri — punctul de plecare pentru ideation

```
python3 ~/dex/assets/mailrag/utils/topics.py [--json]
```

Activitate recentă, expeditori frecvenți (90 zile), cuvinte frecvente în
subiecte, histogramă lunară, dosare, și clusterii publicai de skill-ul
`clusters` (dacă există). `cel_mai_nou_mesaj` arată până când e arhiva —
verifică-l înainte să concluzionezi că „nu există mailuri despre X".

## SQL direct (când daemonul nu ajunge)

Căutare vectorială (exemplu — same semantics ca daemonul):

```sql
SELECT c.id, m.subject, m.sender, m.sent_at, left(c.content, 400) AS excerpt,
       1 - (e.embedding <=> '[0.1, ...]'::vector) AS score
FROM rag.chunk_embeddings e
JOIN rag.chunks c ON c.id = e.chunk_id
JOIN rag.messages m ON m.id = c.message_id
WHERE e.mailbox_id = 3
  AND lower(regexp_replace(COALESCE(m.folder, ''), '^.*[./]', '')) NOT IN
      ('trash', 'deleted messages', 'deleted items', 'deleted', 'junk',
       'junk e-mail', 'junk email', 'spam', 'bin', 'corbeille')
ORDER BY e.embedding <=> '[0.1, ...]'::vector
LIMIT 10;
```

Vectorii de interogare se obțin de la shim: `curl -s http://127.0.0.1:8181/v1/embeddings
-H 'Content-Type: application/json' -d '{"model":"bge-m3","input":"textul"}'`.
Excluderea dosarelor de mai sus (trash/junk/spam) se aplică INTOTDEAUNA.

## Când serviciile nu răspund

`/health` (daemon și shim) spune ce e în jos. Task-urile dex NU pot reporni
servicii (pm2 e interzis); raportează în task că serviciile nu răspund și
lasă-l pe operator (`pm2 list` — `mailrag-indexer`, `mailrag-shim`,
`mailrag-api`).
## În lanț

Ești veriga **preluării**. Faci căutarea și reformularea; nu evaluezi (judge)
și nu extragi în graf (ontology) — și dacă ai nevoie de munca lor, pornește
task-ul: `start_task(skill="judge", ...)` / `start_task(skill="ontology", ...)`.
Copilul rulează în thread-ul lui, tu devii dependent de el, apoi citești
rezultatul și continui. Dacă munca are nevoie doar de acest skill, o faci aici
și gata — împărțirea se face după ce e nevoie chiar acum (ghidul proiectului,
«Împărțirea muncii pe skill-uri»).

## Mentenanța indexului local (doar operator)

Copia `mail_rag` e reîmprospătată **manual**, cu două scripturi din utils:

1. `copy_mail_slice.py` — aduce de pe server mesaje/fragmente/atașamente și
   vectorii deja calculați (are nevoie de parola de server; task-urile NU au
   voie și nu au nevoie de ea):
   ```
   PGPASSWORD=<parola de pe server> python3 ~/dex/assets/mailrag/utils/copy_mail_slice.py
   ```
2. `reembed.py` — recalculează vectorii locali prin shim → studio (`bge-m3`,
   1024 dim), fără parolă de server (datele sunt locale). De rulat după o
   copiere ale cărei vectori nu sunt din același spațiu ca side-ul de
   interogare (verificat cu `spot_check.py`), sau la schimbarea modelului de
   embeddings. Reluabil (`state/reembed-<mailbox>.json`):
   ```
   ~/Projects/mail-rag-local/.venv/bin/python ~/dex/assets/mailrag/utils/reembed.py
   ```

NU fac parte din fluxul task-urilor (parola serverului e a operatorului);
un power task are voie doar cu `reembed.py` (fără parolă). Dacă constati că
indexul e gol sau învechit (`cel_mai_nou_mesaj` urmează în urmă) sau că
căutările nu au sens, spune asta în raport și oprește-te — mentenanța e
treaba operatorului.

> Scriptele (utils) există în directorul skill-ului (`skills/<nume>/<versiune>/utils/`) și materializate în `~/dex/assets/mailrag/utils/` — oricare drum merge.
