---
name: clusters
description: Identifică grupurile (topurile) principale din spațiul vectorial al arhivei locale: clusterizare KMeans pe vectorii din mail_rag-ul local, fără să atingă Qdrant-ul sau serverul. Etichetează clusterii în română și îi publică pentru ideation.
---

# Clusters — topurile arhivei, din vectori

Clusterizează vectorii din **copia locală** `mail_rag` (mailboxul Adrian) și
publică grupurile pentru ideation: despre ce e, de fapt, majoritatea
corespondenței. Se rulează ca task (power), pe timp inactiv — nu pe calea
fiecărei căutări.

**Doar local:** vectorii se citesc din `rag.chunk_embeddings` (copia locală).
Qdrant-ul și serverul nu se ating niciodată — clusterizarea nu are nicio
necesitate de ele.

## Rulare

```
~/Projects/mail-rag-local/.venv/bin/python ~/dex/assets/mailrag/utils/cluster.py [--k auto] [--sample 60000]
```

- k `auto`: alege k prin silhouette pe un eșantion (grid 6..24); sau dă un
  număr fix (`--k 12`).
- `--sample`: câți vectori se extrag (implicit 60000); eșantionarea e fixă (md5 pe chunk_id), dar clusterii nu se rearanjează identici la o re-rulare — vezi mai jos.
  (implicit 60000 — suficient pentru topuri; toată arhiva are ~250k).
- Rezultatul se scrie în `~/Projects/mail-rag-local/state/clusters.json`;
  daemonul (`mailrag-indexer`) îl publică automat la `/topics` (skill-ul
  `indexer` → `topics.py`), deci devine hrană pentru ideation fără pași extra.

Ce conține: per cluster — `id`, `marime`, `cuvinte` (termeni distincți,
română/engleză, ordonați după discriminativitate) și `reprezentativi`
(fragmentele cele mai apropiate de centroidă, cu subiect/expeditor/data/extras).

## Etichetarea (partea ta)

1. Citește `state/clusters.json`.
2. Pentru fiecare cluster, alege o **etichetă în română** din `cuvinte` +
   `reprezentativi` (ex.: „facturi neplătite", „contracte furnizori",
   „programări/renderri", „facturi EMEL/UTBG"... — denumirile reale din text).
3. Scrie etichetele direct în JSON: adaugă cheia `"eticheta"` fiecărui
   cluster (păstrează restul fișierului intact). Exemplu:
   `{"id": 0, "marime": 812, "eticheta": "facturi neplătite", ...}`.
4. (Opțional) un rezumat în `ideas/mailrag/clusters/<data>.md`: topurile,
   câte mesaje fiecare, ce s-ar putea întreba un om despre ele — și ce
   întrebări noi apar.

## Reguli

- Rularea e grea (KMeans pe ~60k×1024): se face ca power task, când dex e
  liber; nu în interiorul unei rulari de ideation.
- Nu modifica clusterii în `mail_rag` — scrii doar în `state/clusters.json`
  (și în `ideas/` pentru rezumat).
- O re-rutare nu dă neapărat aceiași clusteri (float în BLAS paralel): etichetele se pun mereu după cuvintele și fragmentele rulării curente, nu după id-uri din rulări vechi.
## În lanț

Clusteringul nu e agățat de un set de întrebări: rulează ca task separat
(thread-ul Clusters), periodic sau la cerere. Rezultatele lui
(`state/clusters.json`, `topics.py`) hranesc ideation-ul, nu invers. Dacă
munca cere și alte skill-uri, împarte-le cu `start_task(skill=...)`, cu
dependențe — vezi ghidul proiectului, «Împărțirea muncii pe skill-uri».

> Scriptele (utils) există în directorul skill-ului (`skills/<nume>/<versiune>/utils/`) și materializate în `~/dex/assets/mailrag/utils/` — oricare drum merge.
