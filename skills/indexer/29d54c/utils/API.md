## `copy_mail_slice`

Copie manuală a căsuței poștale de pe serverul mail_rag în PostgreSQL-ul local.

- `PSQL` — constant
- `REMOTE` — constant
- `LOCAL` — constant
- `MAILBOX` — constant
- `BATCH` — constant
- `REMOTE_TIMEOUT` — constant
- `run(dsn: str, sql: str, *, timeout_ms: int | None=None) -> str` — o singură interogare, întoarce ieșirea standard (tA).
- `remote(sql: str, *, timeout_ms: int | None=None) -> str` — 
- `local(sql: str) -> str` — 
- `columns(table: str) -> str` — 
- `pipe_copy(select_sql: str, table: str, cols: str, label: str) -> int` — stream `\copy (select) TO STDOUT` de la server -> `\copy ... FROM STDIN` local.
- `main() -> None` — 

## `reembed`

Re-embed-uarea indexului local cu bge-m3 prin shim (studio).

- `DSN` — constant
- `SHIM` — constant
- `MODEL` — constant
- `STATE_DIR` — constant
- `embed_batch(texts: list[str]) -> list[list[float]]` — 
- `main() -> None` — 

## `search`

Căutare semantică în arhiva locală de mailuri, prin daemonul MailRAG.

- `DAEMON` — constant
- `main() -> None` — 

## `topics`

Statistici de topuri din corpusul local de mailuri (prin daemonul MailRAG).

- `DAEMON` — constant
- `main() -> None` — 