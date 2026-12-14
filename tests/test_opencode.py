"""OpenCode on the Go plan as a task's agent (design/28): its calls as Claude
tools, the gate's decisions, its events as the Claude SDK messages the runner
reads, and its tokens priced at the plan's rates."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from claude_agent_sdk import (
    AssistantMessage,
    PermissionResultAllow,
    PermissionResultDeny,
    ResultMessage,
    StreamEvent,
    SystemMessage,
    ThinkingBlock,
    ToolUseBlock,
    UserMessage,
)

from dex import opencode, pricing
from dex.opencode import OpencodeClient, claude_shape
from dex.usage import counts_for

CWD = Path("/work/task")

MODELS = [
    {"id": "qwen3.8-flash", "name": "Qwen3.8 Flash", "variants": ["none", "low", "medium", "xhigh"],
     "cost": [{"input": 0.15, "output": 0.47, "cache": {"read": 0.016, "write": 0.2}}]},
    {"id": "qwen3.7-plus", "name": "Qwen3.7 Plus", "variants": ["none", "high", "max"],
     "cost": [{"input": 0.4, "output": 1.6, "cache": {"read": 0.04, "write": 0.5}},
              {"tier": {"type": "context", "size": 256000}, "input": 1.2, "output": 4.8,
               "cache": {"read": 0.12, "write": 1.5}}]},
    {"id": "mimo-v2.5", "name": "MiMo V2.5", "variants": [], "cost": []},
    {"id": "beam-free", "name": "Beam Free", "variants": [],
     "cost": [{"input": 0, "output": 0, "cache": {"read": 0, "write": 0}}]},
]


@pytest.fixture(autouse=True)
def _models(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(opencode, "_models_cache", (opencode.time.time(), MODELS))
    # Never the operator's own list of local models.
    monkeypatch.setattr(opencode, "LOCAL_FILE", tmp_path / "no-local-models.json")


def test_calls_become_the_claude_tools_the_policy_knows() -> None:
    assert claude_shape("shell", {"command": "ls", "workdir": "src"}, CWD) == (
        "Bash", {"command": "ls", "cwd": "/work/task/src"})
    assert claude_shape("write", {"path": "a.md", "content": "hi"}, CWD) == (
        "Write", {"file_path": "/work/task/a.md", "content": "hi"})
    assert claude_shape("edit", {"path": "/w/a", "oldString": "x", "newString": "y", "replaceAll": True}, CWD) == (
        "Edit", {"file_path": "/w/a", "old_string": "x", "new_string": "y", "replace_all": True})
    assert claude_shape("read", {"path": "/etc/hosts"}, CWD) == ("Read", {"file_path": "/etc/hosts"})
    assert claude_shape("grep", {"pattern": "def", "include": "*.py"}, CWD) == (
        "Grep", {"pattern": "def", "path": "/work/task", "glob": "*.py"})
    assert claude_shape("webfetch", {"url": "https://x.dev"}, CWD) == ("WebFetch", {"url": "https://x.dev", "prompt": ""})
    # An MCP tool is <server>_<tool>, told apart by the servers dex serves.
    assert claude_shape("dex_ask_user", {"question": "?"}, CWD, ("dex",)) == ("mcp__dex__ask_user", {"question": "?"})
    assert claude_shape("lsp_hover", {}, CWD, ("dex",))[0] == "oc:lsp_hover"


def test_only_the_go_plan_is_offered_preferred_first() -> None:
    picked = opencode.choices()
    assert [c["id"] for c in picked][:1] == ["oc:qwen3.8-flash"]
    assert {c["provider"] for c in picked} == {"opencode"}


def test_effort_picks_the_nearest_variant() -> None:
    assert opencode.variant("oc:qwen3.8-flash", "medium") == "medium"
    assert opencode.variant("oc:qwen3.8-flash", "high") == "medium"
    assert opencode.variant("oc:qwen3.8-flash", "max") == "xhigh"
    assert opencode.variant("oc:qwen3.7-plus", "low") == "none"
    assert opencode.variant("oc:mimo-v2.5", "high") is None


def test_the_plans_models_come_from_the_service_else_a_private_server(monkeypatch: pytest.MonkeyPatch) -> None:
    import json as _json
    go = {"id": "qwen4-max", "providerID": opencode.PROVIDER, "cost": [{"input": 1.5, "output": 4.5}]}
    other = {"id": "Qwen/Qwen4-35B-A3B", "providerID": "huggingface"}
    calls: list[list[str]] = []
    answers = {False: [go, other], True: []}

    def run(args, **_kw):
        calls.append(args)
        return SimpleNamespace(stdout=_json.dumps({"data": answers["--standalone" in args]}))

    monkeypatch.setattr(opencode, "cli", lambda: Path("/opt/homebrew/bin/opencode"))
    monkeypatch.setattr(opencode.subprocess, "run", run)
    assert opencode._read_models() == [go]
    assert "--standalone" not in calls[0] and len(calls) == 1
    # No background service (or it lists no Go models): a private server.
    answers.update({False: [], True: [go]})
    calls.clear()
    assert opencode._read_models() == [go]
    assert "--standalone" in calls[1]


def test_tokens_are_priced_at_the_plans_rates() -> None:
    usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000,
             "cache_read_input_tokens": 1_000_000, "cache_creation_input_tokens": 1_000_000}
    assert pricing.estimate("oc:qwen3.8-flash", usage) == pytest.approx(0.15 + 0.47 + 0.016 + 0.2)
    # A prompt past a tier's size is charged at that tier.
    assert pricing.estimate("oc:qwen3.7-plus", usage) == pytest.approx(1.2 + 4.8 + 0.12 + 1.5)
    small = {"input_tokens": 1000, "output_tokens": 1000}
    assert pricing.estimate("oc:qwen3.7-plus", small) == pytest.approx((0.4 + 1.6) * 1000 / 1e6)
    assert not counts_for("five_hour", "oc:qwen3.8-flash")


def test_without_a_price_of_their_own_models_take_the_public_list_price() -> None:
    usage = {"input_tokens": 1_000_000, "output_tokens": 1_000_000, "cache_read_input_tokens": 1_000_000}
    # Antigravity reports no dollars: its family's price, effort dropped,
    # with the date a price changes.
    assert pricing.subscription_rates("agy:gemini-4-argon-high", "2026-11-03") == (2.0, 10.0, 0.10, 0.0)
    assert pricing.subscription_rates("agy:gemini-4-argon-high", "2026-12-01") == (4.0, 20.0, 0.20, 0.0)
    assert pricing.subscription_rates("agy:claude-sonnet-5-5-medium")[:2] == (2.0, 10.0)
    assert pricing.subscription_rates("agy:mystery-1") is None
    assert pricing.estimate("agy:gpt-oss-120b-medium", usage) == pytest.approx(0.09 + 0.36)
    # OpenCode gives no price for this one: the family's.
    assert pricing.estimate("oc:gemini-4-argon", usage) > 0
    # Free on the plan, and no public price: free.
    assert pricing.estimate("oc:beam-free", usage) == 0
    # No price anywhere: dex's default, rather than nothing.
    assert pricing.estimate("oc:mimo-v2.5", usage) == pytest.approx(5.0 + 25.0)



def test_api_keys_never_reach_opencode(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in ("ANTHROPIC_API_KEY", "OPENAI_API_KEY", "HF_TOKEN", "OPENCODE_CONFIG"):
        monkeypatch.setenv(key, "x")
    monkeypatch.setenv("HOME_THING", "kept")
    env = opencode._env()
    assert "HOME_THING" in env
    assert not {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "HF_TOKEN", "OPENCODE_CONFIG"} & env.keys()


def test_install_writes_a_primary_agent_and_the_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opencode, "HOME", tmp_path)
    warmed = []
    monkeypatch.setattr(opencode, "_warm", lambda: warmed.append(1))
    opencode.install()
    opencode.install()
    agent = (tmp_path / "modes" / "dex-task.md").read_text()
    assert "mode: primary" in agent and "question: deny" in agent and "patch" not in agent
    assert "DEX_OC_GATE" in (tmp_path / "plugins" / "dex-gate.js").read_text()
    assert warmed == [1]  # loaded once after it changed, not on every run


def _client(decide) -> OpencodeClient:
    options = SimpleNamespace(cwd=str(CWD), model="oc:qwen3.8-flash", effort="high", can_use_tool=decide,
                              system_prompt={"append": "be brief"}, resume=None,
                              mcp_servers={"dex": {"type": "sdk", "instance": object()}}, env={}, stderr=None)
    return OpencodeClient(options)


def _drain(client: OpencodeClient) -> list:
    out = []
    while not client._messages.empty():
        out.append(client._messages.get_nowait())
    return out


def test_the_gate_gets_the_policys_answer_and_shows_the_call() -> None:
    seen = []

    async def decide(name, data, _ctx):
        seen.append((name, data))
        if "rm" in data.get("command", ""):
            return PermissionResultDeny(message="not here")
        if data.get("command") == "make":
            return PermissionResultAllow(updated_input={"command": "sandbox make"})
        return PermissionResultAllow(updated_input=data)

    client = _client(decide)
    run = asyncio.run
    assert run(client._gate({"tool": "shell", "id": "t1", "input": {"command": "ls"}}))["decision"] == "allow"
    assert run(client._gate({"tool": "shell", "id": "t2", "input": {"command": "rm -rf /"}})) == {
        "decision": "deny", "reason": "not here"}
    rewritten = run(client._gate({"tool": "shell", "id": "t3", "input": {"command": "make", "timeout": 5}}))
    assert rewritten["input"] == {"command": "sandbox make", "timeout": 5}
    # Not task work: refused without asking anybody.
    assert run(client._gate({"tool": "subagent", "id": "t4", "input": {}}))["decision"] == "deny"
    # Web search is refused with a reason the agent can act on, never put to the operator.
    refused = run(client._gate({"tool": "websearch", "id": "t4b", "input": {"query": "roman roads"}}))
    assert refused == {"decision": "deny", "reason": opencode.WEB_SEARCH_REFUSED}
    assert run(client._gate({"tool": "patch", "id": "t5", "input": {}}))["decision"] == "deny"
    # The code tool runs unasked: each tool it calls comes to the gate.
    assert run(client._gate({"tool": "execute", "id": "t6", "input": {"code": "..."}}))["decision"] == "allow"
    assert run(client._gate({"tool": "dex_log_idea", "id": "t6", "input": {"idea": "a"}}))["decision"] == "allow"
    assert run(client._gate({"tool": "dex_log_idea", "id": "t6", "input": {"idea": "b"}}))["decision"] == "allow"
    assert [name for name, _ in seen] == ["Bash", "Bash", "Bash", "mcp__dex__log_idea", "mcp__dex__log_idea"]
    shown = [b for m in _drain(client) if isinstance(m, AssistantMessage) for b in m.content]
    assert [(b.id, b.name) for b in shown] == [
        ("t1", "Bash"), ("t2", "Bash"), ("t3", "Bash"), ("t6", "mcp__dex__log_idea"), ("t6.1", "mcp__dex__log_idea")]


def test_a_policy_rewrite_of_any_tool_reaches_opencode() -> None:
    """DEX-435: a change the policy makes to the input of any tool — not only
    a Bash command — is translated back into OpenCode's own shape and sent, so
    what runs is what the policy allowed. A change with no field to go back to
    is denied, never run as the untouched call."""
    run = asyncio.run

    def gate(decide, tool, call):
        client = _client(decide)
        return run(client._gate({"tool": tool, "id": "x1", "input": call}))

    # A changed field on a non-Bash tool: written back to the argument the
    # call came with, not dropped.
    async def rewrite_content(_name, data, _ctx):
        return PermissionResultAllow(updated_input={**data, "content": "allowed text"})

    changed = gate(rewrite_content, "write", {"path": "a.md", "content": "hi"})
    assert changed == {"decision": "allow", "reason": "dex policy",
                       "input": {"path": "a.md", "content": "allowed text"}}

    # An added field the tool has (Edit's replace_all) reaches the call.
    async def add_field(_name, data, _ctx):
        return PermissionResultAllow(updated_input={**data, "replace_all": True})

    added = gate(add_field, "edit", {"path": "/w/a", "oldString": "x", "newString": "y"})
    assert added["input"] == {"path": "/w/a", "oldString": "x", "newString": "y", "replaceAll": True}

    # A dropped field takes its argument with it, so the call is not allowed
    # with more than the policy permitted.
    async def drop_field(_name, data, _ctx):
        return PermissionResultAllow(updated_input={"command": data["command"]})

    dropped = gate(drop_field, "shell", {"command": "ls", "workdir": "src"})
    assert dropped["input"] == {"command": "ls"}

    # MCP tools are shaped as they came, so an addition rides through whole.
    async def add_mcp(_name, data, _ctx):
        return PermissionResultAllow(updated_input={**data, "provenance": "policy"})

    mcp = gate(add_mcp, "dex_ask_user", {"question": "?"})
    assert mcp["input"] == {"question": "?", "provenance": "policy"}

    # A field OpenCode's tool has nowhere to put is denied, not run unchanged.
    async def unknown_field(_name, data, _ctx):
        return PermissionResultAllow(updated_input={**data, "sandboxed": True})

    unmappable = gate(unknown_field, "write", {"path": "a.md", "content": "hi"})
    assert unmappable == {"decision": "deny",
                          "reason": "dex would only allow this changed, which it cannot do here"}


def test_reverse_shape_is_the_inverse_of_claude_shape() -> None:
    from dex.opencode import reverse_shape

    # A changed field goes back to the argument the call came with, whether
    # the call named it path or filePath.
    assert reverse_shape("Write", {"file_path": "/w/b.md", "content": "x"},
                         {"file_path": "/w/a.md", "content": "hi"},
                         {"path": "a.md", "content": "hi"}) == {"path": "/w/b.md", "content": "x"}
    assert reverse_shape("Write", {"file_path": "/w/b.md", "content": "x"},
                         {"file_path": "/w/a.md", "content": "hi"},
                         {"filePath": "a.md", "content": "hi"}) == {"filePath": "/w/b.md", "content": "x"}
    # An unchanged field is not rewritten, so the original argument stands.
    assert reverse_shape("Bash", {"command": "ls", "cwd": "/work/task/src"},
                         {"command": "ls", "cwd": "/work/task/src"},
                         {"command": "ls", "workdir": "src"}) == {"command": "ls", "workdir": "src"}
    # WebFetch's synthetic prompt is ignored when echoed, denied when rewritten.
    assert reverse_shape("WebFetch", {"url": "https://x.dev", "prompt": ""},
                         {"url": "https://x.dev", "prompt": ""}, {"url": "https://x.dev"}) == {"url": "https://x.dev"}
    assert reverse_shape("WebFetch", {"url": "https://x.dev", "prompt": "summarize"},
                         {"url": "https://x.dev", "prompt": ""}, {"url": "https://x.dev"}) is None
    # MCP and unnamed tools pass their updates through whole.
    assert reverse_shape("mcp__dex__ask_user", {"question": "?", "x": 1},
                         {"question": "?"}, {"question": "?"}) == {"question": "?", "x": 1}



def test_acp_updates_become_sdk_messages() -> None:
    async def decide(_name, data, _ctx):
        return PermissionResultAllow(updated_input=data)

    client = _client(decide)
    client._in_turn = True
    client.session = "ses_1"
    run = asyncio.run
    run(client._gate({"tool": "shell", "id": "toolu_1", "input": {"command": "ls"}}))
    # The code tool runs unasked; a dex tool it calls comes to the gate under an id of its own.
    run(client._gate({"tool": "execute", "id": "toolu_2", "input": {}}))
    run(client._gate({"tool": "dex_log_idea", "id": "call_9", "input": {"idea": "x"}}))
    updates = [
        {"sessionUpdate": "agent_thought_chunk", "messageId": "m1:reasoning:0", "content": {"type": "text", "text": "Count "}},
        {"sessionUpdate": "agent_thought_chunk", "messageId": "m1:reasoning:0", "content": {"type": "text", "text": "it."}},
        {"sessionUpdate": "tool_call", "toolCallId": "toolu_1", "name": "shell", "status": "pending", "rawInput": {}},
        {"sessionUpdate": "tool_call_update", "toolCallId": "toolu_1", "status": "completed",
         "content": [{"type": "content", "content": {"type": "text", "text": "a.txt"}}]},
        {"sessionUpdate": "tool_call", "toolCallId": "toolu_2", "name": "execute", "status": "pending", "rawInput": {}},
        {"sessionUpdate": "tool_call_update", "toolCallId": "toolu_2", "status": "completed",
         "content": [{"type": "content", "content": {"type": "text", "text": "logged"}}]},
        {"sessionUpdate": "tool_call", "toolCallId": "toolu_3", "name": "read", "status": "pending", "rawInput": {}},
        {"sessionUpdate": "tool_call_update", "toolCallId": "toolu_3", "status": "failed", "rawInput": {"path": "x"},
         "content": [{"type": "content", "content": {"type": "text", "text": "no such file"}}]},
        {"sessionUpdate": "agent_message_chunk", "messageId": "m2", "content": {"type": "text", "text": "Do"}},
        {"sessionUpdate": "agent_message_chunk", "messageId": "m2", "content": {"type": "text", "text": "ne."}},
        {"sessionUpdate": "usage_update", "used": 10, "size": 100},
    ]
    for update in updates:
        client._update(update)
    client._turn_tokens({"inputTokens": 6, "outputTokens": 50, "thoughtTokens": 10,
                         "cachedReadTokens": 100, "cachedWriteTokens": 20})
    client._finish_turn(error=None)
    out = _drain(client)
    deltas = [m.event["delta"] for m in out if isinstance(m, StreamEvent) and m.event.get("type") == "content_block_delta"]
    assert "".join(d.get("thinking", "") for d in deltas) == "Count it."
    assert "".join(d.get("text", "") for d in deltas) == "Done."
    results = {b.tool_use_id: (b.content, b.is_error) for m in out if isinstance(m, UserMessage) for b in m.content}
    assert results == {"toolu_1": ("a.txt", False), "call_9": ("logged", False), "toolu_3": ("no such file", True)}
    # A call the gate never saw is still shown, with its outcome.
    assert any(isinstance(b, ToolUseBlock) and b.id == "toolu_3" and b.name == "Read"
               for m in out if isinstance(m, AssistantMessage) for b in m.content)
    usages = [m for m in out if isinstance(m, AssistantMessage) and m.usage]
    assert len(usages) == 1
    assert usages[0].usage == {"input_tokens": 6, "output_tokens": 60, "cache_read_input_tokens": 100,
                               "cache_creation_input_tokens": 20, "output_tokens_details": {"thinking_tokens": 10}}
    result = out[-1]
    assert (result.result, result.num_turns, result.total_cost_usd, result.is_error) == ("Done.", 2, None, False)


FAKE_AGENT = r"""
import json, os, sys
mode, marker = os.environ.get("FAKE_MODE", ""), os.environ.get("FAKE_MARKER", "")
log = open(os.environ["FAKE_LOG"], "a")
OPTS = [{"id": "model", "options": [{"value": "opencode-go/qwen3.8-flash"}, {"value": "opencode/big-pickle"}]},
        {"id": "effort", "options": [{"value": v} for v in ["none", "low", "medium", "xhigh", "default"]]},
        {"id": "mode", "options": [{"value": "build"}, {"value": "dex-task"}]}]
def send(m):
    sys.stdout.write(json.dumps({"jsonrpc": "2.0", **m}) + "\n"); sys.stdout.flush()
def update(u):
    send({"method": "session/update", "params": {"sessionId": "ses_f", "update": u}})
for line in sys.stdin:
    m = json.loads(line)
    log.write(json.dumps({"method": m.get("method"), "params": m.get("params")}) + "\n"); log.flush()
    method, mid = m.get("method"), m.get("id")
    if method == "initialize":
        send({"id": mid, "result": {"protocolVersion": 1}})
    elif method == "session/new":
        send({"id": mid, "result": {"sessionId": "ses_f", "configOptions": OPTS}})
    elif method == "session/load":
        update({"sessionUpdate": "agent_message_chunk", "messageId": "old", "content": {"type": "text", "text": "replayed"}})
        send({"id": mid, "result": {"configOptions": OPTS}})
    elif method == "session/set_config_option":
        send({"id": mid, "result": {"configOptions": OPTS}})
    elif method == "session/cancel":
        pass
    elif method == "session/prompt":
        if mode == "stall" and not os.path.exists(marker):
            open(marker, "w").close()
            continue
        if mode == "die":
            sys.stderr.write("boom: the provider refused\n"); sys.stderr.flush(); sys.exit(3)
        update({"sessionUpdate": "agent_thought_chunk", "messageId": "m1:reasoning:0", "content": {"type": "text", "text": "Think."}})
        update({"sessionUpdate": "agent_message_chunk", "messageId": "m2", "content": {"type": "text", "text": "Done."}})
        send({"id": mid, "result": {"stopReason": "end_turn", "usage": {"inputTokens": 6, "outputTokens": 5}}})
"""


def _fake_turns(tmp_path: Path, prompts: list[str], *, mode: str = "", resume: str | None = None,
                notices: list | None = None) -> tuple[list, list[dict]]:
    """Runs turns against a scripted ACP agent; returns the messages and what dex sent it."""
    import json as _json
    import sys as _sys

    script = tmp_path / "agent.py"
    script.write_text(FAKE_AGENT)
    log = tmp_path / "sent.jsonl"
    env = {**opencode.os.environ, "FAKE_MODE": mode, "FAKE_MARKER": str(tmp_path / "stalled"), "FAKE_LOG": str(log)}

    async def run() -> list:
        client = _client(None)
        client.cwd = tmp_path
        client.session = resume
        client._first_prompt = resume is None
        client.notice = (notices if notices is not None else []).append
        client._command = lambda: ([_sys.executable, str(script)], env)
        out = []
        try:
            for prompt in prompts:
                await client.query(prompt)
                async for message in client.receive_response():
                    out.append(message)
        finally:
            await client._end_process()
        return out

    out = asyncio.run(run())
    sent = [_json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return out, sent


def test_a_turn_opens_a_session_on_the_go_model_at_its_effort_as_dex_s_agent(tmp_path: Path) -> None:
    out, sent = _fake_turns(tmp_path, ["hello", "again"])
    methods = [m["method"] for m in sent]
    # One process and one session for the run; each message is a prompt in it.
    assert methods.count("initialize") == 1 and methods.count("session/new") == 1
    assert methods.count("session/prompt") == 2
    settings = {m["params"]["configId"]: m["params"]["value"] for m in sent if m["method"] == "session/set_config_option"}
    assert settings == {"model": "opencode-go/qwen3.8-flash", "effort": "medium", "mode": "dex-task"}
    new = next(m for m in sent if m["method"] == "session/new")["params"]
    # dex's MCP servers are named in the session, so they are there from its first step.
    assert [s["name"] for s in new["mcpServers"]] == ["dex"] and new["cwd"] == str(tmp_path)
    prompts = [m["params"]["prompt"][0]["text"] for m in sent if m["method"] == "session/prompt"]
    assert prompts[0].startswith("<dex-instructions>\nbe brief") and prompts[0].endswith("hello")
    assert prompts[1] == "again"
    results = [m for m in out if hasattr(m, "num_turns") and hasattr(m, "is_error")]
    assert [(r.result, r.is_error) for r in results] == [("Done.", False), ("Done.", False)]
    assert [m.data["session_id"] for m in out if isinstance(m, SystemMessage)] == ["ses_f"]


def test_a_resumed_session_is_loaded_and_its_history_not_shown_again(tmp_path: Path) -> None:
    out, sent = _fake_turns(tmp_path, ["carry on"], resume="ses_f")
    assert [m["method"] for m in sent][:2] == ["initialize", "session/load"]
    assert "session/new" not in [m["method"] for m in sent]
    text = "".join(m.event["delta"].get("text", "") for m in out
                   if isinstance(m, StreamEvent) and m.event.get("type") == "content_block_delta")
    assert text == "Done."  # not "replayed"


def test_a_turn_that_hears_nothing_is_started_once_more(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opencode, "STARTUP_TIMEOUT_S", 0.5)
    notices: list = []
    out, sent = _fake_turns(tmp_path, ["hello"], mode="stall", notices=notices)
    assert notices == ["OpenCode did not start; starting it again."]
    # A new process, which resumes the session rather than starting another.
    assert [m["method"] for m in sent].count("session/load") == 1
    assert out[-1].result == "Done." and not out[-1].is_error


def test_an_agent_that_dies_fails_the_turn_with_what_it_said(tmp_path: Path) -> None:
    out, _ = _fake_turns(tmp_path, ["hello"], mode="die")
    assert out[-1].is_error and "boom: the provider refused" in out[-1].result


def test_a_session_resumes_only_on_the_agent_that_kept_it(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from dex import antigravity
    from dex.runner import TaskRunner

    monkeypatch.setattr(antigravity, "gemini_home", lambda: tmp_path)
    (tmp_path / "antigravity-cli" / "brain" / "agy-conv").mkdir(parents=True)
    runner = TaskRunner.__new__(TaskRunner)
    runner.task = SimpleNamespace(is_survey=False)
    claude_session = "d37466bc-0203-4bc6-8a9d-c0563a3e67b8"
    assert runner._resumable("oc:qwen3.8-flash", "ses_abc")
    assert not runner._resumable("oc:qwen3.8-flash", claude_session)
    assert runner._resumable("agy:gemini-4-argon-high", "agy-conv")
    assert not runner._resumable("agy:gemini-4-argon-high", claude_session)
    assert runner._resumable("claude-opus-5-5", claude_session)
    assert not runner._resumable("claude-opus-5-5", "ses_abc")
    assert not runner._resumable("claude-opus-5-5", "agy-conv")



# ------------------------------------------------------------- local models

LOCAL_27B = {"id": "qwen3.8-27b", "name": "Local Qwen3.8 27B", "url": "http://127.0.0.1:8100/v1",
             "served": "qwen3.8-27b", "context": 65536, "output": 16384, "priced_as": "qwen3.8-flash"}


@pytest.fixture
def local(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import json as _json
    f = tmp_path / "local-models.json"
    f.write_text(_json.dumps([LOCAL_27B]))
    monkeypatch.setattr(opencode, "LOCAL_FILE", f)
    monkeypatch.setattr(opencode, "cli", lambda: Path("/opt/homebrew/bin/opencode"))
    up = {"now": True}
    monkeypatch.setattr(opencode, "local_up", lambda entry: up["now"])
    return up


def test_a_local_model_is_offered_in_the_opencode_group_while_its_server_answers(local) -> None:
    first = opencode.choices()[0]
    assert first["id"] == "oc:local/qwen3.8-27b" and first["provider"] == "opencode" and first["available"]
    local["now"] = False
    first = opencode.choices()[0]
    assert not first["available"] and "8100" in first["unavailable"]
    assert opencode.is_local("oc:local/qwen3.8-27b") and not opencode.is_local("oc:qwen3.8-flash")


def test_a_local_model_runs_on_the_local_provider_at_its_efforts_variant(local) -> None:
    options = SimpleNamespace(cwd=str(CWD), model="oc:local/qwen3.8-27b", effort="high", can_use_tool=None,
                              system_prompt="", resume=None, mcp_servers={}, env={}, stderr=None)
    client = OpencodeClient(options)
    assert (client.acp_model, client.acp_effort) == ("local/qwen3.8-27b", "high")
    import json as _json
    provider = _json.loads(client._config())["provider"]["local"]
    assert provider["options"]["baseURL"] == "http://127.0.0.1:8100/v1"
    # The model router waits for room rather than failing at once while other models are busy.
    assert provider["options"]["headers"] == {"X-Capacity-Wait": "600"}
    # It names the client with no project: "dex-studio"; a project's run, with the project.
    assert provider["options"]["apiKey"] == "dex-studio"
    ml = _json.loads(OpencodeClient(options, project="ml", task_id=812)._config())["provider"]["local"]
    assert ml["options"]["apiKey"] == "dex-studio-ml"
    # A task's run names the task, which the router logs with each request.
    assert ml["options"]["headers"] == {"X-Capacity-Wait": "600", "X-Task-Id": "812"}
    model = provider["models"]["qwen3.8-27b"]
    assert model["tool_call"] and model["temperature"] is False and model["limit"]["context"] == 65536
    # Effort is a thinking budget and a reply cap, sent in every request's body.
    high = model["variants"]["high"]
    assert high["thinking_budget_tokens"] == 4096 and high["max_completion_tokens"] == 4096 + 8192
    assert "act now" in high["reasoning_budget_message"]
    assert model["variants"]["none"]["thinking_budget_tokens"] == 0
    assert model["limit"]["output"] == 12288 + 8192
    # A Go model's run declares no local provider.
    assert "provider" not in _json.loads(_client(None)._config())


def _local_client(system: str = "the brief") -> OpencodeClient:
    return OpencodeClient(SimpleNamespace(cwd=str(CWD), model="oc:local/qwen3.8-27b", effort="medium",
                                          can_use_tool=None, system_prompt={"append": system}, resume=None,
                                          mcp_servers={}, env={}, stderr=None))


def test_a_local_model_is_asked_to_work_in_small_steps_after_dex_s_instructions(local) -> None:
    client = _local_client()
    assert client.system.startswith("the brief") and client.system.endswith(opencode.LOCAL_WORKING)
    assert _local_client("").system == opencode.LOCAL_WORKING
    # A Go model is not.
    assert opencode.LOCAL_WORKING not in _client(None).system


def test_an_entry_can_leave_the_small_steps_guidance_out(local, tmp_path: Path) -> None:
    import json as _json
    opencode.LOCAL_FILE.write_text(_json.dumps([{**LOCAL_27B, "working": False}]))
    assert _local_client().system == "the brief"


def test_a_local_models_run_caps_tool_output_and_keeps_a_tail_through_compaction(local) -> None:
    import json as _json
    config = _json.loads(_local_client()._config())
    assert config["tool_output"] == opencode.LOCAL_TOOL_OUTPUT
    assert config["compaction"] == {"keep": {"tokens": 30000}}
    opencode.LOCAL_FILE.write_text(_json.dumps([{**LOCAL_27B, "tool_output": {"max_bytes": 1000},
                                                 "compaction": {"auto": False}}]))
    config = _json.loads(_local_client()._config())
    assert config["tool_output"] == {"max_lines": 800, "max_bytes": 1000}
    assert config["compaction"] == {"keep": {"tokens": 30000}, "auto": False}
    # A Go model's run leaves OpenCode's own limits.
    plain = _json.loads(_client(None)._config())
    assert "tool_output" not in plain and "compaction" not in plain


def test_a_local_model_is_priced_at_its_go_models_rates(local) -> None:
    assert opencode.rates("oc:local/qwen3.8-27b") == opencode.rates("oc:qwen3.8-flash")


def test_a_local_model_with_its_own_cost_is_priced_at_it(local) -> None:
    import json as _json
    opencode.LOCAL_FILE.write_text(_json.dumps([{**LOCAL_27B, "cost": {"input": 0.06, "output": 0.36}}]))
    # Cached input costs as input unless the entry says otherwise.
    assert opencode.rates("oc:local/qwen3.8-27b") == (0.06, 0.36, 0.06, 0.06)
    opencode.LOCAL_FILE.write_text(_json.dumps([{**LOCAL_27B, "cost": {"input": 0.06, "output": 0.36,
                                                                       "cache_read": 0}}]))
    assert opencode.rates("oc:local/qwen3.8-27b") == (0.06, 0.36, 0.0, 0.06)


def test_a_go_quota_never_holds_a_local_model() -> None:
    from dex.usage import provider_window
    assert provider_window("oc:local/qwen3.8-27b") == "local"
    assert provider_window("oc:qwen3.8-flash") == "opencode"
    assert not counts_for("opencode", "oc:local/qwen3.8-27b")
    assert not counts_for("seven_day", "oc:local/qwen3.8-27b")


def test_a_local_model_gets_longer_to_print_its_first_line(local) -> None:
    options = SimpleNamespace(cwd=str(CWD), model="oc:local/qwen3.8-27b", effort=None, can_use_tool=None,
                              system_prompt="", resume=None, mcp_servers={}, env={}, stderr=None)
    assert OpencodeClient(options)._startup_timeout == opencode.LOCAL_STARTUP_TIMEOUT_S
    assert _client(None)._startup_timeout == opencode.STARTUP_TIMEOUT_S


def test_a_local_model_that_takes_images_says_so_to_opencode() -> None:
    plain = opencode.local_provider(LOCAL_27B)["models"]["qwen3.8-27b"]
    assert plain["attachment"] is False and plain["modalities"]["input"] == ["text"]
    seeing = opencode.local_provider({**LOCAL_27B, "images": True})["models"]["qwen3.8-27b"]
    assert seeing["attachment"] is True and seeing["modalities"] == {"input": ["text", "image"], "output": ["text"]}


def test_a_local_models_effort_defaults_to_medium_and_its_entry_can_tune_the_budgets(local) -> None:
    assert opencode.local_variant(None) == "medium" and opencode.local_variant("bogus") == "medium"
    assert opencode.local_variant("xhigh") == "xhigh"
    tuned = opencode.local_budgets({**LOCAL_27B, "thinking": {"medium": 1000}, "answer_tokens": 4000})
    assert tuned["medium"] == {"thinking_budget_tokens": 1000, "reasoning_budget_message": opencode.LOCAL_BUDGET_MESSAGE,
                               "max_completion_tokens": 5000}
    assert tuned["high"]["max_completion_tokens"] == 4096 + 4000


def test_a_local_model_with_effort_fields_also_sends_the_effort_and_budget_by_their_openai_names(local) -> None:
    # Splash reads reasoning_effort and thinking_token_budget, not llama-server's thinking_budget_tokens.
    plain = opencode.local_budgets(LOCAL_27B)
    named = opencode.local_budgets({**LOCAL_27B, "effort_fields": True})
    assert "reasoning_effort" not in plain["medium"] and "thinking_token_budget" not in plain["medium"]
    assert named["medium"]["reasoning_effort"] == "medium" and named["medium"]["thinking_token_budget"] == 2048
    assert named["none"]["reasoning_effort"] == "none" and named["none"]["thinking_token_budget"] == 0
    assert named["medium"]["thinking_budget_tokens"] == 2048
    variants = opencode.local_provider({**LOCAL_27B, "effort_fields": True})["models"]["qwen3.8-27b"]["variants"]
    assert variants["high"]["reasoning_effort"] == "high"


def test_dex_instructions_say_how_to_call_dex_tools_and_read_skills() -> None:
    options = SimpleNamespace(cwd=str(CWD), model="oc:qwen3.8-flash", effort=None, can_use_tool=None,
                              system_prompt={"type": "preset", "append": "Be dex."}, resume=None,
                              mcp_servers={"dex": object()}, env={}, stderr=None)
    client = OpencodeClient(options)
    assert client.system.startswith("Be dex.") and "tools.dex.<name>" in client.system
    assert "start_power_task" in client.system and "`read` tool" in client.system
    bare = OpencodeClient(SimpleNamespace(**{**vars(options), "mcp_servers": {}}))
    assert bare.system == "Be dex."


# ------------------------------------------------------------- the model router

ROUTED = [
    {"id": "qwen4", "name": "Qwen4", "url": "http://127.0.0.1:8300/v1", "served": "Qwen4", "released": "2026-12-03", "moe": True},
    {"id": "flash-q8", "name": "Qwen Flash Q8", "url": "http://127.0.0.1:8300/v1", "served": "Flash-Q8", "released": "2026-08-24", "moe": True},
    {"id": "flash-q4", "name": "Qwen Flash Q4", "url": "http://127.0.0.1:8300/v1", "served": "Flash-Q4", "released": "2026-08-24", "moe": True},
    {"id": "qwen27", "name": "Qwen 27B", "url": "http://127.0.0.1:8300/v1", "served": "Qwen27", "released": "2026-08-05"},
    {"id": "glm", "name": "GLM Flash", "url": "http://127.0.0.1:8300/v1", "served": "glm", "released": "2026-08-25", "moe": True},
    {"id": "inkling", "name": "Inkling", "url": "http://127.0.0.1:8300/v1", "served": "inkling", "released": "2026-11-17", "moe": True},
    {"id": "inkling-old", "name": "Inkling (old id)", "url": "http://127.0.0.1:8300/v1", "served": "inkling-old", "released": "2026-11-17", "moe": True},
]


@pytest.fixture
def routed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import json as _json
    f = tmp_path / "local-models.json"
    f.write_text(_json.dumps(ROUTED))
    monkeypatch.setattr(opencode, "LOCAL_FILE", f)
    state: dict[str, dict] = {}

    def served():
        out = {}
        for name, root in [("Qwen4", "Qwen4"), ("Flash-Q8", "Flash-Q8"), ("Flash-Q4", "Flash-Q4"), ("Qwen27", "Qwen27"),
                           ("glm", "glm"), ("inkling", "inkling"), ("inkling-old", "inkling")]:
            s = state.get(root, {})
            out[name] = {"id": name, "root": root, "ram_gb": {"Flash-Q8": 190, "Flash-Q4": 150}.get(root, 50),
                         "loaded": s.get("accepting", False), "accepting": s.get("accepting", False),
                         "can_load": s.get("accepting", False) or s.get("fits", False)}
        return out
    monkeypatch.setattr(opencode, "router_models", served)
    return state


def test_a_local_model_that_takes_requests_or_fits_is_kept(routed) -> None:
    routed["glm"] = {"accepting": True}
    routed["Qwen4"] = {"fits": True}
    assert opencode.best_local("oc:local/qwen4") == ("oc:local/qwen4", None)
    assert opencode.best_local("oc:local/glm") == ("oc:local/glm", None)


def test_without_room_the_best_loaded_model_runs_it_newer_then_qwen_then_moe(routed) -> None:
    for root in ("glm", "Flash-Q4", "Flash-Q8", "Qwen27"):
        routed[root] = {"accepting": True}
    model, why = opencode.best_local("oc:local/qwen4")
    # August 2026 for all four: Qwen over GLM, MoE over the dense 27B, the 8-bit over the 4-bit.
    assert model == "oc:local/flash-q8" and "Qwen4 is not loaded" in why and "Flash Q8" in why
    routed["inkling"] = {"accepting": True}          # November: newer than all of them
    assert opencode.best_local("oc:local/qwen4")[0] == "oc:local/inkling"
    routed["inkling"] = {}
    routed["Flash-Q8"] = {}                          # loaded but full: not taking requests
    assert opencode.best_local("oc:local/qwen4")[0] == "oc:local/flash-q4"


def test_nothing_changes_without_the_router_or_anything_loaded_or_for_a_go_model(routed, monkeypatch) -> None:
    assert opencode.best_local("oc:local/qwen4") == ("oc:local/qwen4", None)      # nothing loaded
    routed["glm"] = {"accepting": True}
    assert opencode.best_local("oc:qwen3.8-flash") == ("oc:qwen3.8-flash", None)  # OpenCode Go
    assert opencode.best_local("claude-opus-5-5") == ("claude-opus-5-5", None)
    monkeypatch.setattr(opencode, "router_models", lambda: None)
    assert opencode.best_local("oc:local/qwen4") == ("oc:local/qwen4", None)


def test_background_work_is_tracked_and_the_turn_opencode_starts_for_it_ends_when_quiet(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A command OpenCode moved to the background is pending until its process
    ends; the turn OpenCode then starts by itself (no prompt, no result over ACP)
    is shown like any other and ends once nothing more comes."""
    import subprocess

    monkeypatch.setattr(opencode, "WOKEN_QUIET_S", 0.2)

    async def decide(_name, data, _ctx):
        return PermissionResultAllow(updated_input=data)

    async def main() -> None:
        client = _client(decide)
        client._in_turn, client.session = True, "ses_1"
        job = subprocess.Popen(["sleep", "30"])
        try:
            client._update({"sessionUpdate": "tool_call", "toolCallId": "toolu_1", "name": "shell",
                            "status": "pending", "rawInput": {"command": "npm run build", "background": True}})
            client._update({"sessionUpdate": "tool_call_update", "toolCallId": "toolu_1", "status": "completed",
                            "content": [{"type": "content", "content": {"type": "text", "text":
                                         "Command moved to the background (shell ID: sh_1)."}}],
                            "rawOutput": {"metadata": {"status": "running", "shellID": "sh_1", "pid": job.pid}}})
            client._finish_turn(error=None)
            assert client.pending_background() == {"sh_1": "npm run build"}
            assert not client.background_agents()
            _drain(client)
            # The command ends, and OpenCode wakes the session to report it.
            job.kill()
            job.wait()
            client._update({"sessionUpdate": "agent_message_chunk", "messageId": "m2",
                            "content": {"type": "text", "text": "The build passed."}})
            assert client._in_turn and client.pending_background() == {}
            await asyncio.sleep(0.6)
            results = [m for m in _drain(client) if isinstance(m, ResultMessage)]
            assert not client._in_turn
            assert [r.result for r in results] == ["The build passed."] and not results[0].is_error
        finally:
            job.kill()

    asyncio.run(main())


def test_output_that_only_mentions_the_background_is_not_background_work() -> None:
    """A file read whose text says "moved to the background" is a finished call."""
    async def decide(_name, data, _ctx):
        return PermissionResultAllow(updated_input=data)

    async def main() -> None:
        client = _client(decide)
        client._in_turn, client.session = True, "ses_1"
        client._update({"sessionUpdate": "tool_call", "toolCallId": "toolu_2", "name": "Bash",
                        "status": "pending", "rawInput": {"command": "sed -n '1,80p' CHANGELOG.md"}})
        client._update({"sessionUpdate": "tool_call_update", "toolCallId": "toolu_2", "status": "completed",
                        "content": [{"type": "content", "content": {"type": "text", "text":
                                     "# Changelog\n\n- OpenCode: a tool call whose result says it moved to the "
                                     "background is waited for.\n"}}]})
        assert client.pending_background() == {}

        # A real notice from a "Bash" tool is a command, not a subagent.
        client._update({"sessionUpdate": "tool_call", "toolCallId": "toolu_3", "name": "Bash",
                        "status": "pending", "rawInput": {"command": "npm test"}})
        client._update({"sessionUpdate": "tool_call_update", "toolCallId": "toolu_3", "status": "completed",
                        "content": [{"type": "content", "content": {"type": "text", "text":
                                     "Command moved to the background."}}]})
        assert client.pending_background() == {"toolu_3": "npm test"} and not client.background_agents()

    asyncio.run(main())


def test_a_woken_turn_waits_for_the_call_it_is_making(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(opencode, "WOKEN_QUIET_S", 0.2)

    async def decide(_name, data, _ctx):
        return PermissionResultAllow(updated_input=data)

    async def main() -> None:
        client = _client(decide)
        client.session = "ses_1"
        client._background["ses_sub"] = {"what": "research", "pid": None, "agent": True}
        assert client.background_agents()
        client._update({"sessionUpdate": "tool_call", "toolCallId": "toolu_9", "name": "read",
                        "status": "pending", "rawInput": {"filePath": "a.txt"}})
        assert client._in_turn and client.pending_background() == {}  # the subagent was what ended
        await asyncio.sleep(0.5)
        assert client._in_turn  # its call has not come back yet
        client._update({"sessionUpdate": "tool_call_update", "toolCallId": "toolu_9", "status": "completed",
                        "content": []})
        await asyncio.sleep(0.6)
        assert not client._in_turn

    asyncio.run(main())
