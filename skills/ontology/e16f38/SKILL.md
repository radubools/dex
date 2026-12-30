---
name: ontology
description: Extract the entities and relations a project's guide defines its constructs as — from what a task finds or is asked — and keep them in the project's persistent knowledge graph. Every add, modify and remove is attributed: dex for its own runs, the maker's username or email otherwise.
---

# Ontology — the project's knowledge graph

The graph is the project's long-term memory of its constructs: **entities**
(the things the project is about) and **relations** (how they stand to each
other). It is written, never copied elsewhere; it lives in the project's own
database, in the schema `kg`.

## What goes in

Entities are the project's constructs — what the project guide calls out as
what the project is made of and about (its stories and characters, its
clients and its corpus — whatever the guide names). Read the guide, which is
in your brief, before extracting anything: an entity's `type` is the
construct it is, and a relation's label is the project's own word for how
two constructs stand together.

Only what the request establishes goes in — the entities and relations the
request (the user's, or the ideation run's) names, or that the run's own
work demonstrates. Nothing invented, nothing from outside the project.

## The graph

- `kg.entities` — nodes: `type` (the construct, stored as `emoji name` —
  the library's form), `name`, `description`.
- `kg.aliases` — other names for one entity.
- `kg.relations` — edges: `src`, `dst`, `relation` (the label),
  `confidence` (0–1), `note` (why it holds, where it came from).
- Entities and relations can carry an `epoch` — a named period of the
  project's story ("Ancient", "The Founding"… whatever epochs the project
  names). The Knowledge graph view filters on it; place things in the epoch
  a request or the guide puts them in. A graph can have a **default epoch**
  (`init --default-epoch "Modern"`, kept in `kg.meta`): a write that does
  not name an epoch lands there; a row that already has one keeps it.
- Every row says who did what: `created_by` on add, `updated_by` on every
  change, `removed_by` on removal. Dex's own runs sign `dex`; a task a
  person started signs their username or email — dex passes it as
  `DEX_CREATED_BY` on every task and `kg.py` picks it up by itself.
- Removing hides a row; nothing is destroyed, no read ever shows a hidden
  row, and adding it again brings it back.

## The type library

Every entity type carries an emoji, and the library (`kg.entity_types`) is
what keeps them one type. An entity's `type` is stored as `emoji name` —
`🏛️ civilization`, `👤 figure` — and every write goes through the library:

- A type the library already knows is stored in **its** form, whatever the
  write brought: `Civilization`, `civilization` and `🏛️ civilization` are the
  same type, and the entity lands under the library's spelling. You never
  re-pick an emoji for a type that exists — reuse it.
- A type the library has never seen is **registered** by the write that first
  uses it, its emoji committed once: the one the write brings (`--type
  "🏰 castle"`), the map's for a common construct, or one the name always
  draws. Later writes reuse it, so a type never forks into two spellings.

`types` lists the library — every type, its emoji, and how many live entities
use it — and is how you check whether a construct already has a type before
inventing one. The Knowledge graph view filters entities by type, so a type
kept to one spelling is a type the view can filter on.

## CLI (`utils/kg.py` — needs only psql)

The graph lives in the project's own database: `KG_DSN` must point at it —
the store the project guide names. When the guide names none, use a database
named for the project (`<project>_kg` on the local Postgres, `createdb` it
if missing) and write its name into the guide so later runs find it.
Initialize the schema once per database:

```
python3 utils/kg.py init
```

Then the whole surface — add, modify, remove, and read:

```
python3 utils/kg.py types                        # the type library: reuse a type, don't drift
python3 utils/kg.py ids "Firma X" [--type T] [--exact]    # FIRST: already there? (dedupe)
python3 utils/kg.py entity --type client --name "Firma X" [--desc "..."] [--epoch "Ancient"]   # add
python3 utils/kg.py entity --id 12 [--desc "richer"] [--type T] [--name "N"] [--epoch "E"]     # modify
python3 utils/kg.py entity --remove 12                                                 # hide
python3 utils/kg.py alias --entity 12 --alias "X SRL"                                # add
python3 utils/kg.py alias --remove --entity 12 --alias "X SRL"                       # hide
python3 utils/kg.py relation --src 12 --dst 34 --relation "depends on" \
        [--confidence 0.8] [--note "..."] [--epoch "Ancient"]                        # add
python3 utils/kg.py relation --id 7 [--note "..."] [--confidence 0.9] [--epoch "E"]  # modify
python3 utils/kg.py relation --remove 7                                               # hide
python3 utils/kg.py neighbors 12 --depth 2       # the entity's neighbourhood
python3 utils/kg.py find "leveraged contract"    # search entities + relations
python3 utils/kg.py dump [--limit 200]           # the graph as it stands
python3 utils/kg.py stats                        # counts, hidden included
```

Adding what is already there updates it instead of making a twin: an entity
keeps its id and its first maker, a relation keeps the stronger confidence,
and a hidden row comes back. `ids`/`find` give the ids every write by `--id`
reads; `dump` shows the whole graph when a request asks to review it.

## The flow

1. Read the project guide; know the constructs before writing anything.
2. Deduplicate first with `ids`/`find` — an entity that exists keeps its id.
   Check the type library (`types`) before writing: a construct that has a
   type is written under it, and a new type gets its emoji once, committed.
3. Write what the request establishes: entities for the constructs,
   relations for how they stand together, an honest `confidence`, a
   `note` carrying where it came from when there is something to say, and
   the `epoch` when the request (or the project's guide) places them in a
   named period — on a graph with a default epoch, what names none lands
   there on its own.
4. Modify what the request changes and hide what it withdraws; every write
   is attributed on its own, so the graph always says who knew what.
5. End with a short summary: what you added, changed, removed — and what the
   graph now says.

## In the chain

The graph is written from the tasks that have the project's data in hand —
an ideation run writes what it discovers, a task the user started writes
what the request names — and it is read by the tasks that come after:
`ids`, `find` and `neighbors` are how they check what is already known
before adding to it. Keeping it deduplicated and attributed is what makes
it trustworthy; a twin entity or an unlabelled edge is a mistake the next
run inherits.
