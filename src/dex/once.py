"""One tool-less completion for the planner and the router.

Both used to be single Claude Code SDK calls — which is why they could not run
on the models these machines are configured with (the project's default model
is an `oc:` local model on the dexes that run local models). The call now goes
through whichever harness the model lives on:

  claude*     the Claude SDK, as before — system prompt, no tools, and the
              schema's structured output when one is given;
  oc:local/…  `opencode run`, in an isolated config dir (~/.dex/opencode-once)
              with a deny-all agent, so the run stays tool-less like the calls
              it replaces. It answers with text; the caller parses it
              (parse_plan and parse_route already take text).

`agy:` and `codex:` models have no one-shot harness; the call sites keep them
on the planner model, as before.
"""
from __future__ import annotations

import asyncio
import json
import os
from typing import Any

from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, ResultMessage, TextBlock, query

from . import opencode
from .config import Config

ONCE_HOME = opencode.HOME.parent / "opencode-once"
ONCE_AGENT = "dex-once"
AGENT_MD = """---
description: One-shot tool-less completions (planner, router). No tool at all.
mode: primary
permission:
  "*": deny
---

Answer the message directly. Do not use tools.
"""
TIMEOUT_S = 600.0


def _ensure_agent_file() -> None:
    modes = ONCE_HOME / "modes"
    modes.mkdir(parents=True, exist_ok=True)
    f = modes / f"{ONCE_AGENT}.md"
    if not f.is_file() or f.read_text() != AGENT_MD:
        f.write_text(AGENT_MD)


def _local_config_for(model: str) -> str:
    """The inline opencode config for `oc:local/…`: the provider its entry in
    local-models.json describes — the same one a task run is given."""
    entry = opencode._local(model)
    if entry is None:
        raise RuntimeError(
            f"{model}: no entry in {opencode.LOCAL_FILE} — a one-shot on it cannot be configured")
    provider = opencode.local_provider(entry, api_key=opencode.LOCAL_KEY_PREFIX)
    return json.dumps({"provider": {"local": provider}})


def _parse_opencode_jsonl(out: str) -> str:
    texts = []
    for line in out.splitlines():
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if ev.get("type") == "text":
            part = ev.get("part") or {}
            if isinstance(part.get("text"), str):
                texts.append(part["text"])
    return "".join(texts)


async def _opencode_once(model: str, system: str, prompt: str, config: Config) -> tuple[str, Any]:
    if not opencode.is_local(model):
        raise RuntimeError(
            f"{model}: one-shot runs cover Claude models and oc:local/… — an OpenCode Go "
            "one-shot would need the signed-in main config dir")
    binary = opencode.cli()
    if binary is None:
        raise RuntimeError("opencode is not installed — the planner/router cannot run on it")
    _ensure_agent_file()
    env = {
        **os.environ,
        "OPENCODE_CONFIG_DIR": str(ONCE_HOME),
        "OPENCODE_CONFIG_CONTENT": _local_config_for(model),
    }
    proc = await asyncio.create_subprocess_exec(
        str(binary), "run", "--standalone", "--agent", ONCE_AGENT, "--format", "json",
        "-m", model[len(opencode.PREFIX):], f"{system}\n\n---\n\n{prompt}",
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        cwd=str(config.workspace), env=env,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=TIMEOUT_S)
    except asyncio.TimeoutError:
        proc.kill()
        raise RuntimeError(f"opencode run timed out after {TIMEOUT_S:.0f}s")
    if proc.returncode != 0:
        raise RuntimeError(f"opencode run failed: {err.decode(errors='replace')[:300]}")
    return _parse_opencode_jsonl(out.decode(errors="replace")), None


async def _claude_once(model: str, system: str, prompt: str,
                       schema: dict[str, Any] | None, config: Config) -> tuple[str, Any]:
    kwargs: dict[str, Any] = dict(
        system_prompt=system, model=model, tools=[], max_turns=1,
        permission_mode="dontAsk", setting_sources=[], cwd=str(config.workspace),
    )
    if schema:
        kwargs["output_format"] = {"type": "json_schema", "schema": schema}
    chunks: list[str] = []
    structured: Any = None
    async for msg in query(prompt=prompt, options=ClaudeAgentOptions(**kwargs)):
        if isinstance(msg, AssistantMessage):
            chunks.extend(b.text for b in msg.content if isinstance(b, TextBlock))
        elif isinstance(msg, ResultMessage):
            structured = msg.structured_output
    return "".join(chunks), structured


async def one_shot(model: str | None, system: str, prompt: str,
                   schema: dict[str, Any] | None = None,
                   config: Config | None = None) -> tuple[str, Any]:
    """One tool-less completion on the harness `model` lives on.

    Returns (text, structured): the Claude SDK answers with the schema's
    structured output when one is given; the opencode run answers with text.
    """
    cfg = config or Config()
    model = model or cfg.planner_model
    if opencode.is_oc(model):
        return await _opencode_once(model, system, prompt, cfg)
    return await _claude_once(model, system, prompt, schema, cfg)