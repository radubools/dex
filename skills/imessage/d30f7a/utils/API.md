## `imessage`

Send the operator an iMessage from a task: a finished run, a result worth a look, a blocker.

- `ROUTER_CONFIG` — constant
- `TIMEOUT_S` — constant
- `MAX_CHARS` — constant
- `SCRIPT` — constant
- `operator_number() -> str | None` — The operator's number: DEX_IMESSAGE_TO, else the router config's notify.imessage.
- `send(text: str, to: str | None=None) -> bool` — Send `text`; True once Messages accepted it. Raises when there is no number to send to.
- `main(argv: list[str] | None=None) -> int` — 