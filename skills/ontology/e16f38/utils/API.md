## `kg`

The project's knowledge graph — PostgreSQL, schema `kg`.

- `PSQL` — constant
- `DSN` — constant
- `CREATED_BY` — constant
- `SCHEMA_SQL` — constant
- `NO_DSN` — constant
- `psql(sql: str) -> str` — 
- `lit(v) -> str` — SQL literal for text; empty becomes NULL (for nullable columns).
- `lit_str(v) -> str` — SQL literal for a NOT NULL text column: empty stays an empty string.
- `lit_int(v, name: str='id') -> str` — 
- `lit_float(v) -> str` — 
- `normal_name(s: str) -> str` — 
- `EMOJI` — constant
- `PALETTE` — constant
- `bare_type(raw: str) -> str` — The type as written, minus a leading emoji and stray whitespace.
- `leading_emoji(raw: str) -> str` — The emoji a type carries, if it carries one.
- `pick_emoji(name: str) -> str` — The palette emoji a name always draws: the fallback when a write brings
- `lookup_type(raw: str) -> str` — The library's stored form of a type — `emoji name` — when the graph
- `commit_type(raw: str) -> str` — The type as it is stored. A type the library knows is reused in the
- `default_epoch() -> str` — The graph's default epoch, when it has one: what a write lands in
- `cmd_init(a: argparse.Namespace) -> None` — 
- `cmd_ids(a: argparse.Namespace) -> None` — 
- `cmd_find(a: argparse.Namespace) -> None` — 
- `cmd_entity(a: argparse.Namespace) -> None` — 
- `cmd_alias(a: argparse.Namespace) -> None` — 
- `cmd_relation(a: argparse.Namespace) -> None` — 
- `cmd_neighbors(a: argparse.Namespace) -> None` — 
- `cmd_dump(a: argparse.Namespace) -> None` — 
- `cmd_types(_a: argparse.Namespace) -> None` — The library of entity types: what the graph calls its constructs, the
- `cmd_stats(_a: argparse.Namespace) -> None` — 
- `main() -> None` — 