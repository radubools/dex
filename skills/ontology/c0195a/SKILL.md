---
name: ontology
description: Extrage din fragmentele de mail facts, cronologii și entități (clienți, furnizori, persoane, subiecte) și le salvează într-un graf de cunoștințe persistent în PostgreSQL local (baza mail_kg, schema kg). Fiecare scriere poartă dovadă (message_id + fragment).
---

# Ontology — graful de cunoștințe al arhivei

Din fragmentele recuperate (skill-ul `indexer`) extragi **facts**, **cronologii**
și **entități** (clienți, furnizori, persoane, companii, subiecte, locuri,
produse) și le scrii în graful persistent: baza locală `mail_kg`, schema `kg`.
Graful se scrie, nu se copiază nicăieri altundeva; el e memoria de lungă
termen a proiectului.

## Schema (pe scurt)

- `kg.entities` — entități cu `type` (client, provider, persona, company,
  person, topic, place, product, event, other), `name` + `normal_name`
  (deduplicare pe tip+nume normalizat) și `description`.
- `kg.aliases` — aliasuri („X SRL", „X S.R.L." → aceeași entitate).
- `kg.relations` — muchii etichetate: `src`, `dst`, `relation`
  („furnizează", „este_client", „lucrează_cu", „menționează"), `confidence`.
- `kg.facts` — propoziții cu valoare temporală: `statement` (în română),
  `predicate`, `object_text` sau `object_entity`, `valid_from`/`valid_to`.
- `kg.timeline_events` — evenimente pe zi: `entity`, `event_date`, `title`.
- Toate scrierile poartă `evidence` (JSON): `[{message_id, chunk_id, excerpt,
  date}]` — fără dovadă nu se scrie nimic.
- Toate tabelele poartă și `created_by` — cine a adăugat rândul: `dex` pentru
  rulările autonome ale lui dex (ideation și tot ce pornește el), altfel
  username-ul celui logat local sau email-ul expeditorului remote. Dex trece
  numele în environment (`DEX_CREATED_BY`) la fiecare task, iar `kg.py` îl
  scrie singur — nu trebuie pasat la mână. La o entitate existentă,
  `created_by` rămâne al celui care a creat-o.

## CLI (`utils/kg.py` — are nevoie doar de psql)

```
python3 ~/dex/assets/mailrag/utils/kg.py ids "Firma X"                 # ÎNTÂI: există deja? (deduplicare)
python3 ~/dex/assets/mailrag/utils/kg.py entity --type client --name "Firma X" [--desc "..."] [--first-seen 2024-01-01]
python3 ~/dex/assets/mailrag/utils/kg.py alias --entity 12 --alias "X SRL"
python3 ~/dex/assets/mailrag/utils/kg.py relation --src 12 --dst 34 --relation "furnizează" --confidence 0.8 \
        --evidence '[{"message_id": 9001, "chunk_id": 5150, "excerpt": "...", "date": "2024-05-01"}]'
python3 ~/dex/assets/mailrag/utils/kg.py fact --subject 12 --statement "Firma X are factură lunară de 12.000 EUR" \
        --predicate preț --valid-from 2024-05-01 --confidence 0.7 --evidence '[...]'
python3 ~/dex/assets/mailrag/utils/kg.py timeline --entity 12 --date 2024-05-01 --title "Primul contract" --evidence '[...]'
python3 ~/dex/assets/mailrag/utils/kg.py neighbors 12 --depth 2        # vecinii din graf
python3 ~/dex/assets/mailrag/utils/kg.py timeline-of 12                # cronologia entității
python3 ~/dex/assets/mailrag/utils/kg.py find "contract leveraged"     # căutare în facts + entități
python3 ~/dex/assets/mailrag/utils/kg.py stats
```

`--evidence` acceptă JSON direct sau `@fisier.json`. ID-urile se citesc din
ieșirea `ids`/`find`; `entity` pe o entitate existentă doar actualizează
(descriere, last_seen) — nu creează duplicate.

## Fluxul de extragere

1. Ia fragmentele (rezultatele `indexer` au deja `message_id`, `chunk_id`,
   `sent_at`, `excerpt` — exact dovada de care ai nevoie).
2. Citește fragmentele și identifică: entități (cine e cine), relații între
   ele, facts cu valoare (sume, termene, adrese, acorduri), evenimente pe
   cronologie.
3. Deduplică INTÂI cu `ids`/`find` — dacă entitatea există, folosește ID-ul;
   dacă lipsește un alias, adaugă-l.
4. Scrie cu dovadă: fiecare `relation`/`fact`/`timeline` poartă cel puțin un
   element evidence cu `message_id` + `excerpt` din fragmentul real.
5. `statement` și `relation`/`title` se scriu **în română**, propoziții
   completă („Firma X furnizează piese de reparatorii" — nu „X piese").

## Reguli

- Fără dovadă, nu se scrie. Nicio „presupunere" intră în graf.
- Nu șterge și nu suprascrii facts existente; adaogă (dacă un fact vechi e
  contrazis, adaugă noul cu `valid_from`/`valid_to` corecte — cronologia
  păstrează ambele).
- `confidence` onest: 0.9+ pentru ce e scris negru pe alb în mail, ~0.6
  pentru ce inferi din context.
- La finalul task-ului, un rezumat în română: ce entități/facts ai adăugat,
  câte, și ce narrative s-au format (unde duc firele).
## În lanț

Ești veriga **extragerii**: primești fragmentele (și evaluarea, dacă există)
și scrii graful. Dacă fragmentele lipsesc, pornește `start_task(skill="indexer", ...)`;
nu face evaluarea (`start_task(skill="judge", ...)`) și nici preluarea directă
în lipsa evaluatorului. Copilul rulează în thread-ul lui, tu devii dependent
de el. Vezi ghidul proiectului, «Împărțirea muncii pe skill-uri».

> Scriptele (utils) există în directorul skill-ului (`skills/<nume>/<versiune>/utils/`) și materializate în `~/dex/assets/mailrag/utils/` — oricare drum merge.
