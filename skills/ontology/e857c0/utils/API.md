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
- `default_epoch() -> str` — The graph's default epoch, when it has one: what a write lands in
- `cmd_init(a: argparse.Namespace) -> None` — 
- `cmd_ids(a: argparse.Namespace) -> None` — 
- `cmd_find(a: argparse.Namespace) -> None` — 
- `cmd_entity(a: argparse.Namespace) -> None` — 
- `cmd_alias(a: argparse.Namespace) -> None` — 
- `cmd_relation(a: argparse.Namespace) -> None` — 
- `cmd_neighbors(a: argparse.Namespace) -> None` — 
- `cmd_dump(a: argparse.Namespace) -> None` — 
- `cmd_stats(_a: argparse.Namespace) -> None` — 
- `main() -> None` — 