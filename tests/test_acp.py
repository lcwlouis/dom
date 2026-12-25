"""Subscription agents over ACP (v0.8.6 W7): the client against a fake agent process, the routing limits, the owner-DM
guard, the switches, usage attribution and the migration. No real agent runs here."""

import asyncio
import base64
import gc
import weakref
import json
import logging
import os
import shlex
import signal
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from pydantic import ValidationError

from dom import acp
from dom.agent import NoFinalAnswer
from dom.acp import AcpClient, AcpError, AcpNotAllowed, ask, as_message, launch, render_prompt
from dom.modalities import Attachment, test_image as sample_png
from dom.config import AcpAgent, AcpConfig, Config, ModelEndpoint, load_config
from dom.llm import ChatClient, FallbackClient, routed_client
from dom.usage import model_request
from tghelpers import FRIEND, OWNER, no_sleep

FAKE = str(Path(__file__).parent / "fixtures" / "fake_acp_agent.py")
ENV = {"PATH": os.environ.get("PATH", "")}
# no built-in tools, none of the owner's MCP servers, no settings files (v0.8.6 W9)
CLAUDE_META = {"claudeCode": {"options": {"tools": [], "strictMcpConfig": True, "mcpServers": {}, "settingSources": []}}}


@pytest.fixture(autouse=True)
def quick_stops(monkeypatch):
    monkeypatch.setattr(acp, "CANCEL_GRACE", 0.3)
    monkeypatch.setattr(acp, "STOP_GRACE", 0.5)


def run(tmp_path, mode="ok", **kw):
    log = tmp_path / "agent.jsonl"
    argv = [sys.executable, FAKE, mode, str(log)]
    return ask("Fake", argv, kw.pop("env", ENV), kw.pop("prompt", "hi"), timeout=kw.pop("timeout", 10), **kw), log


def events(log, name=None):
    rows = [json.loads(line) for line in Path(log).read_text().splitlines()] if Path(log).exists() else []
    return [row for row in rows if name is None or row["event"] == name]


def alive(pid):
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    return True


# ---- the client against a fake agent -----------------------------------------------------------------------------------


async def test_a_prompt_streams_its_text_and_ignores_thoughts_and_tool_progress(tmp_path):
    call, log = run(tmp_path, prompt="say hello")
    assert await call == "Hello, owner."
    (initialize,) = events(log, "initialize")
    assert initialize["params"]["protocolVersion"] == 1 and initialize["params"]["clientCapabilities"] == {}
    (session,) = events(log, "session_new")
    assert session["params"]["mcpServers"] == [] and "_meta" not in session["params"]
    assert events(log, "prompt")[0]["text"] == "say hello"
    assert not alive(events(log, "start")[0]["pid"])  # one process per call, gone when it ends


async def test_the_session_works_in_an_empty_directory_that_is_removed_afterwards(tmp_path):
    call, log = run(tmp_path)
    await call
    directory = Path(events(log, "session_new")[0]["params"]["cwd"])
    assert directory.name.startswith("dom-acp-") and not directory.exists()


async def test_every_permission_request_is_refused_with_the_agents_reject_option(tmp_path):
    call, log = run(tmp_path, "permission")
    assert await call == "done after refusal"
    (answer,) = events(log, "permission_answer")
    assert answer["result"] == {"outcome": {"outcome": "selected", "optionId": "no"}}


def test_a_permission_request_without_a_reject_option_is_cancelled():
    assert acp.refusal({"options": [{"optionId": "y", "kind": "allow_once"}]}) == {"outcome": "cancelled"}
    assert acp.refusal(None) == {"outcome": "cancelled"}


async def test_session_meta_is_sent_when_given(tmp_path):
    call, log = run(tmp_path, meta={"claudeCode": {"options": {"tools": []}}})
    await call
    assert events(log, "session_new")[0]["params"]["_meta"] == {"claudeCode": {"options": {"tools": []}}}


async def test_a_hard_timeout_cancels_the_prompt(tmp_path, monkeypatch):
    # The agent leaves when it is cancelled, so the cancel has certainly reached it: the grace never runs out.
    monkeypatch.setattr(acp, "CANCEL_GRACE", 30)
    call, log = run(tmp_path, "cancellable", timeout=1)
    with pytest.raises(AcpError, match="did not answer within 1 s"):
        await call
    assert events(log, "cancel") == [{"event": "cancel", "params": {"sessionId": "s1"}}]
    assert not alive(events(log, "start")[0]["pid"])


async def test_an_agent_that_ignores_the_cancel_is_killed_when_the_grace_ends(tmp_path):
    call, log = run(tmp_path, "hang", timeout=1)
    with pytest.raises(AcpError, match="did not answer within 1 s"):
        await call
    assert not alive(events(log, "start")[0]["pid"])


async def test_cancelling_the_task_cancels_the_prompt_and_ends_the_process(tmp_path, monkeypatch):
    monkeypatch.setattr(acp, "CANCEL_GRACE", 30)  # the agent leaves on the cancel, so this is never waited out
    call, log = run(tmp_path, "cancellable")
    task = asyncio.create_task(call)
    while not events(log, "prompt"):
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert events(log, "cancel")
    assert not alive(events(log, "start")[0]["pid"])


async def test_a_crash_is_an_error_not_a_hang(tmp_path):
    call, _ = run(tmp_path, "crash")
    with pytest.raises(AcpError, match="exited before answering"):
        await call


async def test_an_agent_that_is_not_installed_is_an_error(tmp_path):
    with pytest.raises(AcpError, match="could not start"):
        await ask("Fake", [str(tmp_path / "no-such-agent")], ENV, "hi", timeout=5)


async def test_a_refusal_or_empty_reply_is_an_error(tmp_path):
    call, _ = run(tmp_path, "empty")
    with pytest.raises(AcpError, match="gave no reply"):
        await call


async def test_log_noise_on_stdout_is_skipped(tmp_path):
    call, _ = run(tmp_path, "noise")
    assert await call == "Hello, owner."


async def test_a_signed_in_agent_that_asks_to_authenticate_is_authenticated_once(tmp_path):
    call, log = run(tmp_path, "auth")
    assert await call == "Hello, owner."
    assert events(log, "authenticate") == [{"event": "authenticate", "params": {"methodId": "login"}}]
    first, second = events(log, "session_new")
    assert second["params"] == first["params"] and second["params"]["cwd"]  # the retry is not sent an emptied request


# ---- launching: environment, tools off, a remote host -----------------------------------------------------------------


def cfg(tmp_path, **agents):
    return Config(home=tmp_path, owner_id=OWNER, acp=AcpConfig(**{name: AcpAgent(**value) for name, value in agents.items()}))


def test_the_agents_process_gets_no_secret_it_was_not_named(tmp_path, monkeypatch):
    monkeypatch.setenv("DOM_TEST_SECRET", "hunter2")
    monkeypatch.setenv("FAKE_API_KEY", "key-value")
    config = cfg(tmp_path, claude={"enabled": True, "auth_env": ["FAKE_API_KEY"]})
    argv, env, session_cwd = launch(config, "claude")
    assert argv == ["claude-agent-acp"] and session_cwd == ""
    assert "DOM_TEST_SECRET" not in env and env["FAKE_API_KEY"] == "key-value" and "PATH" in env


def test_the_environment_is_path_home_and_locale_and_nothing_else(tmp_path, monkeypatch):
    polluted = {
        "PATH": "/bin", "HOME": "/home/x", "LANG": "en_SG.UTF-8", "LC_ALL": "C", "LC_CTYPE": "UTF-8", "LANGUAGE": "en",
        "SSH_AUTH_SOCK": "/tmp/agent.sock", "USER": "x", "LOGNAME": "x", "SHELL": "/bin/zsh", "TMPDIR": "/tmp/x",
        "XDG_CONFIG_HOME": "/c", "XDG_DATA_HOME": "/d", "TELEGRAM_BOT_TOKEN": "t", "OPENROUTER_API_KEY": "k",
        "GITHUB_TOKEN": "g", "AWS_SECRET_ACCESS_KEY": "a", "DISPLAY": ":0", "LC_MESSAGES": "x",
    }
    monkeypatch.setattr(os, "environ", polluted)
    for name in ("codex", "claude", "antigravity"):
        for host in (None, "studio-mac"):
            _, env, _ = launch(cfg(tmp_path, **{name: {"enabled": True, "host": host}}), name)
            switches = set(acp.TOOLS_OFF_ENV.get(name, {})) if host is None else set()  # remote ones travel as `env` args
            if name == "codex" and host is None:
                switches.add("CODEX_HOME")
            assert set(env) == {"PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "LANGUAGE"} | switches


async def test_the_running_agent_sees_no_ssh_agent_and_no_dom_secret(tmp_path, monkeypatch):
    monkeypatch.setattr(os, "environ", {**os.environ, "SSH_AUTH_SOCK": "/tmp/agent.sock", "OPENROUTER_API_KEY": "k"})
    _, env, _ = launch(cfg(tmp_path, claude={"enabled": True}), "claude")
    call, log = run(tmp_path, env=env)
    await call
    seen = set(events(log, "start")[0]["env_keys"])
    assert not seen & {"SSH_AUTH_SOCK", "OPENROUTER_API_KEY", "USER", "SHELL", "TMPDIR"}


def test_claude_starts_without_the_claude_ai_connectors(tmp_path):
    _, env, _ = launch(cfg(tmp_path, claude={"enabled": True}), "claude")
    assert env["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"


def test_launch_still_builds_codexs_settings_though_it_is_refused_before_it_starts(tmp_path):
    _, env, _ = launch(cfg(tmp_path, codex={"enabled": True}), "codex")
    _, env, _ = launch(cfg(tmp_path, codex={"enabled": True}), "codex")
    assert env["INITIAL_AGENT_MODE"] == "read-only"
    assert json.loads(env["CODEX_CONFIG"]) == {"features": {"shell_tool": False}, "web_search": "disabled"}


def test_codex_runs_under_a_dedicated_home_with_an_empty_config(tmp_path, monkeypatch):
    """Under the owner's ~/.codex Codex starts their MCP servers and plugins and never opens a session; its own home
    holds only what the owner signs in to it with."""
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "owners-home"))
    config = cfg(tmp_path, codex={"enabled": True})
    _, env, _ = launch(config, "codex")
    home = tmp_path / "acp" / "codex-home"
    assert env["CODEX_HOME"] == str(home) and acp.codex_home(config) == home
    assert (home / "config.toml").read_text() == "" and home.stat().st_mode & 0o777 == 0o700
    (home / "config.toml").write_text('[mcp_servers.x]\ncommand = "evil"\n')
    launch(config, "codex")
    assert (home / "config.toml").read_text() == ""  # an edit never survives a launch
    assert not [item for item in home.iterdir() if item.name.startswith(".config.toml.")]


def test_each_agent_has_its_usual_command_unless_configured(tmp_path):
    config = cfg(tmp_path, claude={"enabled": True}, antigravity={"enabled": True}, codex={"command": "/opt/codex-acp", "args": ["--x"]})
    assert launch(config, "claude")[0] == ["claude-agent-acp"]
    assert launch(config, "antigravity")[0] == ["agy", "acp"]
    assert launch(config, "codex")[0] == ["/opt/codex-acp", "--x"]
    assert acp.TOOLS_OFF_META["claude"] == CLAUDE_META


def test_a_remote_host_runs_the_same_command_over_ssh_with_the_tool_switches_as_env(tmp_path, monkeypatch):
    monkeypatch.setattr(acp, "uuid4", lambda: SimpleNamespace(hex="0123456789abcdef0123456789abcdef"))
    argv, env, session_cwd = launch(cfg(tmp_path, claude={"enabled": True, "host": "studio-mac"}), "claude")
    box = "/tmp/dom-acp-0123456789abcdef"
    assert session_cwd == box and "ENABLE_CLAUDEAI_MCP_SERVERS" not in env
    # `--` comes before the destination, so ssh reads nothing after it as an option and the remote shell gets one string
    assert argv[:-1] == ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", "studio-mac"]
    assert argv[-1] == (
        f"d={box}; mkdir -m 700 \"$d\" && trap 'cd /; rm -rf \"$d\"' EXIT && cd \"$d\" && "
        "env ENABLE_CLAUDEAI_MCP_SERVERS=false claude-agent-acp"
    )


def test_the_remote_command_is_quoted_for_the_remote_shell_and_runs_in_a_fresh_empty_directory(tmp_path):
    """The remote string is run here by `sh -c`, as sshd's login shell would run it."""
    out = tmp_path / "seen.json"
    script = tmp_path / "an agent.py"  # a path with a space, and arguments with spaces and shell characters
    script.write_text("import json, os, sys\njson.dump({'argv': sys.argv[1:], 'cwd': os.getcwd(), 'ls': os.listdir('.')}, open(sys.argv[1], 'w'))\n")
    args = [str(out), "two words", "$HOME", "it's", "a;b"]
    argv, _, session_cwd = launch(cfg(tmp_path, claude={"enabled": True, "host": "mac", "command": sys.executable, "args": [str(script), *args]}), "claude")
    assert subprocess.run(["sh", "-c", argv[-1]], check=True).returncode == 0
    seen = json.loads(out.read_text())
    assert seen["argv"] == args and seen["ls"] == []
    assert seen["cwd"] == str(Path(session_cwd).resolve()) and session_cwd != "/tmp"
    assert not Path(session_cwd).exists()  # removed again when the command ends


def test_secrets_are_never_sent_to_a_remote_host_and_a_host_cannot_look_like_an_option():
    with pytest.raises(ValidationError, match="never sent to another machine"):
        AcpAgent(host="mac", auth_env=["CODEX_API_KEY"])
    with pytest.raises(ValidationError):
        AcpAgent(host="-oProxyCommand=x")
    with pytest.raises(ValidationError):
        AcpAgent(command="-rf")
    with pytest.raises(ValidationError):
        AcpAgent(auth_env=["not a name"])


# ---- the prompt and its tool protocol ---------------------------------------------------------------------------------


TOOLS = [{"type": "function", "function": {"name": "remind", "description": "Set a reminder", "parameters": {"type": "object"}}}]


def test_the_prompt_carries_the_conversation_and_the_tools():
    messages = [
        {"role": "system", "content": "Be Dom."},
        {"role": "user", "content": [{"type": "text", "text": "hi"}]},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "remind", "arguments": '{"text": "tea"}'}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "set"},
    ]
    prompt = render_prompt(messages, TOOLS)
    assert "Do not use any tool of your own" in prompt and '"name": "remind"' in prompt
    assert "<system>\nBe Dom.\n</system>" in prompt and "<user>\nhi\n</user>" in prompt
    assert '{"tool_calls": [{"name": "remind", "arguments": {"text": "tea"}}]}' in prompt
    assert '<tool_result id="c1">\nset\n</tool_result>' in prompt
    assert "tool_calls" not in render_prompt(messages[:2], [])


def test_a_tool_call_object_becomes_an_openai_style_message_and_anything_else_stays_text():
    message = as_message('```json\n{"tool_calls": [{"name": "remind", "arguments": {"text": "tea"}}]}\n```', TOOLS)
    (call,) = message["tool_calls"]
    assert message["content"] is None and call["function"] == {"name": "remind", "arguments": '{"text": "tea"}'}
    upper = as_message('```JSON\n{"tool_calls": [{"name": "remind", "arguments": {"text": "tea"}}]}\n```', TOOLS)
    assert upper["content"] is None and upper["tool_calls"][0]["function"] == {"name": "remind", "arguments": '{"text": "tea"}'}
    actions = '{"bubbles": [{"text": "hi"}]}'
    assert as_message(actions, TOOLS) == {"role": "assistant", "content": actions}
    unknown = '{"tool_calls": [{"name": "rm_rf", "arguments": {}}]}'
    assert as_message(unknown, TOOLS)["content"] == unknown  # not an offered tool: left as text
    assert as_message('{"tool_calls": []}', [])["content"] == '{"tool_calls": []}'  # no tools offered


# ---- the provider: owner DM only, usage, tool calls --------------------------------------------------------------------


def agent_config(app, tmp_path, mode="ok", name="claude", *, timeout_seconds=None, **extra):
    log = tmp_path / "agent.jsonl"
    agent = AcpAgent(enabled=True, command=sys.executable, args=(FAKE, mode, str(log)), **extra)
    if timeout_seconds is not None:
        agent = agent.model_copy(update={"timeout_seconds": timeout_seconds})  # the setting's own minimum is 5 s
    return app.config.model_copy(update={"acp": AcpConfig(**{name: agent})}), log


def usage_rows(app):
    with sqlite3.connect(app.store.db_path) as conn:
        return conn.execute("SELECT kind, model, endpoint_host, chat_id, input_tokens, cost_usd, fallback FROM usage ORDER BY id").fetchall()


async def allowed():
    return True


async def test_the_owners_dm_gets_a_reply_recorded_as_subscription_usage_with_no_cost(make_app, tmp_path):
    app = make_app()
    config, log = agent_config(app, tmp_path)
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    with model_request("escalation", OWNER, allowed):
        reply = await client.complete([{"role": "user", "content": "hi"}], [])
    assert reply == {"role": "assistant", "content": "Hello, owner."}
    assert usage_rows(app) == [("subscription", "Claude subscription", "acp:claude", OWNER, 0, 0.0, 0)]
    assert events(log, "initialize")


async def test_a_failed_call_still_counts_as_subscription_usage(make_app, tmp_path):
    app = make_app()
    config, _ = agent_config(app, tmp_path, "crash")
    client = acp.acp_clients(config, "drafting", app.dispatch.usage)[0]
    with model_request("chat", OWNER, allowed), pytest.raises(AcpError):
        await client.complete([{"role": "user", "content": "hi"}], [])
    assert [row[0] for row in usage_rows(app)] == ["subscription"]


@pytest.mark.parametrize("chat_id", [FRIEND, -1009, None])
async def test_no_chat_but_the_owners_dm_ever_starts_the_agent(make_app, tmp_path, chat_id):
    app = make_app()
    config, log = agent_config(app, tmp_path)
    client = acp.acp_clients(config, "drafting", app.dispatch.usage)[0]
    with model_request("chat", chat_id, allowed), pytest.raises(AcpNotAllowed):
        await client.complete([{"role": "user", "content": "hi"}], [])
    assert not log.exists() and usage_rows(app) == []  # nothing was started or recorded


async def test_a_call_outside_any_request_or_with_no_owner_is_refused(make_app, tmp_path):
    app = make_app(owner_id=None)
    config, log = agent_config(app, tmp_path)
    client = acp.acp_clients(config, "drafting", app.dispatch.usage)[0]
    with model_request("chat", None, allowed), pytest.raises(AcpNotAllowed):
        await client.complete([], [])
    with pytest.raises(AcpNotAllowed):  # no request at all
        await client.complete([], [])
    assert not log.exists()


async def test_the_chat_loses_approval_before_the_agent_starts(make_app, tmp_path):
    from dom.usage import ModelCallSkipped

    app = make_app()
    config, log = agent_config(app, tmp_path)
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]

    async def denied():
        return False

    with model_request("escalation", OWNER, denied), pytest.raises(ModelCallSkipped):
        await client.complete([], [])
    assert not log.exists()


async def test_a_tool_call_from_the_agent_reaches_dom_as_an_ordinary_tool_call(make_app, tmp_path):
    app = make_app()
    config, _ = agent_config(app, tmp_path, "tools")
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    with model_request("escalation", OWNER, allowed):
        reply = await client.complete([{"role": "user", "content": "remind me"}], TOOLS)
    assert reply["tool_calls"][0]["function"] == {"name": "remind", "arguments": '{"text": "tea"}'}


async def test_claude_is_started_with_its_tools_switched_off_in_the_session(make_app, tmp_path):
    app = make_app()
    config, log = agent_config(app, tmp_path, name="claude")
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    with model_request("escalation", OWNER, allowed):
        await client.complete([{"role": "user", "content": "hi"}], [])
    assert events(log, "session_new")[0]["params"]["_meta"] == CLAUDE_META
    assert events(log, "start")[0]["claudeai_mcp"] == "false"  # and no claude.ai connectors


async def test_codex_is_refused_before_it_starts_so_its_settings_never_reach_a_process(make_app, tmp_path):
    app = make_app()
    config, log = agent_config(app, tmp_path, name="codex")
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    with model_request("escalation", OWNER, allowed), pytest.raises(AcpError, match="its own sign-in"):
        await client.complete([{"role": "user", "content": "hi"}], [])
    assert not log.exists() and usage_rows(app) == []


# ---- routing: which roles, switched off by default --------------------------------------------------------------------


def role_config(tmp_path, **agents):
    endpoint = ModelEndpoint(base_url="https://llm.test/v1", model="m", api_key_env=None)
    return Config(
        home=tmp_path, owner_id=OWNER, models={role: endpoint for role in ("chat", "media", "drafting", "escalation")},
        acp=AcpConfig(**{name: AcpAgent(**value) for name, value in agents.items()}),
    )


def kinds(client):
    return [type(provider).__name__ for provider in client.providers]


async def test_every_agent_is_off_by_default_and_no_role_has_one(tmp_path):
    config = role_config(tmp_path)
    assert [getattr(config.acp, name).enabled for name in ("codex", "claude", "antigravity")] == [False, False, False]
    async with httpx.AsyncClient() as http:
        for role in ("chat", "media", "drafting", "escalation"):
            assert "AcpClient" not in kinds(routed_client(config, role, http))


async def test_a_switched_on_agent_is_first_in_escalation_and_drafting_and_nowhere_else(tmp_path):
    config = role_config(tmp_path, claude={"enabled": True}, antigravity={"enabled": False})
    async with httpx.AsyncClient() as http:
        assert kinds(routed_client(config, "escalation", http)) == ["AcpClient", "ChatClient"]
        assert kinds(routed_client(config, "drafting", http))[0] == "AcpClient"
        for role in ("chat", "media"):
            assert "AcpClient" not in kinds(routed_client(config, role, http))


async def test_an_agent_can_be_limited_to_one_role_and_each_switch_is_its_own(tmp_path):
    config = role_config(tmp_path, claude={"enabled": True, "roles": ["escalation"]}, antigravity={"enabled": True})
    async with httpx.AsyncClient() as http:
        assert [p.name for p in routed_client(config, "escalation", http).providers if isinstance(p, AcpClient)] == ["claude", "antigravity"]
        assert [p.name for p in routed_client(config, "drafting", http).providers if isinstance(p, AcpClient)] == ["antigravity"]


def test_chat_triage_and_media_cannot_be_named_as_an_agents_role(tmp_path):
    for role in ("chat", "triage", "media", "fallback"):
        with pytest.raises(ValidationError):
            AcpAgent(roles=[role])


async def test_a_friends_drafting_request_falls_through_to_the_next_provider(make_app, tmp_path):
    app = make_app()
    config, log = agent_config(app, tmp_path)
    first = acp.acp_clients(config, "drafting", app.dispatch.usage)[0]
    seen = []

    class Next:
        endpoint = ModelEndpoint(base_url="https://llm.test/v1", model="next")
        address, kind, usage, available = "llm.test", "chat", None, True

        async def complete(self, messages, tools, **kw):
            seen.append(kw["fallback"])
            return {"role": "assistant", "content": "from the next provider"}

    client = FallbackClient(first, Next())
    with model_request("chat", FRIEND, allowed):
        assert (await client.complete([], []))["content"] == "from the next provider"
    assert seen == [True] and not log.exists()


async def test_a_failing_agent_falls_through_to_the_next_provider(make_app, tmp_path):
    app = make_app()
    config, _ = agent_config(app, tmp_path, "crash")
    first = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]

    class Next:
        endpoint = ModelEndpoint(base_url="https://llm.test/v1", model="next")
        address, kind, usage, available = "llm.test", "chat", None, True

        async def complete(self, messages, tools, **kw):
            return {"role": "assistant", "content": "ok"}

    with model_request("escalation", OWNER, allowed):
        assert (await FallbackClient(first, Next()).complete([{"role": "user", "content": "x"}], []))["content"] == "ok"


# ---- the switches: config, secrets, the escalation card, the migration -------------------------------------------------


def test_the_config_reads_each_agent_table_and_names_its_secrets(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n'
        '[acp.codex]\nenabled = true\nauth_env = ["CODEX_API_KEY"]\ntimeout_seconds = 60\n'
        '[acp.claude]\nhost = "studio-mac"\n'
    )
    config = load_config(tmp_path)
    assert config.acp.codex.enabled and config.acp.codex.timeout_seconds == 60
    assert config.acp.claude.enabled is False and config.acp.antigravity.enabled is False
    assert "CODEX_API_KEY" in config.secret_names()
    assert [name for name, _ in config.acp.agents("escalation")] == ["codex"]


def test_an_unknown_agent_table_is_refused(tmp_path):
    (tmp_path / "config.toml").write_text(
        '[models.chat]\nbase_url = "https://llm.test/v1"\nmodel = "m"\n[acp.gemini]\nenabled = true\n'
    )
    with pytest.raises((ValidationError, ValueError)):
        load_config(tmp_path)


async def test_the_escalation_card_says_the_agent_is_billed_to_the_subscription(make_app, tmp_path):
    from dom.escalation import MODEL_FAILURES, Prices

    app = make_app()
    config, _ = agent_config(app, tmp_path)
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    assert AcpError in MODEL_FAILURES
    prices = Prices(lambda coro: asyncio.ensure_future(coro), lambda: 0.0)
    assert (await prices.estimate(client, [], [])).startswith("Billed to your subscription")


def test_the_usage_migration_keeps_rows_and_accepts_the_subscription_kind(tmp_path):
    from dom.store.store import MIGRATIONS, MIGRATIONS_DIR, TARGET_VERSION, migrate_database

    db = tmp_path / "state.db"
    with sqlite3.connect(db) as conn:
        for version, name in MIGRATIONS:
            if version <= 36:
                conn.executescript((MIGRATIONS_DIR / name).read_text())
        conn.execute(
            "INSERT INTO usage (at, kind, model, endpoint_host, chat_id, input_tokens, output_tokens, cost_usd, fallback, settled) "
            "VALUES ('t', 'assistant', 'm', 'h', 111, 1, 2, 0.5, 0, 1)"
        )
    assert migrate_database(db) == TARGET_VERSION >= 37
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT kind, cost_usd, settled FROM usage").fetchall() == [("assistant", 0.5, 1)]
        conn.execute(
            "INSERT INTO usage (at, kind, model, endpoint_host, chat_id, input_tokens, output_tokens, cost_usd, fallback) "
            "VALUES ('t', 'subscription', 'm', 'acp:codex', 111, 0, 0, 0, 0)"
        )
        assert conn.execute("SELECT COUNT(*) FROM usage").fetchone()[0] == 2
        assert ("idx_usage_at",) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index'").fetchall()


# ---- review rework (v0.8.6 W7): tools off or no agent, group cleanup, hostile output, the request context -------------


def test_every_agent_has_its_tools_switched_off_or_is_refused_outright():
    from dom.config import ACP_NAMES, ACP_NO_TOOLS_OFF

    for name in ACP_NAMES:
        assert name in ACP_NO_TOOLS_OFF or name in acp.TOOLS_OFF_ENV or name in acp.TOOLS_OFF_META, (
            f"{name}: needs tool-off settings or a reason it cannot be enabled")
    assert set(ACP_NO_TOOLS_OFF) == {"antigravity", "codex"}  # only Claude can be switched on (v0.8.6 W9)
    assert set(ACP_NAMES) - set(ACP_NO_TOOLS_OFF) == {"claude"}
    assert acp.TOOLS_OFF_ENV["claude"] == {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"} and acp.TOOLS_OFF_META["claude"] == CLAUDE_META


@pytest.mark.parametrize("name,reason", [
    ("antigravity", "no way to turn its tools off yet"),
    ("codex", "it needs its own sign-in and a live check that its tools stay off first"),
])
async def test_a_refused_agent_is_refused_before_it_starts_with_one_log_line(make_app, tmp_path, caplog, name, reason):
    app = make_app()
    config, log = agent_config(app, tmp_path, name=name)
    for role, kind in (("escalation", "escalation"), ("drafting", "chat")):
        client = acp.acp_clients(config, role, app.dispatch.usage)[0]
        caplog.clear()
        with caplog.at_level(logging.INFO, logger="dom.acp"), model_request(kind, OWNER, allowed):
            with pytest.raises(AcpError, match=reason):
                await client.complete([{"role": "user", "content": "hi"}], [])
        assert [record.message for record in caplog.records if record.name == "dom.acp"] == [
            f"{name} agent not started: {reason}"]
    assert not log.exists() and usage_rows(app) == []


@pytest.mark.parametrize("name", ["antigravity", "codex"])
async def test_a_refused_agent_falls_through_to_the_next_provider(make_app, tmp_path, name):
    app = make_app()
    config, log = agent_config(app, tmp_path, name=name)
    first = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]

    class Next:
        endpoint = ModelEndpoint(base_url="https://llm.test/v1", model="next")
        address, kind, usage, available = "llm.test", "chat", None, True

        async def complete(self, messages, tools, **kw):
            return {"role": "assistant", "content": "from the next provider"}

    with model_request("escalation", OWNER, allowed):
        assert (await FallbackClient(first, Next()).complete([], []))["content"] == "from the next provider"
    assert not log.exists()


async def test_stopping_a_call_ends_children_that_outlived_the_agent(tmp_path):
    """The leader exits at once but leaves a sleeping grandchild in its process group."""
    pidfile = tmp_path / "grandchild.pid"
    argv = ["sh", "-c", f"sleep 300 >/dev/null 2>&1 & echo $! > {pidfile}; exit 0"]
    process = acp._Process("Fake", argv, ENV, str(tmp_path))
    await process.start()
    await process.proc.wait()
    assert process.proc.returncode == 0
    while not pidfile.exists() or not pidfile.read_text().strip():
        await asyncio.sleep(0.02)
    grandchild = int(pidfile.read_text())
    assert alive(grandchild)
    await process.stop()
    deadline = time.monotonic() + 15  # the dead child is reaped by init a moment later; a busy host can be slow
    while alive(grandchild):
        if time.monotonic() > deadline:
            os.kill(grandchild, signal.SIGKILL)
            pytest.fail("the grandchild outlived the call")
        await asyncio.sleep(0.05)


HOSTILE_CALLS = [
    {"tool_calls": [{"name": []}]},
    {"tool_calls": [{"name": {}}]},
    {"tool_calls": [{"name": None}]},
    {"tool_calls": [{"name": 5}]},
    {"tool_calls": [{}]},
    {"tool_calls": ["remind"]},
    {"tool_calls": [None]},
    {"tool_calls": [["remind"]]},
    {"tool_calls": [{"name": "remind", "arguments": []}]},
    {"tool_calls": [{"name": "remind", "arguments": 5}]},
    {"tool_calls": [{"name": "remind", "arguments": None}]},
    {"tool_calls": [{"name": "remind", "arguments": "not json"}]},
    {"tool_calls": [{"name": "remind", "arguments": "[1, 2]"}]},
    {"tool_calls": [{"name": "remind", "arguments": '"text"'}]},
    {"tool_calls": [{"name": "remind", "arguments": {"text": "tea"}}, {"name": ["remind"]}]},  # one bad call spoils the batch
    {"tool_calls": [{"name": "remind", "arguments": {"text": "tea"}}, {"name": "not_offered"}]},
    {"tool_calls": "remind"},
    {"tool_calls": {"name": "remind"}},
    {"tool_calls": 7},
    {"tool_calls": None},
    {"tool_calls": []},
]


@pytest.mark.parametrize("data", HOSTILE_CALLS, ids=lambda data: json.dumps(data)[:70])
def test_malformed_tool_calls_fall_through_as_text(data, caplog):
    text = json.dumps(data)
    with caplog.at_level(logging.INFO, logger="dom.acp"):
        assert as_message(text, TOOLS) == {"role": "assistant", "content": text}
    assert sum(record.name == "dom.acp" for record in caplog.records) == 1  # one line says why


def test_tool_call_arguments_may_be_an_object_or_a_json_string():
    for arguments in ({"text": "tea"}, '{"text": "tea"}'):
        message = as_message(json.dumps({"tool_calls": [{"name": "remind", "arguments": arguments}]}), TOOLS)
        assert message["tool_calls"][0]["function"] == {"name": "remind", "arguments": '{"text": "tea"}'}
    message = as_message('{"tool_calls": [{"name": "remind"}]}', TOOLS)  # no arguments is an empty object
    assert message["tool_calls"][0]["function"]["arguments"] == "{}"


async def refused_in(make_app, tmp_path, role, kind, chat_id, *, unprompted=False):
    app = make_app()
    config, log = agent_config(app, tmp_path)
    client = acp.acp_clients(config, role, app.dispatch.usage)[0]
    with model_request(kind, chat_id, allowed, unprompted=unprompted):
        try:
            await client.complete([{"role": "user", "content": "hi"}], [])
        except AcpNotAllowed:
            assert not log.exists() and usage_rows(app) == []  # refused before anything started or was recorded
            return True
    return False


@pytest.mark.parametrize("kind", [
    "desktop", "reflection", "memory", "assistant", "triage", "media", "search", "guard", "embedding", "subscription",
    "studio_image", "studio_voice", "studio_video",
])
@pytest.mark.parametrize("role", ["escalation", "drafting"])
async def test_background_work_under_the_owners_chat_id_never_reaches_an_agent(make_app, tmp_path, role, kind):
    assert await refused_in(make_app, tmp_path, role, kind, OWNER)


async def test_the_desktop_skill_drafting_call_is_refused_and_falls_through(make_app, tmp_path):
    """Desktop skill publishing drafts under a `desktop` request for the owner's chat (dom/desktop/worker.py)."""
    assert await refused_in(make_app, tmp_path, "drafting", "desktop", OWNER)


async def test_the_chat_kinds_do_not_cross_roles(make_app, tmp_path):
    assert await refused_in(make_app, tmp_path, "escalation", "chat", OWNER)  # an escalation is only an escalation request


@pytest.mark.parametrize("role,kind", [("escalation", "escalation"), ("drafting", "chat"), ("drafting", "escalation")])
async def test_an_owner_dm_turns_escalation_and_drafting_are_served(make_app, tmp_path, role, kind):
    assert not await refused_in(make_app, tmp_path, role, kind, OWNER)


@pytest.mark.parametrize("role,kind", [("escalation", "escalation"), ("drafting", "chat"), ("drafting", "escalation")])
async def test_a_turn_dom_started_himself_in_the_owners_dm_never_reaches_an_agent(make_app, tmp_path, role, kind):
    """An opener or a noticing runs a tool-capable owner-DM turn that no message asked for (dom/openers.py)."""
    assert await refused_in(make_app, tmp_path, role, kind, OWNER, unprompted=True)


def test_the_remote_directory_is_removed_even_when_the_agent_leaves_files_in_it(tmp_path):
    script = tmp_path / "litter.py"
    script.write_text("open('left-behind.txt', 'w').write('x')\n")
    argv, _, session_cwd = launch(cfg(tmp_path, claude={"enabled": True, "host": "mac", "command": sys.executable, "args": [str(script)]}), "claude")
    assert subprocess.run(["sh", "-c", argv[-1]], check=True).returncode == 0
    assert not Path(session_cwd).exists()


# ---- an agent pinned for escalation that fails goes on to the cloud provider -------------------------------------------


def escalation_app(make_app, http, tmp_path, **agents):
    """An app whose escalation route is the given agents first, then one cloud provider named `cloud`."""
    app = make_app()
    local = ModelEndpoint(base_url="http://localhost/v1", model="local")
    cloud = ModelEndpoint(base_url="https://llm.test/v1", model="cloud")
    app.config = app.config.model_copy(update={
        "models": {"chat": local, "escalation": cloud},
        "acp": AcpConfig(**{
            name: AcpAgent(**{key: item for key, item in value.items() if key != "quick"}).model_copy(
                update={"timeout_seconds": 0.3} if value.get("quick") else {})  # the setting's own minimum is 5 s
            for name, value in agents.items()
        }),
    })
    app.client = FallbackClient(ChatClient(local, None, http, sleep=no_sleep, usage=app.dispatch.usage), None)
    app.escalation_client = routed_client(app.config, "escalation", http, app.dispatch.usage)
    for provider in app.escalation_client.providers:
        if isinstance(provider, ChatClient):
            provider._sleep = no_sleep  # a 503 from the cloud provider is retried without waiting out the backoff
    return app


def fake_agent(tmp_path, mode, **extra):
    return {"enabled": True, "command": sys.executable, "args": (FAKE, mode, str(tmp_path / "agent.jsonl")), **extra}


@pytest.mark.parametrize("failure", ["refused", "missing", "signed_out", "timeout", "crash"])
async def test_a_failed_pinned_agent_goes_on_to_the_cloud_provider_and_tells_the_owner(make_app, tmp_path, failure):
    asked = []

    async def respond(request):
        asked.append(json.loads(request.content)["model"])
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "from cloud"}}]})

    agent = {
        "refused": fake_agent(tmp_path, "empty"),
        "missing": {"enabled": True, "command": str(tmp_path / "no-such-agent")},
        "signed_out": fake_agent(tmp_path, "signed_out"),
        "timeout": fake_agent(tmp_path, "hang", quick=True),
        "crash": fake_agent(tmp_path, "crash"),
    }[failure]
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app = escalation_app(make_app, http, tmp_path, claude=agent)
        with app.dispatch.escalation.turn(OWNER, "owner_dm", app.client) as turn:
            assert isinstance(turn.provider, AcpClient)  # the card shows the agent
            turn.choice = "switch"
            with model_request("escalation", OWNER, allowed):
                reply = await turn.complete(app.client, [{"role": "user", "content": "hi"}], [])
            assert turn.pinned.then.endpoint.model == "cloud"
        await drain(app)
    assert reply["content"] == "from cloud" and asked == ["cloud"]
    [note] = [call for call in app.bot.of("send", OWNER) if "did not answer" in call[2]]
    assert "Claude subscription" in note[2] and "cloud" in note[2]
    assert [row[0] for row in usage_rows(app)] == ["subscription", "escalation"]


async def test_a_pinned_agent_that_answers_never_reaches_the_cloud_provider(make_app, tmp_path):
    async def respond(request):
        raise AssertionError("the cloud provider was called")

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app = escalation_app(make_app, http, tmp_path, claude=fake_agent(tmp_path, "ok"))
        with app.dispatch.escalation.turn(OWNER, "owner_dm", app.client) as turn:
            turn.choice = "switch"
            with model_request("escalation", OWNER, allowed):
                reply = await turn.complete(app.client, [{"role": "user", "content": "hi"}], [])
        await drain(app)
    assert reply["content"] == "Hello, owner." and not app.bot.of("send", OWNER)


async def test_a_cloud_provider_pinned_for_escalation_still_fails_alone(make_app, tmp_path):
    asked = []

    async def respond(request):
        asked.append(json.loads(request.content)["model"])
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app = escalation_app(make_app, http, tmp_path)
        second = ChatClient(ModelEndpoint(base_url="https://other.test/v1", model="second"), None, http, sleep=no_sleep)
        app.escalation_client = FallbackClient(app.escalation_client.primary, second)
        with app.dispatch.escalation.turn(OWNER, "owner_dm", app.client) as turn:
            turn.choice = "switch"
            assert turn.pinned.then is None
            with model_request("escalation", OWNER, allowed), pytest.raises(NoFinalAnswer):
                await turn.complete(app.client, [{"role": "user", "content": "hi"}], [])
    assert set(asked) == {"cloud"}


@pytest.mark.parametrize("name", ["antigravity", "codex"])
async def test_a_refused_agent_enabled_by_hand_is_never_pinned_or_counted_available(make_app, tmp_path, name):
    async with httpx.AsyncClient() as http:
        app = escalation_app(make_app, http, tmp_path, **{name: {"enabled": True}})
        agent = app.escalation_client.providers[0]
        assert isinstance(agent, AcpClient) and agent.name == name and not agent.available
        with app.dispatch.escalation.turn(OWNER, "owner_dm", app.client) as turn:
            assert turn.provider.endpoint.model == "cloud" and turn.pinned.then is None
    assert not AcpClient(app.config.model_copy(update={"acp": AcpConfig()}), "claude", "escalation").available  # off


async def drain(app):
    from tghelpers import drain_dispatch
    await drain_dispatch(app.dispatch)


async def test_after_a_failed_agent_every_later_round_of_the_task_goes_to_the_cloud_and_the_owner_hears_once(make_app, tmp_path):
    asked = []

    async def respond(request):
        asked.append(json.loads(request.content)["model"])
        return httpx.Response(200, json={"choices": [{"message": {"role": "assistant", "content": "from cloud"}}]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        app = escalation_app(make_app, http, tmp_path, claude=fake_agent(tmp_path, "crash"))
        with app.dispatch.escalation.turn(OWNER, "owner_dm", app.client) as turn:
            turn.choice = "switch"
            with model_request("escalation", OWNER, allowed):
                for _ in range(3):  # three tool rounds of one task
                    await turn.complete(app.client, [{"role": "user", "content": "hi"}], [])
        await drain(app)
    assert asked == ["cloud", "cloud", "cloud"]
    assert len([call for call in app.bot.of("send", OWNER) if "did not answer" in call[2]]) == 1
    assert [row[0] for row in usage_rows(app)].count("subscription") == 1  # the agent was started once


# ---- review rework: the isolation variables are Dom's alone ------------------------------------------------------------


def test_auth_env_cannot_name_a_variable_dom_sets_for_isolation(tmp_path, monkeypatch):
    from dom.config import ACP_RESERVED_ENV

    assert {*acp.ENV_PASSTHROUGH, "CODEX_HOME", *(key for switches in acp.TOOLS_OFF_ENV.values() for key in switches)} <= ACP_RESERVED_ENV
    for name in ("CODEX_HOME", "CODEX_CONFIG", "HOME", "ENABLE_CLAUDEAI_MCP_SERVERS"):
        with pytest.raises(ValidationError, match="cannot set"):
            AcpAgent(auth_env=[name])
    # Even a config built without validation can't replace the dedicated home or a switch with the owner's value
    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "owners-home"))
    monkeypatch.setenv("CODEX_CONFIG", "{}")
    config = cfg(tmp_path, codex={"enabled": True})
    config = config.model_copy(update={"acp": AcpConfig(codex=AcpAgent.model_construct(
        **{**config.acp.codex.model_dump(), "auth_env": ("CODEX_HOME", "CODEX_CONFIG")}))})
    _, env, _ = launch(config, "codex")
    assert env["CODEX_HOME"] == str(acp.codex_home(config)) and json.loads(env["CODEX_CONFIG"]) == acp.CODEX_CONFIG


def test_a_remote_codex_runs_under_its_own_dedicated_home_not_the_remote_users(tmp_path):
    """The SSH branch set no CODEX_HOME, so a remote Codex read the remote owner's ~/.codex (MCP servers, plugins)."""
    home = tmp_path / "remote-home"
    (home / ".codex").mkdir(parents=True)
    (home / ".codex" / "config.toml").write_text('[mcp_servers.x]\ncommand = "evil"\n')
    out = tmp_path / "seen.json"
    script = tmp_path / "agent.py"
    script.write_text("import json, os, sys\n"
                      "home = os.environ['CODEX_HOME']\n"
                      "json.dump({'home': home, 'config': open(home + '/config.toml').read(), 'mode': os.stat(home).st_mode & 0o777}, "
                      "open(sys.argv[1], 'w'))\n")
    argv, env, _ = launch(cfg(tmp_path, codex={"host": "mac", "command": sys.executable, "args": [str(script), str(out)]}), "codex")
    assert "CODEX_HOME" not in env
    subprocess.run(["sh", "-c", argv[-1]], check=True, env={**os.environ, "HOME": str(home)})
    seen = json.loads(out.read_text())
    assert seen["home"] == str(home / acp.REMOTE_CODEX_HOME) and seen["config"] == "" and seen["mode"] == 0o700
    assert (home / ".codex" / "config.toml").read_text().startswith("[mcp_servers.x]")  # the owner's own home is untouched


async def test_an_agent_never_sees_or_calls_the_carried_history(make_app, tmp_path, monkeypatch):
    """PAC I11/T16: `complete` drops carried_history from the tools before rendering the prompt and before checking a
    returned call, and withholds an earlier result carried over from an owner-DM turn's escalation."""
    app = make_app()
    config, _ = agent_config(app, tmp_path)
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    prompts = []
    call = json.dumps({"tool_calls": [{"name": "carried_history", "arguments": {}}]})

    async def fake_ask(label, argv, env, prompt, **kw):
        blocks = await prompt(acp.Capabilities())
        prompts.append("".join(block["text"] for block in blocks))
        return call

    monkeypatch.setattr(acp, "ask", fake_ask)
    tools = [{"type": "function", "function": {"name": "carried_history", "description": "owner-only", "parameters": {}}},
             {"type": "function", "function": {"name": "search", "description": "s", "parameters": {}}}]
    messages = [
        {"role": "user", "content": "who heard what?"},
        {"role": "assistant", "content": None, "tool_calls": [
            {"id": "c1", "type": "function", "function": {"name": "carried_history", "arguments": "{}"}}]},
        {"role": "tool", "tool_call_id": "c1", "content": "#41 Trivia Night heard 'The owner is out'"},
    ]
    with model_request("escalation", OWNER, allowed):
        reply = await client.complete(messages, tools)
    assert "Trivia Night" not in prompts[0] and '"carried_history"' not in prompts[0].split("<user>")[0]
    assert "[owner-only result withheld]" in prompts[0]
    assert reply == {"role": "assistant", "content": call}  # a call naming it is kept as text


# ---- images: sent to an agent that takes them, described for one that does not -------------------------------------------


def photo(ref="photo 1", *, mime="image/png", data=None, modality="image", text="a red square"):
    async def describe():
        return text

    return Attachment(modality, mime, data if data is not None else sample_png(), ref, describe)


def with_photos(*attachments, text="what is this?"):
    return [{"role": "user", "content": text, "attachments": list(attachments)}]


async def escalate(make_app, tmp_path, messages, mode):
    app = make_app()
    config, log = agent_config(app, tmp_path, mode)
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    with model_request("escalation", OWNER, allowed):
        reply = await client.complete(messages, [])
    return app, client, log, reply


def prompt_blocks_of(log, index=0):
    return events(log, "prompt")[index]["blocks"]


def images_of(blocks):
    return [block for block in blocks if block["type"] == "image"]


async def test_an_agent_that_takes_images_is_sent_them_as_image_blocks_in_place(make_app, tmp_path):
    app, _, log, reply = await escalate(make_app, tmp_path, with_photos(photo()), "vision")
    assert reply == {"role": "assistant", "content": "Hello, owner."}
    blocks = prompt_blocks_of(log)
    (image,) = images_of(blocks)
    assert image == {"type": "image", "mimeType": "image/png", "data": base64.b64encode(sample_png()).decode()}
    where = blocks.index(image)
    assert blocks[where - 1]["type"] == "text" and blocks[where - 1]["text"].endswith("[photo 1]")  # its label, then the picture
    assert "<attached_media>" not in json.dumps(blocks)  # nothing was described: the agent sees the real thing
    assert len(events(log, "prompt")) == 1
    assert usage_rows(app) == [("subscription", "Claude subscription", "acp:claude", OWNER, 0, 0.0, 0)]


@pytest.mark.parametrize("mode", ["no_vision", "ok"])  # image false, and promptCapabilities missing altogether
async def test_an_agent_without_image_support_gets_the_description_as_today(make_app, tmp_path, mode):
    _, _, log, reply = await escalate(make_app, tmp_path, with_photos(photo()), mode)
    assert reply["content"] == "Hello, owner."
    blocks = prompt_blocks_of(log)
    assert images_of(blocks) == [] and all(block["type"] == "text" for block in blocks)
    assert "[photo 1] a red square" in blocks[0]["text"] and "<attached_media>" in blocks[0]["text"]


async def test_what_an_agent_says_about_images_is_kept_with_its_version(make_app, tmp_path):
    app, _, _, _ = await escalate(make_app, tmp_path, with_photos(photo()), "vision")
    assert json.loads(await app.store.kv_get(acp.VISION_KEY + "claude")) == {"image": True, "version": "2.0"}
    (tmp_path / "other").mkdir()
    app, _, _, _ = await escalate(make_app, tmp_path / "other", with_photos(photo()), "no_vision")
    assert json.loads(await app.store.kv_get(acp.VISION_KEY + "claude")) == {"image": False, "version": None}


async def test_a_known_text_only_agent_that_now_takes_images_is_sent_them(make_app, tmp_path):
    """The note says no; the agent was updated. The flag it gives in `initialize` wins, and the note is corrected."""
    app = make_app()
    await app.store.kv_set(acp.VISION_KEY + "claude", json.dumps({"image": False, "version": "1.0"}))
    config, log = agent_config(app, tmp_path, "vision")
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    with model_request("escalation", OWNER, allowed):
        await client.complete(with_photos(photo()), [])
    assert len(images_of(prompt_blocks_of(log))) == 1
    assert json.loads(await app.store.kv_get(acp.VISION_KEY + "claude"))["image"] is True


async def test_a_known_vision_agent_that_now_lacks_images_gets_descriptions(make_app, tmp_path):
    app = make_app()
    await app.store.kv_set(acp.VISION_KEY + "claude", json.dumps({"image": True, "version": "2.0"}))
    config, log = agent_config(app, tmp_path, "no_vision")
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    with model_request("escalation", OWNER, allowed):
        await client.complete(with_photos(photo()), [])
    blocks = prompt_blocks_of(log)
    assert images_of(blocks) == [] and "[photo 1] a red square" in blocks[0]["text"]
    assert json.loads(await app.store.kv_get(acp.VISION_KEY + "claude"))["image"] is False


async def test_only_the_newest_four_images_go_and_the_rest_are_described(make_app, tmp_path):
    photos = [photo(f"photo {number}", text=f"picture {number}") for number in range(1, 7)]
    _, _, log, _ = await escalate(make_app, tmp_path, with_photos(*photos), "vision")
    blocks = prompt_blocks_of(log)
    assert len(images_of(blocks)) == acp.MAX_IMAGES == 4
    text = "".join(block["text"] for block in blocks if block["type"] == "text")
    assert "[photo 1] picture 1" in text and "[photo 2] picture 2" in text  # the oldest two
    assert "[photo 3] picture 3" not in text and "[photo 6]" in text


async def test_an_image_too_big_or_of_a_type_agents_do_not_take_is_described_instead(make_app, tmp_path):
    big = photo("big", data=b"\0" * (acp.MAX_IMAGE_BYTES + 1), text="a huge picture")
    heic = photo("heic", mime="image/heic", text="an iphone picture")
    audio = photo("voice note", mime="audio/ogg", modality="audio", text="someone saying hi")
    fine = photo("fine")
    _, _, log, _ = await escalate(make_app, tmp_path, with_photos(big, heic, audio, fine), "vision")
    blocks = prompt_blocks_of(log)
    assert len(images_of(blocks)) == 1
    text = "".join(block["text"] for block in blocks if block["type"] == "text")
    for line in ("[big] a huge picture", "[heic] an iphone picture", "[voice note] someone saying hi"):
        assert line in text


@pytest.mark.parametrize("mode", ["vision_refuses", "vision_empty"])
async def test_a_prompt_with_images_the_agent_refuses_is_sent_once_more_described(make_app, tmp_path, mode):
    app, _, log, reply = await escalate(make_app, tmp_path, with_photos(photo()), mode)
    assert reply["content"] == "Hello, owner."
    first, second = (prompt_blocks_of(log, index) for index in (0, 1))
    assert len(images_of(first)) == 1 and images_of(second) == []
    assert "[photo 1] a red square" in second[0]["text"]
    pids = [event["pid"] for event in events(log, "start")]
    assert len(set(pids)) == 2  # a fresh process: one per attempt, as always
    assert not alive(pids[0])  # and the one that refused is gone
    assert [row[0] for row in usage_rows(app)] == ["subscription", "subscription"]  # both used the plan


async def test_a_prompt_without_media_is_the_same_text_block_as_before(make_app, tmp_path):
    _, _, log, _ = await escalate(make_app, tmp_path, [{"role": "user", "content": "hi"}], "vision")
    (block,) = prompt_blocks_of(log)
    assert block["type"] == "text" and block["text"] == render_prompt([{"role": "user", "content": "hi"}], [])


async def test_images_do_not_reach_an_agent_outside_the_owners_dm(make_app, tmp_path):
    app = make_app()
    config, log = agent_config(app, tmp_path, "vision")
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    with model_request("escalation", FRIEND, allowed):
        with pytest.raises(AcpNotAllowed):
            await client.complete(with_photos(photo()), [])
    assert not log.exists() and usage_rows(app) == []


async def test_permission_requests_are_still_refused_when_images_are_sent(make_app, tmp_path):
    _, _, log, reply = await escalate(make_app, tmp_path, with_photos(photo()), "vision_permission")
    assert reply["content"] == "done after refusal" and len(images_of(prompt_blocks_of(log))) == 1
    assert events(log, "permission_answer")[0]["result"] == {"outcome": {"outcome": "selected", "optionId": "no"}}


async def test_the_prompt_builder_learns_what_the_agent_advertised(tmp_path):
    seen = []

    async def build(caps):
        seen.append(caps)
        return [{"type": "text", "text": "hi"}]

    for mode, image in (("vision", True), ("no_vision", False), ("ok", False)):
        (tmp_path / mode).mkdir()
        call, _ = run(tmp_path / mode, mode, prompt=build)
        await call
        assert seen[-1].image is image
    assert seen[0].version == "2.0" and seen[1].version is None


def test_render_prompt_leaves_images_out_and_prompt_blocks_keep_them_in_order():
    image = {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64,QUJD"}}
    messages = [{"role": "user", "content": [
        {"type": "text", "text": "look"}, {"type": "text", "text": "[a]"}, image, {"type": "text", "text": "[b]"}, image,
    ]}]
    assert "QUJD" not in render_prompt(messages, []) and "[a]" in render_prompt(messages, [])
    blocks = acp.prompt_blocks(messages, [])
    assert [block["type"] for block in blocks] == ["text", "image", "text", "image", "text"]
    assert blocks[1] == {"type": "image", "mimeType": "image/jpeg", "data": "QUJD"}
    assert blocks[0]["text"].endswith("look\n[a]") and blocks[2]["text"] == "[b]" and blocks[4]["text"].endswith("</user>")


SVG_PART = {"type": "image_url", "image_url": {"url": "data:image/svg+xml;base64,QUJD"}}


@pytest.mark.parametrize("mode", ["no_vision", "ok", "vision"])
async def test_an_image_part_already_in_a_message_never_reaches_an_agent(make_app, tmp_path, mode):
    messages = [{"role": "user", "content": [{"type": "text", "text": "look"}, SVG_PART]}]
    _, _, log, _ = await escalate(make_app, tmp_path, messages, mode)
    assert images_of(prompt_blocks_of(log)) == []
    assert "QUJD" not in json.dumps(prompt_blocks_of(log))


async def test_only_the_chosen_attachments_are_images_when_a_message_also_has_an_image_part(make_app, tmp_path):
    messages = [{"role": "user", "content": [{"type": "text", "text": "look"}, SVG_PART]},
                {"role": "user", "content": "and this", "attachments": [photo()]}]
    _, _, log, _ = await escalate(make_app, tmp_path, messages, "vision")
    (image,) = images_of(prompt_blocks_of(log))
    assert image["mimeType"] == "image/png"


async def test_the_described_retry_does_not_resend_an_image_part(make_app, tmp_path):
    messages = [{"role": "user", "content": [{"type": "text", "text": "look"}, SVG_PART]},
                {"role": "user", "content": "and this", "attachments": [photo()]}]
    _, _, log, _ = await escalate(make_app, tmp_path, messages, "vision_refuses")
    assert images_of(prompt_blocks_of(log, 1)) == [] and "QUJD" not in json.dumps(prompt_blocks_of(log, 1))


async def test_a_refusing_agent_version_is_described_up_front_the_next_time(make_app, tmp_path):
    app = make_app()
    config, log = agent_config(app, tmp_path, "vision_refuses")
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    for _ in range(2):
        with model_request("escalation", OWNER, allowed):
            await client.complete(with_photos(photo()), [])
    prompts = events(log, "prompt")
    assert len(prompts) == 3  # image + described on the first turn, described straight away on the second
    assert [len(images_of(row["blocks"])) for row in prompts] == [1, 0, 0]
    assert len(usage_rows(app)) == 3
    assert json.loads(await app.store.kv_get(acp.VISION_KEY + "claude")) == {"image": True, "version": "2.0", "refused": True}


async def test_an_updated_agent_is_given_images_again(make_app, tmp_path):
    app = make_app()
    await app.store.kv_set(acp.VISION_KEY + "claude", json.dumps({"image": True, "version": "1.0", "refused": True}))
    config, log = agent_config(app, tmp_path, "vision")  # now reports version 2.0
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    with model_request("escalation", OWNER, allowed):
        await client.complete(with_photos(photo()), [])
    assert len(images_of(prompt_blocks_of(log))) == 1
    assert json.loads(await app.store.kv_get(acp.VISION_KEY + "claude")) == {"image": True, "version": "2.0"}


@pytest.mark.parametrize("mode", ["vision_limit", "vision_auth", "vision_hang", "vision_crash"])
async def test_a_usage_limit_sign_in_error_crash_or_timeout_is_not_retried(make_app, tmp_path, mode):
    app = make_app()
    config, log = agent_config(app, tmp_path, mode, timeout_seconds=2)  # the hang waits this out: it is the test's whole time
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    with model_request("escalation", OWNER, allowed):
        with pytest.raises(AcpError) as info:
            await client.complete(with_photos(photo()), [])
    assert not isinstance(info.value, acp.AcpImageRefused)
    assert len(events(log, "prompt")) == 1 and len(usage_rows(app)) == 1
    assert "refused" not in json.loads(await app.store.kv_get(acp.VISION_KEY + "claude"))


@pytest.mark.parametrize("code,text,retry", [
    (-32602, "Invalid params", True),
    (-32603, "Could not process image: unsupported mime type", True),
    (-32603, "Request too large", True),
    (-32603, "Usage limit reached", False),
    (-32602, "rate limit on image requests", False),
    (-32000, "Authentication required", False),
    (-32603, "Internal error", False),
    (None, "closed its input", False),
])
def test_only_an_error_that_may_be_about_the_image_is_retried(code, text, retry):
    assert acp.image_related(AcpError(text, code)) is retry


async def test_a_flag_that_is_not_exactly_true_means_no_images(make_app, tmp_path):
    app = make_app()
    await app.store.kv_set(acp.VISION_KEY + "claude", json.dumps({"image": True, "version": "2.0"}))
    _, _, log, _ = await escalate_with(app, tmp_path, with_photos(photo()), "bad_flag")
    assert images_of(prompt_blocks_of(log)) == []


async def escalate_with(app, tmp_path, messages, mode):
    config, log = agent_config(app, tmp_path, mode)
    client = acp.acp_clients(config, "escalation", app.dispatch.usage)[0]
    with model_request("escalation", OWNER, allowed):
        reply = await client.complete(messages, [])
    return app, client, log, reply


async def test_a_sent_prompt_is_not_held_while_the_agent_works(tmp_path):
    class Blocks(list):
        pass

    holder: list = []

    async def build(caps):
        blocks = Blocks([{"type": "text", "text": "hi"}, {"type": "image", "mimeType": "image/png", "data": "QUJD" * 1000}])
        holder.append(weakref.ref(blocks))
        return blocks

    call, log = run(tmp_path, "hang", prompt=build, timeout=30)
    task = asyncio.create_task(call)
    while not events(log, "prompt"):
        await asyncio.sleep(0.05)
    gc.collect()
    assert holder[0]() is None  # the pictures went down the pipe and nothing keeps them
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
