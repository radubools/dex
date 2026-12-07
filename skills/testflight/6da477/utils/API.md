## `testflight`

Ship a game to TestFlight: pull its dex assets, build its native web payload, regenerate the

- `CONFIG` — constant
- `class Game` — A game with a native target: its folder under ~/games, its Xcode scheme, and the
- `GAMES` — constant
- `DONE` — constant
- `EXIT` — constant
- `FAILED` — constant
- `class DeployError` — A step failed; the message says which, with the end of its output.
- `PULLED` — constant
- `SKIPPED` — constant
- `deploy_lock(timeout: float=4 * 3600, poll: float=5.0)` — One deploy at a time on this machine, whichever game: they share ~/games/native (its
- `games_root() -> Path` — 
- `game(name: str) -> Game` — 
- `config() -> dict[str, str]` — The App Store Connect key: {key_id, issuer_id, key_path}. Raises DeployError when missing.
- `tool(name: str, *fallbacks: str) -> str` — A command-line tool: PATH, then the usual install places (dex's server PATH is short).
- `pull_assets(name: str, dry_run: bool=False, log: list[str] | None=None) -> list[dict]` — Install the game's validated dex packages (`~/games/tools/pull_dex_assets.py <game>`),
- `build_web(name: str, dry_run: bool=False, log: list[str] | None=None) -> str` — Build the game (vite) and its native payload into native/Resources/<game>/web.
- `xcodegen(dry_run: bool=False, log: list[str] | None=None) -> str` — Regenerate GamesNative.xcodeproj from project.yml.
- `wrapper(scheme: str, cfg: dict[str, str]) -> str` — The `.command` that runs testflight.sh in the GUI session. Environment does not survive
- `follow(logfile: Path, offset: int, scheme: str, timeout: float=3600, poll: float=5.0) -> dict` — Read `logfile` from `offset` until the run uploads (returns {build}) or fails (raises).
- `upload(name: str, dry_run: bool=False, log: list[str] | None=None, timeout: float=3600) -> dict` — Archive, export and upload in the GUI session; waits for the result. Returns {build}.
- `deploy(name: str, pull: bool=True, build: bool=True, dry_run: bool=False, timeout: float=3600) -> dict` — The whole flow for one game: pull assets, build the payload, xcodegen, upload.
- `main(argv: list[str] | None=None) -> int` — 