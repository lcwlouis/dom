"""Engine B (coding-agency design §1, §2, §6): the Docker Sandboxes launcher, its network proof, the tools-on ACP run
and its limits, against a fake `sbx` and a fake coding agent. No sandbox, agent or subscription is ever used here."""

import asyncio
import json
import os
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from dom import acp
from dom.config import BuildsConfig, SubscriptionBuildsConfig
from dom.desktop import subscription
from dom.desktop.subscription import EngineError

FIXTURES = Path(__file__).parent / "fixtures"
AGENT = str(FIXTURES / "fake_build_agent.py")


@pytest.fixture(autouse=True)
def quick_stops(monkeypatch):
    monkeypatch.setattr(acp, "CANCEL_GRACE", 0.3)
    monkeypatch.setattr(acp, "STOP_GRACE", 0.5)


def fake_sbx(tmp_path, mode="ok", agent_mode="build", **settings):
    """Settings whose `sbx` is the fake, in `mode`, with the fake agent as the adapter; and the two logs."""
    sbx_log, agent_log = tmp_path / "sbx.jsonl", tmp_path / "agent.jsonl"
    script = tmp_path / "sbx"
    script.write_text(f"#!/bin/sh\nexec {sys.executable} {FIXTURES / 'fake_sbx.py'} {mode} {sbx_log} \"$@\"\n")
    script.chmod(0o755)
    values = {"enabled": True, "sbx": str(script), "command": [sys.executable, AGENT, agent_mode, str(agent_log)]}
    return SubscriptionBuildsConfig(**(values | settings)), sbx_log, agent_log


def lines(path, event=None):
    rows = [json.loads(line) for line in Path(path).read_text().splitlines()] if Path(path).exists() else []
    return [row for row in rows if event is None or row["event"] == event]


def calls(sbx_log):
    return [row["args"][1:] for row in lines(sbx_log, "call")]


# ---- config ------------------------------------------------------------------------------------------------------------


def test_engine_b_is_off_by_default_with_the_design_limits():
    settings = BuildsConfig().subscription
    assert settings.enabled is False
    assert (settings.agent, settings.minutes, settings.max_steps) == ("claude", 20, 50)
    assert settings.allowed_hosts() == ("api.anthropic.com",)
    assert settings.adapter() == ["claude-agent-acp"]
    assert SubscriptionBuildsConfig(agent="codex").adapter() == ["codex-acp"]


def test_codex_reaches_its_chatgpt_plan_hosts_as_well_as_the_api():
    """A ChatGPT-plan login (the subscription engine B is for) talks to chatgpt.com and renews at auth.openai.com (BS7)."""
    hosts = SubscriptionBuildsConfig(agent="codex").allowed_hosts()
    assert hosts == ("api.openai.com", "chatgpt.com", "auth.openai.com")
    assert not set(hosts) & set(subscription.PROBES)  # still a check that the rest is denied


@pytest.mark.parametrize("host", ["https://api.anthropic.com", "api.anthropic.com:443", "*.anthropic.com", "localhost"])
def test_a_host_must_be_a_plain_name(host):
    with pytest.raises(ValidationError):
        SubscriptionBuildsConfig(hosts=[host])


def test_the_adapter_cannot_start_with_an_option():
    with pytest.raises(ValidationError):
        SubscriptionBuildsConfig(command=["--yolo"])


# ---- the launch --------------------------------------------------------------------------------------------------------


def test_the_agent_is_started_only_by_sbx_exec_in_the_builds_own_sandbox(tmp_path):
    settings = SubscriptionBuildsConfig(sbx="/opt/sbx")
    argv = subscription.launch(settings, "dom-build-d12", tmp_path)
    assert argv == ["/opt/sbx", "--no-input", "exec", "-i", "-w", str(tmp_path), "-e", "ENABLE_CLAUDEAI_MCP_SERVERS=false",
                    "dom-build-d12", "--", "claude-agent-acp"]
    assert "-t" not in argv  # stdio, no terminal


def test_codex_runs_with_web_search_and_context_files_off(tmp_path):
    argv = subscription.launch(SubscriptionBuildsConfig(agent="codex"), "dom-build-d1", tmp_path)
    config = json.loads(argv[argv.index("-e") + 1].partition("=")[2])
    assert config == {"web_search": "disabled", "project_doc_max_bytes": 0}


def test_the_sbx_cli_gets_no_ssh_agent_and_no_dom_secret(monkeypatch):
    monkeypatch.setenv("SSH_AUTH_SOCK", "/tmp/agent.sock")
    monkeypatch.setenv("DOM_TELEGRAM_TOKEN", "123:abc")
    monkeypatch.setenv("OPENROUTER_API_KEY", "sk-or-x")
    env = subscription.environment()
    assert "SSH_AUTH_SOCK" not in env and "DOM_TELEGRAM_TOKEN" not in env and "OPENROUTER_API_KEY" not in env
    assert set(env) <= set(subscription.ENV_PASSTHROUGH)


def test_a_sandbox_is_named_for_its_dom_and_its_task(tmp_path):
    one, two = tmp_path / "dom", tmp_path / "dom-dev"
    mine = subscription.instance(one)
    assert len(mine) == 8 and mine != subscription.instance(two) and mine == subscription.instance(one)
    assert subscription.sandbox_name(one, "D12") == f"dom-build-{mine}-d12"
    assert subscription.sandbox_name(one, "d1/../x") == f"dom-build-{mine}-d1----x"
    assert subscription.sandbox_name(one, "d1") != subscription.sandbox_name(two, "d1")  # Dev and Dom never collide
    assert subscription.sandbox_name(one, "d1").startswith(subscription.prefix(one))


async def test_a_sweep_removes_only_this_doms_sandboxes(tmp_path):
    settings, sbx_log, _ = fake_sbx(tmp_path)
    mine, other = subscription.prefix(tmp_path / "dom"), subscription.prefix(tmp_path / "dom-dev")
    (tmp_path / "sbx.jsonl.state").write_text(json.dumps([mine + "d9", other + "d9", "dom-build-d9", "someone-else"]))
    assert (await subscription.sweep(settings, tmp_path / "dom")).problem is None
    assert [args[2] for args in calls(sbx_log) if args[0] == "rm"] == [mine + "d9"]


async def test_a_sweep_runs_with_engine_b_switched_off(tmp_path):
    settings, sbx_log, _ = fake_sbx(tmp_path)
    mine = subscription.prefix(tmp_path)
    (tmp_path / "sbx.jsonl.state").write_text(json.dumps([mine + "d9"]))
    assert (await subscription.sweep(settings.model_copy(update={"enabled": False}), tmp_path)).problem is None
    assert [args[2] for args in calls(sbx_log) if args[0] == "rm"] == [mine + "d9"]


@pytest.mark.parametrize(("code", "out"), [
    (1, {"decision": "Allowed"}),  # allowed, but the command failed
    (0, {"decision": "Denied"}),  # denied, but exit 0
    (2, {"decision": "Denied"}),
])
async def test_a_policy_check_whose_exit_does_not_match_its_decision_is_an_error(monkeypatch, code, out):
    async def fake(settings, *args, timeout=0):
        return code, json.dumps(out), ""

    monkeypatch.setattr(subscription, "sbx", fake)
    with pytest.raises(EngineError, match="could not be checked"):
        await subscription._allowed(SubscriptionBuildsConfig(), "dom-build-x-d1", "api.anthropic.com")


async def test_a_policy_log_entry_without_a_count_is_an_error(monkeypatch):
    log = {"updated_at": "x", "allowed": [{"host": "api.anthropic.com:443"}], "blocked": []}

    async def fake(settings, *args, timeout=0):
        return 0, json.dumps(log), ""

    monkeypatch.setattr(subscription, "sbx", fake)
    assert "error" in await subscription.network(SubscriptionBuildsConfig(), "dom-build-x-d1")


# ---- opening the sandbox -----------------------------------------------------------------------------------------------


async def test_the_sandbox_holds_only_the_project_and_reaches_only_the_vendor(tmp_path):
    settings, sbx_log, _ = fake_sbx(tmp_path, template="docker/sandbox-templates:claude-code-acp", cpus=3, memory_gb=6)
    await subscription.open_sandbox(settings, "dom-build-d1", tmp_path / "proj")
    made = calls(sbx_log)
    assert made[0] == ["settings", "get", "ssh.agentForwardingEnabled"]
    assert made[1] == ["create", "--name", "dom-build-d1", "--cpus", "3", "--memory", "6g", "--skills", "off",
                       "--template", "docker/sandbox-templates:claude-code-acp", "claude", str(tmp_path / "proj")]
    assert ["policy", "allow", "network", "--sandbox", "dom-build-d1", "api.anthropic.com"] in made
    checked = [args[-1] for args in made if args[:3] == ["policy", "check", "network"]]
    assert all(args[3] == "--json" for args in made if args[:3] == ["policy", "check", "network"])
    assert checked == ["api.anthropic.com", *subscription.PROBES]
    assert not any(args[0] == "rm" for args in made)
    assert all("SSH_AUTH_SOCK" not in row["env_keys"] for row in lines(sbx_log, "call"))


async def test_ssh_agent_forwarding_must_be_off_before_anything_is_made(tmp_path):
    settings, sbx_log, _ = fake_sbx(tmp_path, "ssh_on")
    with pytest.raises(EngineError, match="ssh.agentForwardingEnabled false"):
        await subscription.open_sandbox(settings, "dom-build-d1", tmp_path)
    assert [args[0] for args in calls(sbx_log)] == ["settings"]


@pytest.mark.parametrize(("mode", "words"), [
    ("balanced", "could reach pypi.org"), ("vendor_denied", "do not allow api.anthropic.com"),
    ("check_error", "could not be checked"), ("check_text", "could not be checked"),
    ("check_no_decision", "could not be checked"),
])
async def test_a_sandbox_whose_network_is_not_the_vendor_alone_is_removed_before_it_runs(tmp_path, mode, words):
    settings, sbx_log, _ = fake_sbx(tmp_path, mode)
    with pytest.raises(EngineError, match=words):
        await subscription.open_sandbox(settings, "dom-build-d1", tmp_path)
    assert calls(sbx_log)[-1] == ["rm", "--force", "dom-build-d1"]


async def test_a_sandbox_that_cannot_be_made_says_so_and_is_removed_by_name(tmp_path):
    settings, sbx_log, _ = fake_sbx(tmp_path, "create_fails")
    with pytest.raises(EngineError, match="could not be made"):
        await subscription.open_sandbox(settings, "dom-build-d1", tmp_path)
    assert calls(sbx_log)[-1] == ["rm", "--force", "dom-build-d1"]  # a half-made microVM is not left behind


async def test_a_create_that_times_out_is_removed_by_name(tmp_path, monkeypatch):
    settings, sbx_log, _ = fake_sbx(tmp_path, "create_hangs")
    real = subscription.sbx

    async def quick(settings, *args, timeout=subscription.SBX_SECONDS):
        return await real(settings, *args, timeout=1 if args[0] == "create" else timeout)

    monkeypatch.setattr(subscription, "sbx", quick)
    with pytest.raises(EngineError, match="did not finish"):
        await subscription.open_sandbox(settings, "dom-build-d1", tmp_path)
    assert calls(sbx_log)[-1] == ["rm", "--force", "dom-build-d1"]


async def test_a_missing_sbx_is_a_plain_error(tmp_path):
    settings = SubscriptionBuildsConfig(sbx=str(tmp_path / "nowhere"))
    with pytest.raises(EngineError, match="is Docker Sandboxes installed"):
        await subscription.open_sandbox(settings, "dom-build-d1", tmp_path)


async def test_removal_never_raises_and_says_whether_the_sandbox_is_gone(tmp_path):
    settings, _, _ = fake_sbx(tmp_path, "ls_fails")  # rm fails and the list cannot be read: not known gone
    assert await subscription.remove(settings, "dom-build-d9") is False
    (tmp_path / "a").mkdir()
    settings, _, _ = fake_sbx(tmp_path / "a", "rm_fails")  # rm fails, the list still shows it
    await subscription.open_sandbox(settings, "dom-build-d1", tmp_path)
    assert await subscription.remove(settings, "dom-build-d1") is False
    assert await subscription.remove(settings, "dom-build-gone") is True  # rm fails, but it is not there
    assert await subscription.remove(SubscriptionBuildsConfig(sbx=str(tmp_path / "nowhere")), "x") is False


# ---- what it reached ---------------------------------------------------------------------------------------------------


async def test_the_policy_log_names_the_hosts_reached_and_any_beyond_the_vendor(tmp_path):
    settings, _, _ = fake_sbx(tmp_path)
    assert await subscription.network(settings, "dom-build-d1") == {
        "hosts": {"api.anthropic.com:443": 7}, "outside": [], "blocked": 2}
    settings, _, _ = fake_sbx(tmp_path, "leaky")
    assert (await subscription.network(settings, "dom-build-d1"))["outside"] == ["evil.example"]
    settings, _, _ = fake_sbx(tmp_path, "no_log")
    assert "error" in await subscription.network(settings, "dom-build-d1")
    settings, _, _ = fake_sbx(tmp_path, "odd_log")
    assert "error" in await subscription.network(settings, "dom-build-d1")


@pytest.mark.parametrize("out", [
    '{"allowed": "yes"}', '{"decision": "maybe"}', '{"allowed": true, "decision": "denied"}', '[]', 'Allowed', '',
])
def test_a_policy_check_needs_one_clear_decision(out):
    assert subscription._decision(out) is None


def test_a_policy_check_reads_an_explicit_decision():
    assert subscription._decision('{"decision": "Allowed"}') is True
    assert subscription._decision('{"result": "denied"}') is False
    assert subscription._decision('{"allowed": false, "status": "deny"}') is False


# ---- the permission policy and the claim -------------------------------------------------------------------------------

OPTIONS = [{"optionId": "yes", "kind": "allow_once"}, {"optionId": "always", "kind": "allow_always"},
           {"optionId": "no", "kind": "reject_once"}]


def ask_for(kind, *paths):
    return {"toolCall": {"kind": kind, "locations": [{"path": path} for path in paths]}, "options": OPTIONS}


@pytest.mark.parametrize(("request_", "allowed"), [
    (ask_for("edit", "/p/proj/app.py"), True),
    (ask_for("edit", "app.py"), True),
    (ask_for("execute"), True),
    (ask_for("read", "/p/proj"), True),
    (ask_for("edit", "/p/proj/../other/app.py"), False),
    (ask_for("edit", "/p/projx/app.py"), False),
    (ask_for("read", "/etc/passwd"), False),
    (ask_for("fetch", "https://example.com"), False),
    (ask_for("switch_mode"), False),
    (ask_for("other"), False),
    ({"toolCall": {"locations": []}, "options": OPTIONS}, False),  # no kind
    ({"toolCall": {"kind": "edit"}, "options": [{"optionId": "always", "kind": "allow_always"}]}, False),
])
def test_the_agent_may_work_inside_the_project_and_nowhere_else(request_, allowed):
    outcome = subscription.permission("/p/proj")(request_)
    assert acp.allows(request_, outcome) is allowed
    if allowed:
        assert outcome == {"outcome": "selected", "optionId": "yes"}  # once, never always


def test_the_claim_is_the_last_outcome_line_or_none():
    assert subscription.claim("did it\nOUTCOME: done") == "done"
    assert subscription.claim("OUTCOME: done\nthen it broke\nOUTCOME: Partial.") == "partial"
    assert subscription.claim("I'd say the outcome: done") is None
    assert subscription.claim("") is None


# ---- a run -------------------------------------------------------------------------------------------------------------


async def run(tmp_path, mode="build", agent_mode="build", *, seconds=20, max_steps=50, on_step=None):
    settings, sbx_log, agent_log = fake_sbx(tmp_path, mode, agent_mode)
    folder = tmp_path / "proj"
    folder.mkdir(exist_ok=True)
    seen = []

    async def step(steps):
        seen.append(steps)
        return await on_step(steps) if on_step else None

    argv = subscription.launch(settings, "dom-build-d1", folder)
    result = await subscription.drive(settings, argv, "build it", str(folder), seconds=seconds, max_steps=max_steps,
                                      on_step=step)
    return result, seen, folder, sbx_log, agent_log


async def test_a_run_counts_steps_answers_permissions_by_policy_and_keeps_the_claim_unchecked(tmp_path):
    result, seen, folder, sbx_log, agent_log = await run(tmp_path)
    assert (result.steps, seen, result.stopped, result.error) == (2, [1, 2], None, "")
    assert result.claim == "done" and result.text.endswith("OUTCOME: done")
    assert (folder / "app.py").read_text() == "print('hi')\n"  # the allowed edit
    answers = {row["id"]: row["result"]["outcome"] for row in lines(agent_log, "permission_answer")}
    assert answers == {"p1": {"outcome": "selected", "optionId": "yes"}, "p2": {"outcome": "selected", "optionId": "no"}}
    assert result.refused == 1
    session = lines(agent_log, "session_new")[0]["params"]
    assert session["cwd"] == str(folder) and session["mcpServers"] == []
    assert session["_meta"]["claudeCode"]["options"]["disallowedTools"] == ["WebFetch", "WebSearch"]
    assert session["_meta"]["claudeCode"]["options"]["settingSources"] == []
    started = lines(agent_log, "start")[0]
    assert started["cwd"] == str(folder) and started["env"]["ENABLE_CLAUDEAI_MCP_SERVERS"] == "false"
    assert "build it" in lines(agent_log, "prompt")[0]["text"]


async def wait_gone(pid):
    for _ in range(50):
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return True
        await asyncio.sleep(0.05)
    return False


async def test_the_same_call_over_and_over_is_stopped_as_a_loop(tmp_path):
    result, seen, *_, agent_log = await run(tmp_path, agent_mode="loop")
    assert result.stopped == "loop" and result.steps == subscription.REPEAT_STOP
    assert await wait_gone(lines(agent_log, "start")[0]["pid"])


async def test_a_run_stops_at_its_step_limit(tmp_path):
    result, seen, *_, agent_log = await run(tmp_path, agent_mode="many", max_steps=8)
    assert result.stopped == "steps" and result.steps == 8 and result.claim is None
    assert await wait_gone(lines(agent_log, "start")[0]["pid"])


class AnswersAtOnce:
    """An agent whose answer comes straight after its last tool calls, before Dom has read any of them."""

    calls = 0

    def __init__(self, label, argv, env, cwd, *, permit=None, watch=None):
        self.watch, self.refused, self.text = watch, 0, ["OUTCOME: done"]

    async def start(self):
        pass

    async def ask(self, text, root, meta=None):
        for n in range(self.calls):
            self.watch({"sessionUpdate": "tool_call", "title": f"edit {n}", "kind": "edit", "rawInput": {"n": n}})
        return {"stopReason": "end_turn"}

    async def stop(self):
        pass


@pytest.mark.parametrize(("calls", "max_steps", "steps", "stopped"), [(3, 50, 3, None), (12, 8, 8, "steps")])
async def test_tool_calls_queued_behind_the_answer_are_counted_and_checked(
    tmp_path, monkeypatch, calls, max_steps, steps, stopped,
):
    """The answer arriving with tool calls still queued behind it: each is still counted and checked. (A fresh
    `updates.get()` runs before `asyncio.wait` collects what is done, so the loop reads the queue dry first.)"""
    monkeypatch.setattr(acp, "_Process", AnswersAtOnce)
    monkeypatch.setattr(AnswersAtOnce, "calls", calls)
    seen = []

    async def step(n):
        seen.append(n)

    settings = SubscriptionBuildsConfig()
    result = await subscription.drive(settings, ["agent"], "build it", str(tmp_path), seconds=10, max_steps=max_steps,
                                      on_step=step)
    assert (result.steps, result.stopped, seen) == (steps, stopped, list(range(1, steps + 1)))


async def test_a_run_stops_at_its_wall_clock(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(subscription, "monotonic", lambda: clock[0])
    original = acp._Process
    ready = asyncio.Event()

    class ReadyProcess(original):
        def __init__(self, *args, watch, **kwargs):
            def observe(update):
                if update.get("sessionUpdate") == "prompt_ready":
                    ready.set()
                    clock[0] = 2.0
                watch(update)
            super().__init__(*args, watch=observe, **kwargs)

    monkeypatch.setattr(acp, "_Process", ReadyProcess)
    result, *_, agent_log = await run(tmp_path, agent_mode="hang_ready", seconds=1)
    assert ready.is_set() and lines(agent_log, "prompt")
    assert result.stopped == "time" and result.steps == 0
    assert lines(agent_log, "cancel")  # cancelled first, then the group is killed
    with pytest.raises(ProcessLookupError):
        os.killpg(lines(agent_log, "start")[0]["pid"], 0)


async def test_a_run_can_time_out_during_startup(tmp_path, monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(subscription, "monotonic", lambda: clock[0])
    original = acp._Process
    pids = []

    class SlowStart(original):
        async def start(self):
            await super().start()
            pids.append(self.proc.pid)
            clock[0] = 2.0

    monkeypatch.setattr(acp, "_Process", SlowStart)
    result, *_, agent_log = await run(tmp_path, agent_mode="hang", seconds=1)
    assert result.stopped == "time" and result.steps == 0
    assert not lines(agent_log, "cancel")
    with pytest.raises(ProcessLookupError):
        os.killpg(pids[0], 0)


async def test_a_project_past_its_size_cap_stops_the_run(tmp_path):
    async def too_big(steps):
        return "project grew past 200 MB" if steps == 3 else None

    result, *_ = await run(tmp_path, agent_mode="many", on_step=too_big)
    assert (result.stopped, result.steps, result.error) == ("size", 3, "project grew past 200 MB")


async def test_the_size_cap_is_checked_while_the_agent_is_quiet(tmp_path, monkeypatch):
    monkeypatch.setattr(subscription, "CHECK_SECONDS", 0.2)
    checked = []

    settings, _, agent_log = fake_sbx(tmp_path, "ok", "hang")

    async def check():
        checked.append(1)
        # Only once the agent has started (a loaded machine may be slow to start it), so its process can be checked.
        return "project grew past 200 MB" if len(checked) >= 2 and lines(agent_log, "start") else None
    folder = tmp_path / "proj"
    folder.mkdir()

    async def step(steps):
        return None

    result = await subscription.drive(settings, subscription.launch(settings, "dom-build-d1", folder), "go",
                                      str(folder), seconds=10, max_steps=50, on_step=step, check=check)
    assert (result.stopped, result.steps, result.error) == ("size", 0, "project grew past 200 MB")
    assert result.seconds < 5
    assert await wait_gone(lines(agent_log, "start")[0]["pid"])


async def test_an_agent_that_crashes_is_an_error_not_a_claim(tmp_path):
    result, *_ = await run(tmp_path, agent_mode="crash")
    assert result.stopped is None and result.claim is None and "exited before answering" in result.error


async def test_a_cancelled_run_leaves_no_agent_behind(tmp_path):
    settings, _, agent_log = fake_sbx(tmp_path, "ok", "many")
    folder = tmp_path / "proj"
    folder.mkdir()

    async def step(steps):
        if steps == 2:
            raise asyncio.CancelledError
        return None

    with pytest.raises(asyncio.CancelledError):
        await subscription.drive(settings, subscription.launch(settings, "dom-build-d1", folder), "go", str(folder),
                                 seconds=20, max_steps=50, on_step=step)
    assert await wait_gone(lines(agent_log, "start")[0]["pid"])


# ---- hold hardening (9 Dec, second re-check of #346) -------------------------------------------------------------------


def test_a_sweep_reports_the_sandboxes_still_listed_after_it(tmp_path):
    settings, _, _ = fake_sbx(tmp_path)
    mine, other = subscription.prefix(tmp_path / "dom"), subscription.prefix(tmp_path / "moved")
    (tmp_path / "sbx.jsonl.state").write_text(json.dumps([mine + "d9", other + "d9", "someone-else"]))
    swept = asyncio.run(subscription.sweep(settings, tmp_path / "dom"))
    assert swept.problem is None and swept.names == [other + "d9", "someone-else"]  # the removed one is gone


def test_an_unreadable_listing_is_no_listing(tmp_path):
    settings, _, _ = fake_sbx(tmp_path, "ls_fails")
    swept = asyncio.run(subscription.sweep(settings, tmp_path))
    assert swept.problem and swept.names is None


def test_a_hold_is_released_only_once_its_own_sandbox_is_gone(tmp_path):
    from dom import projects

    projects.hold(tmp_path, "default", "a reason", sandbox="dom-build-aaaa-d1")
    projects.hold(tmp_path, "work", "another", sandbox="dom-build-bbbb-d2")
    assert projects.held(tmp_path, "default") == "a reason"
    released, kept = projects.release(tmp_path, ["dom-build-bbbb-d2", "dom-build-cccc-d3"], "dom-build-")
    assert released == ["default"] and kept == [("work", "dom-build-bbbb-d2")]
    assert projects.held(tmp_path, "default") is None and projects.held(tmp_path, "work") == "another"


def test_a_hold_with_no_sandbox_name_waits_until_no_build_sandbox_is_listed(tmp_path):
    from dom import projects

    held = projects.projects_dir(tmp_path) / projects.HELD
    projects.hold(tmp_path, "default", "new style, no name")
    (held / "work").write_text("written before the name was recorded\n")  # a marker from before
    assert projects.release(tmp_path, ["dom-build-zzzz-d1", "someone-else"], "dom-build-") == (
        [], [("default", None), ("work", None)])
    assert projects.release(tmp_path, ["someone-else"], "dom-build-") == (["default", "work"], [])
    assert not list(held.iterdir())


@pytest.mark.parametrize("name", ["../x", "x/../../y", "", ".", "..", "Default", "a" * 64, "-x"])
def test_a_hold_refuses_a_container_name_the_staging_folder_would_refuse(tmp_path, name):
    from dom import projects

    with pytest.raises(projects.ProjectError):
        projects.hold(tmp_path, name, "why")
    with pytest.raises(projects.ProjectError):
        projects.held(tmp_path, name)
    assert not (tmp_path / "projects" / "x").exists() and not (tmp_path / "x").exists()


def test_a_release_never_follows_a_linked_held_folder(tmp_path):
    from dom import projects

    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "precious").write_text("keep me")
    projects.ensure_projects(tmp_path)
    os.symlink(elsewhere, projects.projects_dir(tmp_path) / projects.HELD)
    assert projects.release(tmp_path, [], "dom-build-") == ([], [])
    assert (elsewhere / "precious").read_text() == "keep me"


def test_hold_uses_dot_held_and_preserves_legacy_held_markers(tmp_path):
    from dom import projects

    canonical = projects.ensure_projects(tmp_path) / ".held"
    canonical.mkdir()
    (canonical / "work").write_text("pre-upgrade hold\nsandbox: dom-build-old-d4\n")
    assert projects.held(tmp_path, "work") == "pre-upgrade hold"

    assert projects.HELD == ".held"
    assert projects.BUILD_HELD == "held"
    assert projects.status_line({"project": "owner/app", "state": projects.BUILD_HELD}, []).startswith(
        "the app build is waiting on your ok"
    )

    # New holds go to projects/.held/<container>, not projects/held/<container>.
    assert projects.hold(tmp_path, "default", "new hold", sandbox="dom-build-aaaa-d1")
    assert (projects.projects_dir(tmp_path) / ".held" / "default").is_file()
    assert not (projects.projects_dir(tmp_path) / "held" / "default").exists()

    # Existing legacy markers written to projects/held/<container> stay protected and release cleanly.
    legacy = projects.projects_dir(tmp_path) / "held"
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / "work").write_text("legacy active\nsandbox: dom-build-keep-d2\n")
    (legacy / "other").write_text("legacy gone\nsandbox: dom-build-gone-d3\n")
    (legacy / "unnamed").write_text("legacy unnamed\n")
    assert projects.held(tmp_path, "work") == "pre-upgrade hold"
    assert projects.held(tmp_path, "other") == "legacy gone"
    assert projects.held(tmp_path, "unnamed") == "legacy unnamed"

    released, kept = projects.release(tmp_path, ["dom-build-keep-d2"], "dom-build-")
    assert released == ["default", "other"]
    assert kept == [("unnamed", None), ("work", "dom-build-keep-d2")]
    assert not (canonical / "work").exists()
    assert projects.held(tmp_path, "default") is None
    assert projects.held(tmp_path, "other") is None
    assert projects.held(tmp_path, "work") == "legacy active"
    assert projects.held(tmp_path, "unnamed") == "legacy unnamed"

    released2, kept2 = projects.release(tmp_path, [], "dom-build-")
    assert released2 == ["unnamed", "work"] and kept2 == []
    assert projects.held(tmp_path, "work") is None and projects.held(tmp_path, "unnamed") is None

    # A symlinked legacy projects/held folder is never followed.
    elsewhere = tmp_path / "legacy-elsewhere"
    elsewhere.mkdir()
    (elsewhere / "precious").write_text("keep me")
    legacy.rmdir()
    os.symlink(elsewhere, legacy)
    assert projects.held(tmp_path, "precious") == "it was marked held"
    assert projects.release(tmp_path, [], "dom-build-") == ([], [])
    assert (elsewhere / "precious").read_text() == "keep me"
