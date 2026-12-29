## `kg`

Graf de cunoștințe MailRAG — PostgreSQL local (baza `mail_kg`, schema `kg`).

- `PSQL` — constant
- `DSN` — constant
- `CREATED_BY` — constant
- `ENTITY_TYPES` — constant
- `psql(sql: str) -> str` — 
- `lit(v) -> str` — Literal SQL pentru text; golul devine NULL (pentru coloane nullable).
- `lit_str(v) -> str` — Literal SQL pentru text NOT NULL: golul rămâne șir gol, nu NULL.
- `lit_opt_date(v, cast: str) -> str` — 
- `lit_int(v, name: str='id') -> str` — 
- `lit_float(v) -> str` — 
- `normal_name(s: str) -> str` — 
- `load_evidence(raw: str | None) -> str` — JSON -> listă neonită, obligatorie pentru scrieri.
- `cmd_entity(a: argparse.Namespace) -> None` — 
- `cmd_alias(a: argparse.Namespace) -> None` — 
- `cmd_ids(a: argparse.Namespace) -> None` — Caută entități după nume/alias; `--exact` = potrivire exactă pe numele normalizat
- `cmd_relation(a: argparse.Namespace) -> None` — 
- `cmd_fact(a: argparse.Namespace) -> None` — 
- `cmd_timeline(a: argparse.Namespace) -> None` — 
- `cmd_neighbors(a: argparse.Namespace) -> None` — 
- `cmd_timeline_of(a: argparse.Namespace) -> None` — 
- `cmd_find(a: argparse.Namespace) -> None` — 
- `cmd_stats(_a: argparse.Namespace) -> None` — 
- `main() -> None` — 