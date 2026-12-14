"""OpenCode as a task's agent, on the operator's OpenCode Go subscription (design/28).

A task whose model is an OpenCode one (`oc:<model>`) runs the OpenCode CLI,
signed in to the operator's OpenCode account, on a model of the **Go** plan
(provider `opencode-go`) only: the work is paid for by the subscription, as
Claude's and Google's are. OpenCode's pay-as-you-go models (Zen, `opencode/…`)
and every provider reached with an API key are never offered, and API keys
are stripped from its environment.

Each run is one `opencode acp` process: the Agent Client Protocol, JSON-RPC
over stdio. The task's session is `session/new` (or `session/load` to resume
it), each turn a `session/prompt`, an interrupt `session/cancel`, which keeps
the process. `OpencodeClient` turns its updates into the Claude Agent SDK's own
messages, as `codex.CodexClient` does for Codex's app-server, so the runner
drives it with the code it has for Claude.

**Permissions.** dex decides every call. The session runs as `dex-task`, a
primary agent in dex's own OpenCode config directory (never the operator's),
whose plugin (`tools/opencode_gate.js`) hands each call to this task before it
runs; the task's policy answers, given the call as the Claude tool it amounts
to (`shell` is Bash, `edit` is Edit). OpenCode's own approval stays open so
the gate is what decides; a gate that cannot reach dex denies.

**dex's tools** are served over HTTP on the loopback interface from the same
in-process MCP servers a Claude run gets (`antigravity.Bridge`), and named to
OpenCode in `session/new` and `session/load`, so they are connected before the
session's first step.

**Usage.** ACP reports a turn's tokens with its result. OpenCode prices a Go
call at nothing, so dex prices it at the plan's own list rates for that model
(`rates`): that is what the plan's limits are counted in.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shutil
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, AsyncIterator, Callable

from claude_agent_sdk import (
    AssistantMessage,
    PermissionResultAllow,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    ToolPermissionContext,
    ToolResultBlock,
    ToolUseBlock,
    UserMessage,
)

from .antigravity import Bridge

log = logging.getLogger("dex.opencode")

#: How a model id says it runs on OpenCode Go: `oc:qwen3.8-flash`.
PREFIX = "oc:"

#: The plan's provider: the only one dex runs.
PROVIDER = "opencode-go"

#: Listed first, in this order; the rest follow by name.
PREFERRED = ("qwen3.8-flash",)

#: The agent every dex session runs as, and where dex keeps its config.
AGENT = "dex-task"

#: Added to dex's instructions for an OpenCode run with dex's tools: how to call them.
TOOLS_NOTE = """

**dex's own tools are always yours.** Asking the operator, starting a task this
one depends on (`start_task`), a power task for code you may not change
(`start_power_task`), waiting for tasks, a task's status, continuing a task and
the project's threads are dex's MCP server, called as `tools.dex.<name>` inside
`execute`.

**Skills are read with the `read` tool**: each skill's `SKILL.md`, at the path
the skills list in the brief gives."""
HOME = Path(os.environ.get("DEX_OC_HOME", Path.home() / ".dex" / "opencode"))

#: What signs a provider in per call. A Go model never needs one.
API_KEY_PATTERN = re.compile(r"(_API_KEY|_AUTH_TOKEN|^HF_TOKEN)$")

#: OpenCode's tools that are nothing a dex task does (sessions, worktrees,
#: subagents, its browser) and that the policy has no way to judge: refused at
#: the gate with no question to the operator.
REFUSED = re.compile(r"^(question|subagent|skill|browser.*|opencode_.*)$")
#: OpenCode's web search, refused at the gate with this reason rather than asked about.
WEB_SEARCH_REFUSED = ("web search is not available to dex tasks: carry on with what you know, and give a "
                      "cautious range or a 'roughly' where a figure is uncertain")

#: How long a run may print nothing at all before it counts as stalled.
STARTUP_TIMEOUT_S = 150.0
#: The same for a local model: its server may be starting from cold (about three
#: minutes for a 27B), and its first output waits for the whole prompt to be read
#: on this Mac, with other tasks' prompts batched beside it.
LOCAL_STARTUP_TIMEOUT_S = 900.0

#: A turn OpenCode starts by itself when background work it left running ends
#: (a command past its two minutes or run with `background: true`, a subagent):
#: ACP sends no prompt result for it, so it is taken as over once nothing has
#: come for this long with no call under way. A local model can think for a
#: while before its first token.
WOKEN_QUIET_S = float(os.environ.get("DEX_OC_WOKEN_QUIET_S", 30))
LOCAL_WOKEN_QUIET_S = float(os.environ.get("DEX_OC_LOCAL_WOKEN_QUIET_S", 180))
#: How long a local model's request waits in the model router for memory to load it, while
#: other models are busy, before a capacity error: short enough that the load fits in
#: LOCAL_STARTUP_TIMEOUT_S after it.
LOCAL_CAPACITY_WAIT_S = 600.0

#: OpenCode's code tool: a sandbox from which the model calls MCP tools
#: (`tools.dex.ask_user(...)`). Each call it makes comes to the gate itself,
#: so it runs unasked and the panel shows those calls, not it.
CODE_TOOL = "execute"

#: Effort as OpenCode names its variants, least to most.
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh", "max")

#: Models served on this Mac by an OpenAI-compatible server (llama.cpp, or vllm-metal), run
#: through the same OpenCode harness as the Go models and offered beside them:
#: `oc:local/<id>`. Each is listed in LOCAL_FILE as {id, name, url (the
#: server's /v1), served (its model name there), context, output, priced_as
#: (the Go model whose list rates price its tokens; or `cost`, its own rates in dollars per
#: million tokens, {"input", "output"} and optionally "cache_read" and "cache_write",
#: which otherwise cost as input), images (true when its
#: server takes images), and optionally thinking and answer_tokens (see
#: LOCAL_THINKING), effort_fields, and working, tool_output and compaction (see LOCAL_WORKING)}. dex's effort picks the run's variant, which carries its
#: thinking budget and reply cap to the server. An entry with `"effort_fields": true`
#: (a server that reads the OpenAI names, such as Splash) also sends the effort itself as
#: `reasoning_effort` and the budget as `thinking_token_budget`. Offered only while its
#: server answers; a Go sign-in is not needed.
LOCAL = "local/"
LOCAL_FILE = Path(os.environ.get("DEX_LOCAL_MODELS", Path.home() / ".dex" / "local-models.json"))
_LOCAL_UP_TTL = 15.0
#: How long a local model may think in one reply, in tokens, by dex's effort.
#: llama-server ends the thinking there (`thinking_budget_tokens`), adds
#: LOCAL_BUDGET_MESSAGE and lets the model answer: without a budget, a model
#: could deliberate for a whole reply (Qwen3.6 once spent 16,384 tokens drafting
#: a file in its head, 16 times, and never wrote it). An entry's `thinking`
#: overrides levels for that model.
LOCAL_THINKING = {"none": 0, "minimal": 512, "low": 1024, "medium": 2048, "high": 4096, "xhigh": 8192,
                  "max": 12288}
#: What one reply may say once it has thought: about one file or one command.
#: A reply is capped at its thinking budget plus this (`max_completion_tokens`),
#: so a big job is done in steps, a tool call each, rather than in one reply.
#: An entry's `answer_tokens` overrides it.
LOCAL_ANSWER_TOKENS = 8192
LOCAL_BUDGET_MESSAGE = ("\n\nThinking budget reached. Stop deliberating and act now: make the next tool call "
                        "(write the file, run the command), and refine it in later steps.\n")
_local_up: dict[str, tuple[float, bool]] = {}
#: How a local model is asked to work, after dex's instructions: in small steps that each
#: change something, so its context fills with work done rather than with reads and plans,
#: and a compaction (OpenCode's, when the context is full) loses less. An entry's
#: `"working": false` leaves it out.
LOCAL_WORKING = """How to work: in small steps, each one a change you can check.
- Read only what your next change needs: search first (grep, glob), then read the part of a file you need (offset and limit), not whole large files.
- Make each change as soon as you know it: write a first, working version of a file early, then grow it with small edits. Do not draft a whole file, or the whole plan, in your thinking before writing anything.
- One change per reply, then check it (run it, validate it, test it) before the next.
- Keep your thinking short: when you notice you are planning far ahead, stop and make the next tool call."""
#: What one tool result may put in a local model's context (OpenCode's `tool_output`,
#: 2,000 lines and 51,200 bytes by default): the rest is saved to a file it can read in parts.
LOCAL_TOOL_OUTPUT = {"max_lines": 800, "max_bytes": 32768}
#: The recent work a compaction keeps word for word under its summary (OpenCode's
#: `compaction.keep.tokens`), so the session goes on from it rather than from the summary alone.
LOCAL_COMPACTION = {"keep": {"tokens": 30000}}

#: Offered before the plan's list has been read, or when it cannot be.
FALLBACK_MODELS = [
    {"id": "qwen3.8-flash", "name": "Qwen3.8 Flash", "variants": ["none", "low", "medium", "xhigh"],
     "cost": [{"input": 0.15, "output": 0.47, "cache": {"read": 0.016, "write": 0.2}}]},
]


def is_oc(model: str | None) -> bool:
    return bool(model) and str(model).startswith(PREFIX)


def is_local(model: str | None) -> bool:
    """An OpenCode model served on this Mac: `oc:local/<id>` (or `local/<id>`)."""
    bare = str(model or "")
    bare = bare[len(PREFIX):] if bare.startswith(PREFIX) else bare
    return bare.startswith(LOCAL)


def local_models() -> list[dict[str, Any]]:
    """The local models LOCAL_FILE lists, or none."""
    try:
        data = json.loads(LOCAL_FILE.read_text())
    except (OSError, ValueError):
        return []
    return [m for m in data if isinstance(m, dict) and m.get("id") and m.get("url")] if isinstance(data, list) else []


def _local(model_id: str) -> dict[str, Any] | None:
    bare = model_id[len(PREFIX):] if is_oc(model_id) else model_id
    bare = bare[len(LOCAL):] if bare.startswith(LOCAL) else bare
    return next((m for m in local_models() if m["id"] == bare), None)


def local_up(entry: dict[str, Any]) -> bool:
    """Whether the local model's server answers and serves it (checked at most every 15 s)."""
    url = str(entry["url"]).rstrip("/")
    cached = _local_up.get(url + entry["id"])
    if cached and time.time() - cached[0] < _LOCAL_UP_TTL:
        return cached[1]
    import urllib.request
    try:
        with urllib.request.urlopen(f"{url}/models", timeout=2) as r:
            served = {m.get("id") for m in json.loads(r.read()).get("data") or []}
        up = (entry.get("served") or entry["id"]) in served
    except (OSError, ValueError):
        up = False
    _local_up[url + entry["id"]] = (time.time(), up)
    return up


#: dex's model router (scripts/model_router.py): one server for every local model, whose
#: `/v1/models` says which are loaded and which can load now.
ROUTER_URL = os.environ.get("DEX_MODEL_ROUTER", "http://127.0.0.1:8300").rstrip("/")
_ROUTER_TTL = 5.0
_router_cache: tuple[float, dict[str, dict[str, Any]] | None] = (0.0, None)


def router_models() -> dict[str, dict[str, Any]] | None:
    """What the router serves, by every name it answers to: `root` (the model), `loaded`,
    `accepting` (a copy takes a request now), `can_load` (served without waiting for room),
    `ram_gb`. None when the router does not answer (read at most every 5 s)."""
    global _router_cache
    at, cached = _router_cache
    if time.time() - at < _ROUTER_TTL:
        return cached
    import urllib.request
    try:
        with urllib.request.urlopen(f"{ROUTER_URL}/v1/models", timeout=2) as r:
            data = json.loads(r.read()).get("data") or []
        found: dict[str, dict[str, Any]] | None = {
            str(m["id"]): m for m in data if isinstance(m, dict) and m.get("id")}
    except (OSError, ValueError, AttributeError):
        found = None
    _router_cache = (time.time(), found)
    return found


def local_rank(entry: dict[str, Any], record: dict[str, Any] | None = None) -> tuple[Any, ...]:
    """How good a local model is to switch to, best first when sorted: newer release month
    (`released`, YYYY-MM-DD), then Qwen, then MoE (`moe`), then the bigger copy (a more precise
    quantization of the same model)."""
    month = str(entry.get("released") or "")[:7]
    qwen = "qwen" in f"{entry.get('family', '')} {entry['id']} {entry.get('name', '')}".lower()
    return (_desc(month), not qwen, not entry.get("moe", False), -float((record or {}).get("ram_gb") or 0))


def _desc(text: str) -> tuple[int, ...]:
    return tuple(-ord(c) for c in text) + (0,)


def best_local(model: str) -> tuple[str, str | None]:
    """The local model a task configured with `model` runs on now, and why it differs.

    The router makes room only by unloading idle models (none at all unless its config says
    `"evict": true`), so a model that is neither taking requests nor able to load, even after
    that, would wait for busy ones. Then the best model loaded and taking requests runs it instead
    (`local_rank`). Anything else stays as configured: an OpenCode Go model, a local model
    that takes requests or fits, or any model when the router does not answer or nothing else
    is loaded."""
    if not is_local(model):
        return model, None
    served = router_models()
    entry = _local(model)
    if not served or entry is None:
        return model, None
    mine = served.get(entry.get("served") or entry["id"])
    if mine is None or mine.get("can_load"):
        return model, None
    seen: set[str] = set()
    ready = []
    for other in local_models():
        record = served.get(other.get("served") or other["id"])
        if not record or not record.get("accepting") or record.get("root") in seen:
            continue
        seen.add(record.get("root"))
        ready.append((local_rank(other, record), other))
    if not ready:
        return model, None
    best = min(ready, key=lambda r: r[0])[1]
    why = (f"{entry.get('name') or entry['id']} is not loaded and there is no room to load it: "
           f"running on {best.get('name') or best['id']}, which is loaded")
    return PREFIX + LOCAL + best["id"], why


def cli() -> Path | None:
    """`opencode`: DEX_OC_BIN, else on the PATH, else where its installers put it."""
    named = os.environ.get("DEX_OC_BIN")
    if named:
        return Path(named) if Path(named).exists() else None
    found = shutil.which("opencode") or next(
        (str(p) for p in (Path("/opt/homebrew/bin/opencode"), Path.home() / ".opencode" / "bin" / "opencode")
         if p.exists()), None)
    return Path(found) if found else None


def _env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items()
            if not API_KEY_PATTERN.search(k) and not k.startswith(("DEX_OC_", "OPENCODE_"))}


# ------------------------------------------------------------------ models

_models_cache: tuple[float, list[dict[str, Any]]] = (0.0, [])
_MODELS_TTL = 600.0


def _read_models() -> list[dict[str, Any]]:
    binary = cli()
    if binary is None:
        return []
    # OpenCode's background service first: a private server (`--standalone`) answers a one-off
    # request before its providers have loaded, so since OpenCode 2.4 it listed no models at all,
    # and dex then offered only FALLBACK_MODELS and counted the Go plan as signed out.
    for mode in ([], ["--standalone"]):
        try:
            out = subprocess.run([str(binary), "api", *mode, "GET", "/api/model"], capture_output=True, text=True,
                                 timeout=60, env={**_env(), "PWD": str(Path.home())}, cwd=str(Path.home())).stdout
            data = json.loads(out).get("data") or []
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
            continue
        found = [m for m in data if isinstance(m, dict) and m.get("providerID") == PROVIDER
                 and m.get("status", "active") == "active" and (m.get("capabilities") or {}).get("tools", True)]
        if found:
            return found
    return []


def models() -> list[dict[str, Any]]:
    """The Go plan's models, the preferred ones first: `id`, `name`,
    `variants` (effort ids) and `cost` (list rates, per million tokens)."""
    global _models_cache
    cached_at, cached = _models_cache
    if time.time() - cached_at < _MODELS_TTL:
        return cached or FALLBACK_MODELS
    found = [{"id": m["id"], "name": m.get("name") or m["id"],
              "variants": [v.get("id") for v in m.get("variants") or [] if isinstance(v, dict)],
              "cost": m.get("cost") or []} for m in _read_models() if m.get("id")]
    rank = {model_id: i for i, model_id in enumerate(PREFERRED)}
    found.sort(key=lambda m: (rank.get(m["id"], len(rank)), m["name"].lower()))
    _models_cache = (time.time(), found)
    return found or FALLBACK_MODELS


def signed_in() -> bool:
    """Whether OpenCode can reach the Go plan: it lists the plan's models
    only when signed in to an account that has it (`opencode auth login`)."""
    models()
    return bool(_models_cache[1])


def choices() -> list[dict[str, Any]]:
    """The Go models for the picker, each saying whether it can run here."""
    listed = models()
    ready = cli() is not None and signed_in()
    why = None if ready else ("install OpenCode" if cli() is None
                              else "sign in: run `opencode auth login` with an OpenCode Go account")
    go = [{"id": PREFIX + m["id"], "label": m["name"], "note": "OpenCode Go subscription",
           "provider": "opencode", "available": ready, **({"unavailable": why} if why else {})}
          for m in listed]
    local = []
    for m in local_models():
        up = cli() is not None and local_up(m)
        local.append({"id": PREFIX + LOCAL + m["id"], "label": m.get("name") or m["id"],
                      "note": "on this Mac, through OpenCode", "provider": "opencode",
                      "available": up, **({} if up else {"unavailable": "install OpenCode" if cli() is None
                                                         else f"start its server ({m['url']})"})})
    return local + go


def _model(model_id: str) -> dict[str, Any] | None:
    if is_local(model_id):
        # Priced at its own `cost`, else as the Go model it names; it has no variants of its own.
        entry = _local(model_id) or {}
        own = entry.get("cost")
        if isinstance(own, dict) and "input" in own and "output" in own:
            cache = {"read": own.get("cache_read", own["input"]), "write": own.get("cache_write", own["input"])}
            return {"id": entry["id"], "variants": [],
                    "cost": [{"input": own["input"], "output": own["output"], "cache": cache}]}
        priced = next((m for m in models() if m["id"] == entry.get("priced_as")), None)
        return {**priced, "variants": []} if priced else None
    bare = model_id[len(PREFIX):] if is_oc(model_id) else model_id
    return next((m for m in models() if m["id"] == bare), None)


def rates(model_id: str, prompt_tokens: int = 0) -> tuple[float, float, float, float] | None:
    """(input, output, cache read, cache write) in dollars per million tokens,
    at the plan's list price for a prompt this long: a model priced in
    tiers charges a long prompt at the tier it reaches. None when the plan
    gives the model no price."""
    model = _model(model_id) or {}
    tiers = [t for t in model.get("cost") or [] if isinstance(t, dict)]
    if not tiers:
        return None
    chosen = next((t for t in tiers if not t.get("tier")), tiers[0] if tiers else {})
    for tier in tiers:
        size = (tier.get("tier") or {}).get("size")
        if size and prompt_tokens > int(size):
            chosen = tier
    cache = chosen.get("cache") or {}
    number = lambda value: float(value or 0)  # noqa: E731
    return (number(chosen.get("input")), number(chosen.get("output")),
            number(cache.get("read")), number(cache.get("write")))


def local_budgets(entry: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """Per effort, what a reply of this local model may spend: a thinking budget
    and a cap on the whole reply (LOCAL_THINKING, LOCAL_ANSWER_TOKENS)."""
    thinking = {**LOCAL_THINKING, **(entry.get("thinking") or {})}
    answer = int(entry.get("answer_tokens") or LOCAL_ANSWER_TOKENS)
    named = bool(entry.get("effort_fields"))
    return {level: {"thinking_budget_tokens": int(budget), "reasoning_budget_message": LOCAL_BUDGET_MESSAGE,
                    "max_completion_tokens": int(budget) + answer,
                    **({"reasoning_effort": level, "thinking_token_budget": int(budget)} if named else {})}
            for level, budget in thinking.items() if level in EFFORTS}


def local_variant(effort: str | None) -> str:
    """The local variant for dex's effort: every level has one; none set means medium."""
    return effort if effort in LOCAL_THINKING else "medium"


#: The API key dex's runs send the local models, which names the client on the model router's
#: Metrics page (the router checks none): one per project, so its use can be told apart.
LOCAL_KEY_PREFIX = "dex-studio"


def local_api_key(project: str | None) -> str:
    """The key a run of `project` sends the local models: "dex-studio-<project>"."""
    return f"{LOCAL_KEY_PREFIX}-{project}" if project else LOCAL_KEY_PREFIX


def local_provider(entry: dict[str, Any], api_key: str = LOCAL_KEY_PREFIX,
                   task_id: str | int | None = None) -> dict[str, Any]:
    """OpenCode's config for a local model's server: an OpenAI-compatible provider.

    `temperature: false` keeps OpenCode from sending one, so the server's own
    default applies. A model listed with `"images": true` (its server loads a
    vision projector) takes images: OpenCode then sends attached images to it.
    Its variants, one per effort, put the thinking budget and the reply cap in
    every request's body (`local/<id>#<effort>`). Every request asks the model
    router (scripts/model_router.py) to wait up to LOCAL_CAPACITY_WAIT_S for room
    to load the model, rather than fail at once while other models hold the memory,
    and carries `api_key` (see local_api_key), by which the router counts the run's project, and
    the task's id as `X-Task-Id`, which the router logs with the request (its /api/tasks sums them)."""
    images = bool(entry.get("images"))
    headers = {"X-Capacity-Wait": f"{LOCAL_CAPACITY_WAIT_S:g}"}
    if task_id is not None and str(task_id):
        headers["X-Task-Id"] = str(task_id)
    budgets = local_budgets(entry)
    return {"npm": "@ai-sdk/openai-compatible", "name": "Local",
            "options": {"baseURL": str(entry["url"]).rstrip("/"), "apiKey": api_key,
                        "headers": headers},
            "models": {entry["id"]: {
                "id": entry.get("served") or entry["id"], "name": entry.get("name") or entry["id"],
                "tool_call": True, "reasoning": True, "temperature": False, "attachment": images,
                "modalities": {"input": ["text", "image"] if images else ["text"], "output": ["text"]},
                "limit": {"context": int(entry.get("context") or 65536),
                          "output": max(b["max_completion_tokens"] for b in budgets.values())},
                "variants": budgets}}}


def variant(model_id: str, effort: str | None) -> str | None:
    """The model's variant for dex's effort: the same one, else the nearest
    below it, else the least above it. None when it has no variants."""
    offered = [v for v in (_model(model_id) or {}).get("variants") or [] if v in EFFORTS]
    if not offered or not effort or effort not in EFFORTS:
        return None
    if effort in offered:
        return effort
    level = EFFORTS.index(effort)
    below = [v for v in offered if EFFORTS.index(v) < level]
    return max(below, key=EFFORTS.index) if below else min(offered, key=EFFORTS.index)


# ---------------------------------------------------------------- install


def install() -> None:
    """Write dex's OpenCode config directory: the `dex-task` agent and its gate.

    Rewritten only when they differ, and by rename, so a running session never
    reads a file half written. The operator's own config is never read by a dex
    session, nor this one by theirs.
    """
    files = {
        HOME / "modes" / f"{AGENT}.md": "\n".join([
            "---",
            "description: A task started by dex. Every tool call is decided by dex.",
            "mode: primary",
            "permission:",
            # dex's gate decides each call; OpenCode's own approval stays open,
            # since nobody could answer it.
            '  "*": allow',
            "  read: allow",
            "  external_directory: allow",
            # Asking goes through dex's ask_user; the rest are not task work.
            "  question: deny",
            "  subagent: deny",
            "  skill: deny",
            "  browser: deny",
            "---",
            "",
        ]),
        HOME / "plugins" / "dex-gate.js": (Path(__file__).parent / "tools" / "opencode_gate.js").read_text(),
    }
    changed = False
    for path, text in files.items():
        if path.exists() and path.read_text() == text:
            continue
        path.parent.mkdir(parents=True, exist_ok=True)
        staged = path.with_name(f".{path.name}.{os.getpid()}")
        staged.write_text(text)
        staged.replace(path)
        changed = True
    if changed:
        _warm()


def _warm() -> None:
    """Load the config once after it changes. OpenCode's first start after a
    plugin file changes can hang before its server answers; a run that
    follows a load does not."""
    binary = cli()
    if binary is None:
        return
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run([str(binary), "debug", "agents", "--standalone"], capture_output=True, timeout=30,
                       env={**_env(), "OPENCODE_CONFIG_DIR": str(HOME), "PWD": str(Path.home())}, cwd=str(Path.home()))


# ------------------------------------------------------------- tool shapes


def _path(args: dict[str, Any], *keys: str, cwd: Path) -> str | None:
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value:
            return str(value if Path(value).is_absolute() else cwd / value)
    return None


def claude_shape(name: str | None, args: Any, cwd: Path, servers: tuple[str, ...] = ("dex",)
                 ) -> tuple[str, dict[str, Any]]:
    """An OpenCode tool call as (Claude tool name, Claude-shaped input).

    An MCP tool is `<server>_<tool>` to OpenCode, so the servers dex serves
    are what tell one from a built-in tool.
    """
    args = args if isinstance(args, dict) else {}
    if name == "shell":
        shaped: dict[str, Any] = {"command": str(args.get("command") or "")}
        if args.get("workdir"):
            shaped["cwd"] = _path(args, "workdir", cwd=cwd)
        if args.get("description"):
            shaped["description"] = str(args["description"])
        return "Bash", shaped
    if name == "write":
        return "Write", {"file_path": _path(args, "path", "filePath", cwd=cwd), "content": args.get("content", "")}
    if name == "edit":
        return "Edit", {"file_path": _path(args, "path", "filePath", cwd=cwd),
                        "old_string": args.get("oldString", ""), "new_string": args.get("newString", ""),
                        **({"replace_all": True} if args.get("replaceAll") else {})}
    if name == "read":
        return "Read", {"file_path": _path(args, "path", "filePath", cwd=cwd) or ""}
    if name == "glob":
        return "Glob", {"pattern": str(args.get("pattern") or "*"), "path": _path(args, "path", cwd=cwd) or str(cwd)}
    if name == "grep":
        return "Grep", {"pattern": str(args.get("pattern") or ""), "path": _path(args, "path", cwd=cwd) or str(cwd),
                        **({"glob": args["include"]} if args.get("include") else {})}
    if name == "webfetch":
        return "WebFetch", {"url": str(args.get("url") or ""), "prompt": ""}
    if name == "websearch":
        return "WebSearch", {"query": str(args.get("query") or "")}
    for server in servers:
        if name and name.startswith(server + "_"):
            return f"mcp__{server}__{name[len(server) + 1:]}", dict(args)
    # Something dex has no Claude name for: the policy asks the operator.
    return f"oc:{name or 'tool'}", dict(args)


def reverse_shape(name: str, updated: dict[str, Any], shaped: dict[str, Any],
                  call: dict[str, Any]) -> dict[str, Any] | None:
    """A policy's `updated_input` back in the tool's own OpenCode shape.

    The inverse of `claude_shape`: each key the policy changed or added goes
    back to the OpenCode argument it was shaped from (a path to whichever of
    `path`/`filePath` the call itself used, so OpenCode reads the rewrite),
    applied over the original call, which keeps every argument the shaped
    input never saw; one the policy dropped takes its argument with it, so
    what runs is what the policy allowed. `None` when a key has no OpenCode
    field to go to — WebFetch's synthetic `prompt`, a field the tool does not
    take — and the gate denies rather than runs a call the policy did not
    allow."""
    # MCP tools and the ones dex has no name for are shaped as they came,
    # so their updates go back as they came, whatever the policy added.
    if name.startswith(("mcp__", "oc:")):
        return dict(updated)
    path_key = next((key for key in ("path", "filePath") if key in call), "path")
    fields: dict[str, dict[str, str]] = {
        "Bash": {"command": "command", "cwd": "workdir", "description": "description"},
        "Write": {"file_path": path_key, "content": "content"},
        "Edit": {"file_path": path_key, "old_string": "oldString",
                 "new_string": "newString", "replace_all": "replaceAll"},
        "Read": {"file_path": path_key},
        "Glob": {"pattern": "pattern", "path": "path"},
        "Grep": {"pattern": "pattern", "path": "path", "glob": "include"},
        "WebFetch": {"url": "url"},
        "WebSearch": {"query": "query"},
    }
    back = fields.get(name)
    if back is None:
        return None
    args = dict(call)
    for key, value in updated.items():
        if key in back:
            if key not in shaped or value != shaped[key]:
                args[back[key]] = value
            # Unchanged: the argument the call came with stays as it was.
        elif name == "WebFetch" and key == "prompt":
            if value != shaped.get("prompt"):
                return None  # dex made this key up; OpenCode has no field for it
        else:
            # A field the tool does not have: nothing to send it back as.
            return None
    for key in shaped:
        if key not in updated and key in back:
            args.pop(back[key], None)
    return args


def _claude_usage(tokens: Any) -> dict[str, Any] | None:
    """OpenCode's token counts under the names dex's pricing reads."""
    if not isinstance(tokens, dict):
        return None
    cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
    count = lambda value: int(value or 0)  # noqa: E731
    return {
        "input_tokens": count(tokens.get("input")),
        "output_tokens": count(tokens.get("output")) + count(tokens.get("reasoning")),
        "cache_read_input_tokens": count(cache.get("read")),
        "cache_creation_input_tokens": count(cache.get("write")),
        "output_tokens_details": {"thinking_tokens": count(tokens.get("reasoning"))},
    }


def _add_usage(total: dict[str, Any], usage: dict[str, Any]) -> None:
    for key, value in usage.items():
        if isinstance(value, dict):
            _add_usage(total.setdefault(key, {}), value)
        else:
            total[key] = total.get(key, 0) + value


# ----------------------------------------------------------------- client


class OpencodeError(RuntimeError):
    pass


class OpencodeClient:
    """`ClaudeSDKClient`'s interface, over OpenCode's ACP server (`opencode acp`).

    Takes the `ClaudeAgentOptions` the Claude run is built with and reads what
    applies: the directory, the model and effort, the appended system prompt,
    the permission callback, dex's MCP servers, the session to resume and the
    environment. Yields Claude SDK messages: text and reasoning as
    `StreamEvent`s as they arrive, each tool call as an `AssistantMessage`
    with its `ToolUseBlock` and its outcome as a `UserMessage`, the turn's
    tokens as an `AssistantMessage` with usage, and one `ResultMessage` per
    turn.

    One `opencode acp` process serves the task's whole run: JSON-RPC over
    stdio (the Agent Client Protocol). A session is `session/new`, or
    `session/load` to resume one, with dex's MCP servers named in it, so they
    are connected before the first step; each turn is a `session/prompt`, and
    an interrupt is `session/cancel`, which keeps the process and the session.
    """

    def __init__(self, options: Any, *, notice: Callable[[str], None] | None = None,
                 project: str | None = None, task_id: str | int | None = None) -> None:
        self.options = options
        #: The task's project, named by the key a local model is sent (local_api_key).
        self.project = project
        #: The task, named to the model router on every local request (X-Task-Id).
        self.task_id = task_id
        self.cwd = Path(options.cwd or ".")
        self.model = str(options.model)[len(PREFIX):] if is_oc(options.model) else str(options.model)
        self.effort = getattr(options, "effort", None)
        self.decide = options.can_use_tool
        self.notice = notice or (lambda _text: None)
        system = options.system_prompt
        self.system = system.get("append", "") if isinstance(system, dict) else (system or "")
        self.session: str | None = options.resume
        servers = options.mcp_servers if isinstance(options.mcp_servers, dict) else {}
        if self.system and servers:
            self.system += TOOLS_NOTE
        local = _local(self.model) if is_local(self.model) else None
        if local and local.get("working", True):
            self.system = (self.system + "\n\n" if self.system else "") + LOCAL_WORKING
        # A local model's requests go through this run's bridge, which streams
        # its reasoning and text into dex as they arrive, with the proxy's
        # machine readings; ACP's own chunks of them are then not shown twice.
        entry = _local(self.model) if is_local(self.model) else None
        self._bridge = Bridge(servers, self._gate,
                              relay=(str(entry["url"]), self._stream) if entry else None)
        #: The streamed block open now, (kind, index), and the ACP message it belongs to.
        self._stream_block: tuple[str, int] | None = None
        self._stream_message: str | None = None
        self._streamed_text = False
        self._streamed_thinking = False
        self._servers = tuple(sorted(self._bridge.servers, key=len, reverse=True))
        self._proc: asyncio.subprocess.Process | None = None
        self._readers: list[asyncio.Task[Any]] = []
        self._stderr: list[str] = []
        #: JSON-RPC requests waiting for their answer, by id.
        self._pending: dict[int, asyncio.Future[Any]] = {}
        self._seq = 0
        #: The session this process has open and configured, if any.
        self._open_session: str | None = None
        #: While `session/load` replays the session's history: not shown again.
        self._loading = False
        #: Whether anything came from the agent since the turn's prompt went in.
        self._heard = False
        self._turn: asyncio.Task[Any] | None = None
        self._messages: asyncio.Queue[Any] = asyncio.Queue()
        self._first_prompt = not options.resume
        self._in_turn = False
        self._interrupted = False
        self._turn_started = 0.0
        self._steps = 0
        self._index = 0
        self._error: str | None = None
        self._response: list[str] = []
        self._response_message: str | None = None
        self._turn_usage: dict[str, Any] = {}
        #: The model calls of this turn (ACP message ids), counted as its steps.
        self._message_ids: set[str] = set()
        #: Model calls whose tokens have been counted, by message id.
        self._counted: set[str] = set()
        #: Calls shown when the gate saw them, waiting for their outcome; every
        #: call shown; how many calls each code tool's run has made; the calls
        #: dex allowed at the gate; and each call ACP told of, its tool and input.
        self._open_tools: set[str] = set()
        self._shown: set[str] = set()
        self._calls: dict[str, int] = {}
        self._allowed: set[str] = set()
        self._acp_calls: dict[str, dict[str, Any]] = {}
        self._announced = False
        #: Background work still running, by id: what it is, its process id
        #: (a command's) and whether it is a subagent; oldest first.
        self._background: dict[str, dict[str, Any]] = {}
        #: The turn under way is one OpenCode started itself (see WOKEN_QUIET_S).
        self._woken = False
        self._woken_watch: asyncio.Task[Any] | None = None
        self._last_update = 0.0

    @property
    def _startup_timeout(self) -> float:
        return LOCAL_STARTUP_TIMEOUT_S if is_local(self.model) else STARTUP_TIMEOUT_S

    @property
    def acp_model(self) -> str:
        """The model as OpenCode's ACP names it: `local/<id>`, else the Go plan's."""
        return self.model if is_local(self.model) else f"{PROVIDER}/{self.model}"

    @property
    def acp_effort(self) -> str | None:
        """The model's variant for this effort (a local model's carries its thinking budget)."""
        return local_variant(self.effort) if is_local(self.model) else variant(self.model, self.effort)

    @property
    def model_ref(self) -> str:
        chosen = self.acp_effort
        return self.acp_model + (f"#{chosen}" if chosen else "")

    # -------------------------------------------------------------- lifecycle

    async def __aenter__(self) -> "OpencodeClient":
        if cli() is None:
            raise OpencodeError("OpenCode is not installed: brew install opencode")
        await asyncio.to_thread(install)
        await self._bridge.start()
        return self

    async def __aexit__(self, *_exc: Any) -> None:
        await self._end_process()
        await self._bridge.stop()

    def _config(self) -> str:
        """The process's inline config: the local provider when the model is a
        local one. dex's MCP servers are named per session (`_mcp_servers`)."""
        config: dict[str, Any] = {}
        entry = _local(self.model) if is_local(self.model) else None
        if entry:
            provider = local_provider(entry, local_api_key(self.project), self.task_id)
            if self._bridge.relay and self._bridge.port:
                provider["options"]["baseURL"] = self._bridge.url("llm")
            config["provider"] = {"local": provider}
            config["tool_output"] = {**LOCAL_TOOL_OUTPUT, **(entry.get("tool_output") or {})}
            config["compaction"] = {**LOCAL_COMPACTION, **(entry.get("compaction") or {})}
        return json.dumps(config)

    def _mcp_servers(self) -> list[dict[str, Any]]:
        return [{"type": "http", "name": name, "url": self._bridge.url(f"mcp/{name}"), "headers": []}
                for name in self._bridge.servers]

    def _command(self) -> tuple[list[str], dict[str, str]]:
        env = _env()
        env.update({k: v for k, v in (self.options.env or {}).items() if not API_KEY_PATTERN.search(k)})
        env.update({"OPENCODE_CONFIG_DIR": str(HOME), "OPENCODE_CONFIG_CONTENT": self._config(),
                    "DEX_OC_GATE": self._bridge.url("gate"),
                    # OpenCode takes its directory from PWD, not the process's.
                    "PWD": str(self.cwd)})
        return [str(cli()), "acp"], env

    async def _start(self) -> None:
        args, env = self._command()
        self._stderr = []
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=str(self.cwd), env=env, start_new_session=True,
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            limit=64 * 1024 * 1024,
        )
        self._proc = proc
        self._open_session = None
        self._readers = [asyncio.create_task(self._read(proc), name="dex-opencode-acp"),
                         asyncio.create_task(self._read_stderr(proc), name="dex-opencode-stderr")]
        await self._request("initialize", {"protocolVersion": 1, "clientCapabilities": {
            "fs": {"readTextFile": False, "writeTextFile": False}, "terminal": False}},
            timeout=self._startup_timeout)

    async def _end_process(self) -> None:
        proc, self._proc = self._proc, None
        self._open_session = None
        if proc is not None and proc.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                os.killpg(proc.pid, signal.SIGINT)
            try:
                await asyncio.wait_for(proc.wait(), 10)
            except TimeoutError:
                with contextlib.suppress(ProcessLookupError):
                    os.killpg(proc.pid, signal.SIGKILL)
                await proc.wait()
        readers, self._readers = self._readers, []
        for reader in readers:
            if reader is not asyncio.current_task():
                reader.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await reader
        self._fail_pending("OpenCode was stopped")

    def _fail_pending(self, why: str) -> None:
        pending, self._pending = self._pending, {}
        for future in pending.values():
            if not future.done():
                future.set_exception(OpencodeError(why))

    # ------------------------------------------------------------ JSON-RPC

    def _write(self, message: dict[str, Any]) -> None:
        proc = self._proc
        if proc is None or proc.stdin is None or proc.returncode is not None:
            raise OpencodeError("OpenCode is not running")
        proc.stdin.write((json.dumps({"jsonrpc": "2.0", **message}) + "\n").encode())

    async def _request(self, method: str, params: dict[str, Any], *, timeout: float | None = None) -> dict[str, Any]:
        self._seq += 1
        request_id = self._seq
        future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()
        self._pending[request_id] = future
        try:
            self._write({"id": request_id, "method": method, "params": params})
            assert self._proc is not None and self._proc.stdin is not None
            await self._proc.stdin.drain()
            reply = await (asyncio.wait_for(future, timeout) if timeout else future)
        finally:
            self._pending.pop(request_id, None)
        if "error" in reply:
            error = reply["error"] if isinstance(reply["error"], dict) else {"message": str(reply["error"])}
            data = error.get("data")
            detail = data.get("message") if isinstance(data, dict) and data.get("message") else ""
            raise OpencodeError(f"OpenCode: {detail or error.get('message') or error} ({method})")
        return reply.get("result") or {}

    async def _notify(self, method: str, params: dict[str, Any]) -> None:
        self._write({"method": method, "params": params})
        assert self._proc is not None and self._proc.stdin is not None
        await self._proc.stdin.drain()

    async def _read(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stdout is not None
        while line := await proc.stdout.readline():
            try:
                message = json.loads(line)
            except ValueError:
                continue
            try:
                if "method" in message and "id" in message:
                    await self._answer(message)
                elif "method" in message:
                    params = message.get("params") or {}
                    if message["method"] == "session/update" and not self._loading:
                        self._update(params.get("update") or {})
                elif "id" in message:
                    future = self._pending.get(message["id"])
                    if future is not None and not future.done():
                        future.set_result(message)
            except Exception:
                log.exception("could not handle an OpenCode message")
        await proc.wait()
        if proc is self._proc:
            self._open_session = None
            tail = self._stderr[-1] if self._stderr else ""
            self._fail_pending(tail or f"OpenCode exited ({proc.returncode})")

    async def _read_stderr(self, proc: asyncio.subprocess.Process) -> None:
        assert proc.stderr is not None
        while line := await proc.stderr.readline():
            text = line.decode(errors="replace").rstrip()
            if text:
                self._stderr = [*self._stderr[-50:], text]
                if self.options.stderr is not None and not text.startswith("timestamp="):
                    with contextlib.suppress(Exception):
                        self.options.stderr(text)

    async def _answer(self, message: dict[str, Any]) -> None:
        """A request from OpenCode. Only permission is answered: dex's gate has
        decided each call before OpenCode asks (its agent allows everything),
        so a call the gate allowed is allowed, and any other is put to the gate."""
        request_id, params = message["id"], message.get("params") or {}
        if message["method"] != "session/request_permission":
            self._write({"id": request_id, "error": {"code": -32601, "message": "not supported by dex"}})
            return
        call = params.get("toolCall") if isinstance(params.get("toolCall"), dict) else {}
        options = [o for o in params.get("options") or [] if isinstance(o, dict)]
        call_id = str(call.get("toolCallId") or "")
        allowed = call_id in self._allowed
        if not allowed:
            known = self._acp_calls.get(call_id, {})
            verdict = await self._gate({"tool": call.get("name") or known.get("name"), "id": call_id,
                                        "input": call.get("rawInput") or known.get("input") or {}})
            allowed = verdict.get("decision") == "allow"
        kind = "allow_once" if allowed else "reject_once"
        chosen = next((o["optionId"] for o in options if o.get("kind") == kind), None)
        outcome = {"outcome": "selected", "optionId": chosen} if chosen else {"outcome": "cancelled"}
        self._write({"id": request_id, "result": {"outcome": outcome}})

    # ---------------------------------------------------- the SDK's interface

    async def _session(self) -> None:
        """This process, with the task's session open on the right model and agent."""
        if self._proc is None or self._proc.returncode is not None:
            await self._start()
        if self._open_session and self._open_session == self.session:
            return
        params = {"cwd": str(self.cwd), "mcpServers": self._mcp_servers()}
        if self.session:
            # Its history comes back as updates first: already on record, not shown again.
            self._loading = True
            try:
                opened = await self._request("session/load", {"sessionId": self.session, **params},
                                             timeout=self._startup_timeout)
            finally:
                self._loading = False
        else:
            opened = await self._request("session/new", params, timeout=self._startup_timeout)
            self.session = str(opened["sessionId"])
        await self._configure(opened.get("configOptions") or [])
        self._open_session = self.session
        if not self._announced:
            self._announced = True
            self._messages.put_nowait(SystemMessage(subtype="init", data={
                "session_id": self.session, "model": PREFIX + self.model, "provider": "opencode"}))

    async def _configure(self, offered: list[dict[str, Any]]) -> None:
        """The session's model (the Go plan's, or a local one), its effort, and dex's agent."""
        def values(options: list[dict[str, Any]], key: str) -> set[str]:
            entry = next((o for o in options if o.get("id") == key), {})
            return {str(v.get("value")) for v in entry.get("options") or [] if isinstance(v, dict)}

        if self.acp_model not in values(offered, "model"):
            raise OpencodeError(f"OpenCode does not offer {self.acp_model}")
        settings = await self._request("session/set_config_option", {
            "sessionId": self.session, "configId": "model", "value": self.acp_model})
        offered = settings.get("configOptions") or offered
        chosen = self.acp_effort
        if chosen and chosen in values(offered, "effort"):
            await self._request("session/set_config_option", {
                "sessionId": self.session, "configId": "effort", "value": chosen})
        await self._request("session/set_config_option", {
            "sessionId": self.session, "configId": "mode", "value": AGENT})

    async def query(self, prompt: str) -> None:
        """Start a turn. Its messages, and its result, arrive on the stream."""
        if self._turn is not None and not self._turn.done():
            await self.interrupt()
        if self._first_prompt and self.system:
            # OpenCode keeps its own system prompt, which is what teaches the
            # model its tools; dex's part goes in front of the first message.
            prompt = f"<dex-instructions>\n{self.system}\n</dex-instructions>\n\n{prompt}"
        self._first_prompt = False
        if self._woken and self._in_turn:
            self._finish_turn(error=None)
        self._in_turn, self._interrupted, self._woken = True, False, False
        self._turn_started, self._steps = time.time(), 0
        self._error, self._response, self._turn_usage = None, [], {}
        self._response_message = None
        self._message_ids = set()
        self._turn = asyncio.create_task(self._run_turn(prompt), name="dex-opencode-turn")

    async def _run_turn(self, prompt: str) -> None:
        try:
            await self._session()
            reply = await self._prompt(prompt)
        except (OpencodeError, OSError, TimeoutError) as exc:
            error: str | None = str(exc) or type(exc).__name__
        else:
            self._turn_tokens(reply.get("usage"))
            stop = reply.get("stopReason")
            error = None if stop in (None, "end_turn") else (
                "interrupted" if stop == "cancelled" else f"OpenCode stopped: {stop}")
        if self._interrupted:
            return  # `interrupt` ends the turn
        self._finish_turn(error=self._error or error)

    async def _prompt(self, prompt: str, *, retried: bool = False) -> dict[str, Any]:
        """One `session/prompt`. OpenCode has been seen to stall before its
        server answers, with nothing said, now and then: a turn that hears
        nothing at all for the startup timeout is started once more, on a new
        process that resumes the session."""
        self._heard = False
        sent = asyncio.ensure_future(self._request("session/prompt", {
            "sessionId": self.session, "prompt": [{"type": "text", "text": prompt}]}))
        deadline = time.monotonic() + self._startup_timeout
        while True:
            done, _ = await asyncio.wait({sent}, timeout=min(5.0, self._startup_timeout))
            if done:
                return sent.result()
            if self._heard or time.monotonic() < deadline:
                continue
            sent.cancel()
            if retried or self._interrupted:
                raise OpencodeError(f"OpenCode said nothing for {self._startup_timeout:.0f}s")
            self.notice("OpenCode did not start; starting it again.")
            await self._end_process()
            await self._session()
            return await self._prompt(prompt, retried=True)

    async def interrupt(self) -> None:
        """Stop the turn under way: `session/cancel`; the process and the session stay."""
        if not self._in_turn:
            return
        self._interrupted = True
        turn = self._turn
        try:
            if self.session and self._proc is not None and self._proc.returncode is None:
                await self._notify("session/cancel", {"sessionId": self.session})
            if turn is not None and turn is not asyncio.current_task():
                await asyncio.wait_for(asyncio.shield(turn), 15)
        except (OpencodeError, OSError, TimeoutError):
            await self._end_process()
        self._finish_turn(error="interrupted")

    async def receive_messages(self) -> AsyncIterator[Any]:
        while True:
            message = await self._messages.get()
            if isinstance(message, BaseException):
                raise message
            yield message

    async def receive_response(self) -> AsyncIterator[Any]:
        async for message in self.receive_messages():
            yield message
            if isinstance(message, ResultMessage):
                return

    # --------------------------------------------------------------- the gate

    async def _gate(self, payload: dict[str, Any]) -> dict[str, Any]:
        verdict = await self._judge(payload)
        if verdict.get("decision") == "allow" and payload.get("id"):
            self._allowed.add(str(payload["id"]))
        return verdict

    async def _judge(self, payload: dict[str, Any]) -> dict[str, Any]:
        """The plugin's question: may this call run? The policy answers.

        The stream shows a call only once it has finished, so the call is
        shown from here, as it starts.
        """
        tool = str(payload.get("tool") or "")
        call = payload.get("input") if isinstance(payload.get("input"), dict) else {}
        tool_id = str(payload.get("id") or f"oc-{time.time()}")
        if tool == CODE_TOOL:
            return {"decision": "allow", "reason": "dex policy: each call it makes is asked about"}
        if tool_id in self._open_tools or tool_id in self._shown:
            # A call from inside the code tool carries that tool's id.
            self._calls[tool_id] = self._calls.get(tool_id, 0) + 1
            tool_id = f"{tool_id}.{self._calls[tool_id]}"
        if REFUSED.match(tool):
            return {"decision": "deny", "reason": f"dex tasks do not use {tool}"}
        if tool == "websearch":
            # Its policy answer is to ask the operator, and a run with nobody to ask ended
            # instead (three Romans stories, 2026-11-27): refused here, the agent carries on.
            return {"decision": "deny", "reason": WEB_SEARCH_REFUSED}
        if tool == "patch":
            # One call for many files, which the policy judges one at a time.
            return {"decision": "deny", "reason": "use the edit or write tool instead of patch"}
        name, shaped = claude_shape(tool, call, self.cwd, self._servers)
        self._tool_use(tool_id, name, shaped)
        context = ToolPermissionContext(signal=None, suggestions=[], tool_use_id=tool_id, title=name)
        decision = await self.decide(name, shaped, context)
        if not isinstance(decision, PermissionResultAllow):
            return {"decision": "deny", "reason": getattr(decision, "message", "") or "dex does not allow this"}
        updated = decision.updated_input
        if updated not in (None, shaped):
            # Any change the policy made — added, changed, or dropped — goes
            # back into the tool's own shape, and what runs is what it allowed.
            forwarded = reverse_shape(name, updated, shaped, call)
            if forwarded is None:
                log.warning("policy rewrote %s in a way OpenCode's %s has no field for", name, tool)
                return {"decision": "deny", "reason": "dex would only allow this changed, which it cannot do here"}
            return {"decision": "allow", "reason": "dex policy", "input": forwarded}
        return {"decision": "allow", "reason": "dex policy"}

    # ------------------------------------------------------------ the stream

    def _event(self, event: dict[str, Any]) -> None:
        self._messages.put_nowait(StreamEvent(
            uuid=f"oc-{self.session}-{self._turn_started}", session_id=self.session or "", event=event))

    def _stream(self, kind: str, delta: Any = "") -> None:
        """A local model's tokens as they arrive (the bridge's relay): reasoning
        and text, each as a streamed block, closed when its reply ends. The
        proxy's machine snapshot (power, DRAM, GPU, tokens per second) goes to
        the runner as a `machine` system message."""
        if kind == "machine":
            if isinstance(delta, dict):
                self._messages.put_nowait(SystemMessage(subtype="machine", data=delta))
            return
        if kind in ("start", "end"):
            self._close_stream()
            if kind == "start":
                # A new model request: the runner times each one as a call,
                # including those that report no usage (compacting the session).
                self._messages.put_nowait(SystemMessage(subtype="model_request", data={}))
            return
        want = "thinking" if kind == "reasoning" else "text"
        if self._stream_block and self._stream_block[0] != want:
            self._close_stream()
        if self._stream_block is None:
            self._index += 1
            self._stream_block = (want, self._index)
            self._event({"type": "content_block_start", "index": self._index, "content_block": {"type": want}})
        self._event({"type": "content_block_delta", "index": self._stream_block[1],
                     "delta": {"type": "thinking_delta", "thinking": delta} if want == "thinking"
                     else {"type": "text_delta", "text": delta}})
        if want == "text":
            self._streamed_text = True
        else:
            self._streamed_thinking = True

    def _close_stream(self) -> None:
        if self._stream_block is not None:
            self._event({"type": "content_block_stop", "index": self._stream_block[1]})
            self._stream_block = None

    def _tool_use(self, tool_id: str, name: str, shaped: dict[str, Any]) -> None:
        if tool_id in self._open_tools:
            return
        self._open_tools.add(tool_id)
        self._shown.add(tool_id)
        self._messages.put_nowait(AssistantMessage(
            content=[ToolUseBlock(id=tool_id, name=name, input=shaped)], model=PREFIX + self.model))

    def _tool_result(self, tool_id: str, output: str, *, ok: bool) -> None:
        if tool_id not in self._open_tools:
            return
        self._open_tools.discard(tool_id)
        self._messages.put_nowait(UserMessage(content=[ToolResultBlock(
            tool_use_id=tool_id, content=output, is_error=not ok)]))

    def _usage(self, message_id: str, tokens: Any) -> None:
        """One model call's tokens, as Claude reports them per message: the
        runner files them by hour and skill (task_usage) and prices them."""
        usage = _claude_usage(tokens)
        if not message_id or message_id in self._counted or not usage:
            return
        self._counted.add(message_id)
        self._steps += 1
        _add_usage(self._turn_usage, usage)
        self._messages.put_nowait(AssistantMessage(
            content=[], model=PREFIX + self.model, usage=usage, message_id=f"oc-{message_id}"))

    def _chunk(self, kind: str, text: str, message_id: str) -> None:
        """A piece of the model's text or reasoning, streamed as it arrives."""
        base = message_id.split(":")[0]
        if base:
            self._message_ids.add(base)
        if kind == "text":
            if base != self._response_message or not self._response:
                self._response.append("")
                self._response_message = base
            self._response[-1] += text
        if self._bridge.relay:
            return  # a local model's tokens are streamed by the bridge
        if message_id != self._stream_message:
            self._close_stream()
            self._stream_message = message_id
        self._stream("reasoning" if kind == "thinking" else "text", text)

    def _update(self, update: dict[str, Any]) -> None:
        """One ACP `session/update`, as the SDK's messages."""
        self._heard = True
        self._last_update = time.monotonic()
        kind = update.get("sessionUpdate")
        if not self._in_turn and kind in ("agent_message_chunk", "agent_thought_chunk", "tool_call"):
            self._wake()
        content = update.get("content") if isinstance(update.get("content"), dict) else {}
        if kind in ("agent_message_chunk", "agent_thought_chunk"):
            if content.get("type") == "text" and content.get("text"):
                self._chunk("text" if kind == "agent_message_chunk" else "thinking",
                            str(content["text"]), str(update.get("messageId") or ""))
            return
        if kind not in ("tool_call", "tool_call_update"):
            return
        call_id = str(update.get("toolCallId") or "")
        known = self._acp_calls.setdefault(call_id, {"name": None, "input": {}})
        if update.get("name"):
            known["name"] = str(update["name"])
        if isinstance(update.get("rawInput"), dict) and update["rawInput"]:
            known["input"] = update["rawInput"]
        if kind == "tool_call":
            self._close_stream()
        status = update.get("status")
        if status not in ("completed", "failed"):
            return
        output = "\n".join(
            str(part["content"].get("text") or "") for part in update.get("content") or []
            if isinstance(part, dict) and isinstance(part.get("content"), dict))
        ok = status == "completed"
        known["done"] = True
        self._backgrounded(call_id, known, update, output)
        if known["name"] == CODE_TOOL:
            # Its calls were shown as they were asked about; they end with it.
            # The gate names them by the code tool's id, or by ids of their own
            # that ACP never announces as calls.
            for inner in [t for t in self._open_tools if t.startswith(call_id + ".") or t == call_id
                          or t.split(".")[0] not in self._acp_calls]:
                self._tool_result(inner, output, ok=ok)
            return
        if call_id not in self._open_tools and call_id not in self._shown:
            # Never gated (refused before it reached the gate, or a tool the
            # gate is not asked about): shown now, as it was called.
            name, shaped = claude_shape(known["name"], known["input"], self.cwd, self._servers)
            self._tool_use(call_id, name, shaped)
        self._tool_result(call_id, output, ok=ok)

    def _backgrounded(self, call_id: str, known: dict[str, Any], update: dict[str, Any], output: str) -> None:
        """Note a call whose work went on in the background: a command OpenCode
        moved there (or started there), a subagent."""
        raw = update.get("rawOutput") if isinstance(update.get("rawOutput"), dict) else {}
        meta = raw.get("metadata") if isinstance(raw.get("metadata"), dict) else {}
        # OpenCode's own notice is the result's first line; the same words further in are
        # what the command printed (a file read that mentions them once held a
        # finished `sed` for a subagent, and its task waited two hours).
        head = output.strip().splitlines()[0][:200].lower() if output.strip() else ""
        running = meta.get("status") == "running" or "moved to the background" in head \
            or "running in the background" in head
        if not running:
            return
        job = str(meta.get("shellID") or meta.get("sessionId") or meta.get("sessionID") or call_id)
        args = known.get("input") or {}
        what = str(args.get("description") or args.get("command") or args.get("prompt")
                   or update.get("title") or known.get("name") or "a job")
        self._background[job] = {
            "what": what.strip().splitlines()[0][:120] if what.strip() else "a job",
            "pid": meta.get("pid") if isinstance(meta.get("pid"), int) else None,
            # A command is never a subagent, whatever OpenCode calls the tool ("Bash", "shell").
            "agent": "shellID" not in meta and "command" not in args
                     and str(known.get("name") or "").lower() not in ("shell", "bash", "execute"),
        }

    def _settle_background(self) -> None:
        """Drop the background work that has ended: commands whose process is
        gone. A woken turn means at least one job ended; when no command can be
        seen to have, it was the oldest subagent."""
        before = len(self._background)
        for job, info in list(self._background.items()):
            pid = info.get("pid")
            if pid is None:
                continue
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                self._background.pop(job, None)
            except OSError:
                pass
        if len(self._background) == before:
            for job, info in list(self._background.items()):
                if info.get("pid") is None:
                    self._background.pop(job, None)
                    break

    def pending_background(self) -> dict[str, str]:
        """Background work still running, id -> what it is (see the runner's
        wait for it)."""
        for job, info in list(self._background.items()):
            pid = info.get("pid")
            if pid is not None:
                with contextlib.suppress(ProcessLookupError):
                    os.kill(pid, 0)
                    continue
                self._background.pop(job, None)
        return {job: info["what"] for job, info in self._background.items()}

    def background_agents(self) -> bool:
        return any(info.get("agent") for info in self._background.values())

    def _wake(self) -> None:
        """OpenCode began a turn of its own: background work ended."""
        self._settle_background()
        for call in self._acp_calls.values():
            call["done"] = True  # the turns before this one are over
        self._in_turn, self._interrupted, self._woken = True, False, True
        self._turn_started, self._steps = time.time(), 0
        self._error, self._response, self._turn_usage = None, [], {}
        self._response_message = None
        self._message_ids = set()
        if self._woken_watch is None or self._woken_watch.done():
            with contextlib.suppress(RuntimeError):  # no loop: nothing to watch with
                self._woken_watch = asyncio.get_running_loop().create_task(
                    self._watch_woken(), name="dex-opencode-woken")

    async def _watch_woken(self) -> None:
        quiet = LOCAL_WOKEN_QUIET_S if is_local(self.model) else WOKEN_QUIET_S
        while self._in_turn and self._woken:
            await asyncio.sleep(min(1.0, quiet / 4))
            calling = any(not c.get("done") for c in self._acp_calls.values()) or self._pending_prompt()
            if not calling and time.monotonic() - self._last_update >= quiet:
                self._steps = max(self._steps, len(self._message_ids))
                self._finish_turn(error=None)

    def _pending_prompt(self) -> bool:
        return self._turn is not None and not self._turn.done()

    def _turn_tokens(self, usage: Any) -> None:
        """The turn's tokens, from the `session/prompt` result (ACP reports them per turn)."""
        if not isinstance(usage, dict):
            return
        count = lambda key: int(usage.get(key) or 0)  # noqa: E731
        tokens = {"input": count("inputTokens"), "output": count("outputTokens"),
                  "reasoning": count("thoughtTokens"),
                  "cache": {"read": count("cachedReadTokens"), "write": count("cachedWriteTokens")}}
        self._usage(f"{self.session}-{self._turn_started:.3f}", tokens)
        self._steps = max(self._steps, len(self._message_ids))

    def _finish_turn(self, *, error: str | None) -> None:
        if not self._in_turn:
            return
        self._in_turn, self._woken = False, False
        for tool_id in [*self._open_tools]:
            self._tool_result(tool_id, "", ok=error is None)
        took = int((time.time() - self._turn_started) * 1000)
        self._messages.put_nowait(ResultMessage(
            subtype="error" if error else "success", duration_ms=took, duration_api_ms=took,
            is_error=error is not None, num_turns=self._steps, session_id=self.session or "",
            # OpenCode prices a Go call at nothing; the runner's estimate at
            # the plan's own rates (pricing.estimate) stands instead.
            total_cost_usd=None, usage=self._turn_usage or None,
            result=error if error and error != "interrupted" else "\n\n".join(self._response[-1:]),
        ))
