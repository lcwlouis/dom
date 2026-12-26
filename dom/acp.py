"""Subscription agents over the Agent Client Protocol (ACP v1): a pilot (v0.8.6 W7, owner decisions E114 and D20).

Codex (`codex-acp`), Claude (`claude-agent-acp`) and Antigravity (`agy acp`) are coding agents the owner may already
pay for. Here each is used as a plain text model for the two roles that suit it (escalation and drafting), in the
owner's DM only, behind its own switch (`[acp.<name>] enabled`). The client is hand-written JSON-RPC over the agent's
stdin and stdout, in the research note's shape (docs/superpowers/notes/v0.8.3-acp-agents.md, section 6):

- One process per call: start it, `initialize`, `session/new`, `session/prompt` (streaming `session/update` text),
  then stop it. Nothing stays running between calls, so a hang, a crash or a settings change leaves nothing behind.
- An agent starts only when Dom has switched its own tools off (`ACP_NO_TOOLS_OFF` names those that cannot be), and
  every `session/request_permission` is refused as well.
- A hard timeout cancels the prompt (`session/cancel`) and kills the whole process group, as does cancelling the task.
- Dom keeps its own tool loop: the tools go in the prompt as text, and the agent answers with either its reply or a
  `{"tool_calls": [...]}` object, which becomes an ordinary OpenAI-style `tool_calls` message.
- Only the owner's DM turn reaches an agent: the chat id and the kind of the request in progress are both checked.
- Images go only to an agent that says it takes them (`agentCapabilities.promptCapabilities.image` in `initialize`),
  as ACP image blocks, at most four of the newest, each a small jpeg, png, gif or webp. Any other attachment, and any
  image over those limits, is described in the prompt text as before, and so is every image if the agent refuses the
  prompt that carried them (one more try, on a fresh process).
- Calls are billed to the subscription: usage rows of kind `subscription` carry cost 0, so spend caps are not fooled.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import re
import shlex
import signal
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from uuid import uuid4

from dom import modalities, tuning, turn_log
from dom.modalities import Attachment
from dom.adapters import WithheldTools
from dom.config import ACP_COMMANDS, ACP_LABELS, ACP_NO_TOOLS_OFF, AcpAgent, AcpName, Config, ProviderEndpoint
from dom.usage import UsageRecorder, check_model_allowed, request_chat_id, request_kind, request_unprompted

log = logging.getLogger("dom.acp")

PROTOCOL_VERSION = 1
CANCEL_GRACE = 1.0  # seconds a cancelled prompt gets to answer before the process is killed
STOP_GRACE = 1.0  # seconds the adapter gets after SIGTERM before SIGKILL
STREAM_LIMIT = 16 * 1024 * 1024  # one JSON-RPC line, a long streamed reply included
MAX_REPLY_CHARS = 200_000
AUTH_REQUIRED = -32000  # the ACP error code for "sign in first"
# The only variables the agent's process inherits: the search path, the home it finds its login in, and the locale.
# Dom's own secrets (model keys, the bot token) and the owner's ssh agent never reach it.
ENV_PASSTHROUGH = ("PATH", "HOME", "LANG", "LANGUAGE", "LC_ALL", "LC_CTYPE")
# The requests an agent serves, by the kind it counts as: its own role's, plus the DM turn's escalation for drafting
# (an escalated turn may draft a skill). Background work under the owner's chat id, a desktop task's skill drafting
# included, carries other kinds and never reaches an agent.
# What of a photo goes to an agent that takes images. Dom's own media limits already cap what is attached; these cap
# what one prompt carries. The size is the raw bytes, which stay under the 5 MB (as base64) the vendors accept.
MAX_IMAGES = 4
MAX_IMAGE_BYTES = 3_500_000
IMAGE_MIMES = frozenset({"image/jpeg", "image/png", "image/gif", "image/webp"})
VISION_KEY = "acp:vision:"  # kv: what each agent last said about images, and the version that said it
SERVED_KINDS = {"escalation": ("escalation",), "chat": ("chat", "escalation")}

# Each agent's own switches for its tools, which ACP leaves to the agent (v0.8.3 research, section 2). The agent runs
# under the owner's HOME, so it would also load the owner's own MCP servers, plugins and claude.ai connectors: those
# are switched off too. Checked live on 2026-11-27 (v0.8.6 W9): with `tools: []` alone Claude still offered the owner's
# MCP tools; with all of the below it made no tool call at all. Codex is not enabled yet (`ACP_NO_TOOLS_OFF`): under its
# dedicated `CODEX_HOME` it no longer loads the owner's MCP servers, but it still needs a sign-in and the live check.
CODEX_CONFIG = {"features": {"shell_tool": False}, "web_search": "disabled"}
TOOLS_OFF_ENV: dict[str, dict[str, str]] = {
    "codex": {"INITIAL_AGENT_MODE": "read-only", "CODEX_CONFIG": json.dumps(CODEX_CONFIG)},
    "claude": {"ENABLE_CLAUDEAI_MCP_SERVERS": "false"},  # no claude.ai connectors (Claude Docs and the like)
}
TOOLS_OFF_META: dict[str, dict] = {  # sent as `_meta` on session/new; an adapter that does not know it ignores it
    # no built-in tools, only the MCP servers given here (none), and none of the owner's settings files
    "claude": {"claudeCode": {"options": {"tools": [], "strictMcpConfig": True, "mcpServers": {}, "settingSources": []}}},
}



REMOTE_CODEX_HOME = ".dom-acp/codex-home"  # under the remote user's HOME, with an empty config.toml


def codex_home(config: Config) -> Path:
    """Codex's own `CODEX_HOME`, dedicated to Dom: the owner signs in to it once (`CODEX_HOME=<this> codex login
    --device-auth`) and it holds nothing else of theirs. Codex reads its MCP servers, plugins and instructions from
    `CODEX_HOME`, so under the owner's `~/.codex` it started all of them and never opened a session (v0.8.6 W9); under
    this one it has none. A live check on 2026-11-29 (codex-acp 2.12.1): `session/new` answered in 2.4 s."""
    return config.home / "acp" / "codex-home"


def prepare_codex_home(config: Config) -> Path:
    """The dedicated home, private to Dom's user and with an empty `config.toml` (rewritten every call, so nothing can
    add a server to it). Written to a temp file and moved into place."""
    home = codex_home(config)
    home.mkdir(parents=True, mode=0o700, exist_ok=True)
    home.chmod(0o700)
    scratch = home / f".config.toml.{os.getpid()}"
    scratch.write_text("")
    os.replace(scratch, home / "config.toml")
    return home


PLAIN_TEXT_NOTICE = (
    "You are the language model of another program and answer in plain text only. Do not use any tool of your own: "
    "no shell commands, no reading or editing files, no web search. Everything you need is below. Write the "
    "assistant's next message and nothing else."
)
TOOLS_NOTICE = (
    "You may call the tools listed below. To call one or more, reply with only a JSON object "
    '{"tool_calls": [{"name": "<tool>", "arguments": {...}}]} and nothing else; the results come back as '
    "tool_result messages. When no tool is needed, reply as the instructions above say.\nTools: "
)
_FENCE = re.compile(r"^```(?:json)?\s*(.*?)\s*```$", re.DOTALL | re.I)


class AcpError(RuntimeError):
    """The agent could not answer: not installed, signed out, crashed, refused, timed out or not allowed here."""

    def __init__(self, message: str, code: int | None = None):
        super().__init__(message)
        self.code = code


class AcpImageRefused(AcpError):
    """The agent answered a prompt that carried images with an error or no reply: worth one more try without them."""


# An error from the agent that may be about the picture sent (not a limit, a sign-in or a crash): worth one more try
# described. Invalid params is the standard answer to content the agent can't take; others must say so.
IMAGE_ERROR_WORDS = ("image", "picture", "photo", "media", "mime", "content block", "too large", "payload", "base64")
NOT_IMAGE_WORDS = ("limit", "quota", "rate", "usage", "credit", "auth", "sign in", "sign-in", "log in", "login", "token", "overload")


def image_related(exc: AcpError) -> bool:
    if exc.code is None:  # a crash or a closed pipe, not the agent's own error
        return False
    text = str(exc).lower()
    if any(word in text for word in NOT_IMAGE_WORDS):
        return False
    return exc.code == -32602 or any(word in text for word in IMAGE_ERROR_WORDS)


class AcpNotAllowed(AcpError):
    """A call outside the owner's DM, which subscription agents never serve."""


def launch(config: Config, name: AcpName) -> tuple[list[str], dict[str, str], str]:
    """The command line, environment and session working directory for one agent. A remote host runs the same
    command over ssh (key login, no prompts) in a fresh empty directory, which is removed when it ends; the tool
    switches then travel as `env` arguments."""
    agent: AcpAgent = getattr(config.acp, name)
    default_command, default_args = ACP_COMMANDS[name]
    command = [agent.command or default_command, *(default_args if agent.args is None else agent.args)]
    switches = dict(TOOLS_OFF_ENV.get(name, {}))
    env = {key: os.environ[key] for key in ENV_PASSTHROUGH if key in os.environ}
    if agent.host:
        box = f"/tmp/dom-acp-{uuid4().hex[:16]}"
        words = [shlex.quote(word) for word in command]
        pairs = [shlex.quote(f"{key}={value}") for key, value in switches.items()]
        prepare = ""
        if name == "codex":  # the remote's own dedicated home, never its owner's ~/.codex
            prepare = f'h="$HOME/{REMOTE_CODEX_HOME}"; mkdir -p "$h" && chmod 700 "$h" && : > "$h/config.toml" && '
            pairs.append('CODEX_HOME="$h"')
        run = " ".join(["env", *pairs, *words])
        remote = (f"{prepare}d={box}; mkdir -m 700 \"$d\" && trap 'cd /; rm -rf \"$d\"' EXIT && cd \"$d\" && {run}")
        argv = ["ssh", "-T", "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", "--", agent.host, remote]
        return argv, env, box
    for variable in agent.auth_env:  # first, so that nothing it names can replace a switch or the dedicated home
        if value := config.secret(variable):
            env[variable] = value
    env.update(switches)
    if name == "codex":
        env["CODEX_HOME"] = str(prepare_codex_home(config))
    return command, env, ""


@dataclass(frozen=True)
class Capabilities:
    """What an agent said about itself in `initialize`."""

    image: bool = False  # `agentCapabilities.promptCapabilities.image` is exactly true
    version: str | None = None  # `agentInfo.version`, to notice an agent that was updated


def capabilities(init: dict) -> Capabilities:
    agent = init.get("agentCapabilities")
    prompt = agent.get("promptCapabilities") if isinstance(agent, dict) else None
    info = init.get("agentInfo")
    version = info.get("version") if isinstance(info, dict) else None
    return Capabilities(
        image=isinstance(prompt, dict) and prompt.get("image") is True,
        version=version if isinstance(version, str) else None,
    )


# What a prompt is: one text, or a function that builds its content blocks once the agent has said what it takes.
Prompt = str | Callable[[Capabilities], Awaitable[list[dict]]]


class _Process:
    """One agent process, spoken to in newline-delimited JSON-RPC, for one call."""

    def __init__(
        self, label: str, argv: list[str], env: dict[str, str], cwd: str, *,
        permit: Callable[[object], dict] | None = None, watch: Callable[[dict], None] | None = None,
    ):
        """`permit` answers a permission request with its outcome (default: always refused); only engine B, whose agent
        runs inside a sandbox (dom.desktop.subscription), passes one. `watch` sees every `session/update`."""
        self.label, self.argv, self.env, self.cwd = label, argv, env, cwd
        self.permit, self.watch = permit, watch
        self.proc: asyncio.subprocess.Process | None = None
        self.text: list[str] = []
        self.size = 0
        self.refused = 0  # permission requests answered with a refusal
        self.session: str | None = None
        self._ids = 0
        self._pending: dict[int, asyncio.Future] = {}
        self._tasks: list[asyncio.Task] = []
        self._stderr = b""

    async def start(self) -> None:
        try:
            self.proc = await asyncio.create_subprocess_exec(
                *self.argv, stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE, env=self.env, cwd=self.cwd, limit=STREAM_LIMIT,
                start_new_session=True,  # so the whole group, the adapter's own children included, can be stopped
            )
        except OSError as exc:
            raise AcpError(f"{self.label} could not start ({type(exc).__name__}): is it installed here?") from None
        self._tasks = [asyncio.create_task(self._read()), asyncio.create_task(self._drain_stderr())]

    async def call(self, method: str, params: dict, *, release: bool = False) -> dict:
        self._ids += 1
        future = asyncio.get_running_loop().create_future()
        self._pending[self._ids] = future
        await self._send({"jsonrpc": "2.0", "id": self._ids, "method": method, "params": params})
        if release:
            params.clear()  # sent: a prompt's pictures (megabytes) are not held while the agent thinks
        result = await future
        return result if isinstance(result, dict) else {}

    async def notify(self, method: str, params: dict) -> None:
        await self._send({"jsonrpc": "2.0", "method": method, "params": params})

    async def _send(self, message: dict) -> None:
        assert self.proc is not None and self.proc.stdin is not None
        try:
            self.proc.stdin.write(json.dumps(message).encode() + b"\n")
            await self.proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError):
            raise AcpError(f"{self.label} closed its input") from None

    async def _read(self) -> None:
        assert self.proc is not None and self.proc.stdout is not None
        try:
            while line := await self.proc.stdout.readline():
                try:
                    message = json.loads(line)
                except ValueError:
                    continue  # an adapter printing a log line on stdout
                if isinstance(message, dict):
                    await self._handle(message)
        except Exception as exc:  # an oversized line, a broken pipe
            log.warning("%s: reading the agent's output failed (%s)", self.label, type(exc).__name__)
        finally:
            for future in self._pending.values():
                if not future.done():
                    future.set_exception(AcpError(f"{self.label} exited before answering"))

    async def _drain_stderr(self) -> None:
        assert self.proc is not None and self.proc.stderr is not None
        with contextlib.suppress(Exception):
            while chunk := await self.proc.stderr.read(4096):
                self._stderr = (self._stderr + chunk)[-2000:]  # the tail only, shown at debug level

    async def _handle(self, message: dict) -> None:
        method, ident = message.get("method"), message.get("id")
        if method is None:  # a response to one of ours
            future = self._pending.pop(ident, None) if isinstance(ident, int) else None
            if future is None or future.done():
                return
            error = message.get("error")
            if isinstance(error, dict):
                code = error.get("code") if isinstance(error.get("code"), int) else None
                text = str(error.get("message") or "")[:200]
                future.set_exception(AcpError(f"{self.label} answered with an error ({code}): {text}", code))
            else:
                future.set_result(message.get("result"))
        elif ident is None:  # a notification
            if method == "session/update":
                self._update(message.get("params"))
        elif method == "session/request_permission":  # the agent wants to run a tool: no, unless a policy says yes
            outcome = self.permit(message.get("params")) if self.permit is not None else refusal(message.get("params"))
            if not allows(message.get("params"), outcome):
                self.refused += 1
            await self._send({"jsonrpc": "2.0", "id": ident, "result": {"outcome": outcome}})
        else:  # fs/* and terminal/* are not offered (no client capabilities), so anything else is unsupported
            await self._send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "Method not found"}})

    def _update(self, params: object) -> None:
        update = params.get("update") if isinstance(params, dict) else None
        if isinstance(update, dict) and self.watch is not None:
            self.watch(update)
        if not isinstance(update, dict) or update.get("sessionUpdate") != "agent_message_chunk":
            return  # thoughts, plans and tool progress are not part of the reply
        content = update.get("content")
        chunk = content.get("text") if isinstance(content, dict) and content.get("type") == "text" else None
        if isinstance(chunk, str) and self.size < MAX_REPLY_CHARS:
            self.text.append(chunk)
            self.size += len(chunk)

    async def ask(self, prompt: Prompt, cwd: str, meta: dict | None) -> str:
        init = await self.call("initialize", {
            "protocolVersion": PROTOCOL_VERSION, "clientCapabilities": {}, "clientInfo": {"name": "dom", "version": "1"},
        })
        params = {"cwd": cwd, "mcpServers": [], **({"_meta": meta} if meta else {})}
        try:
            session = await self.call("session/new", params)
        except AcpError as exc:
            methods = init.get("authMethods")
            if exc.code != AUTH_REQUIRED or not (isinstance(methods, list) and methods and isinstance(methods[0], dict)):
                raise
            await self.call("authenticate", {"methodId": methods[0].get("id")})  # a login the agent already holds
            session = await self.call("session/new", params)
        if not isinstance(session.get("sessionId"), str):
            raise AcpError(f"{self.label} started no session")
        self.session = session["sessionId"]
        blocks = [{"type": "text", "text": prompt}] if isinstance(prompt, str) else await prompt(capabilities(init))
        with_images = any(block.get("type") == "image" for block in blocks)
        request = {"sessionId": self.session, "prompt": blocks}
        del blocks  # `call(release=True)` empties the request once it is sent, so nothing here keeps the pictures
        try:
            done = await self.call("session/prompt", request, release=True)
        except AcpError as exc:
            if with_images and image_related(exc):
                raise AcpImageRefused(str(exc), exc.code) from None
            raise
        self.session = None  # answered: nothing left to cancel
        stop = done.get("stopReason")
        reply = "".join(self.text).strip()
        if stop == "refusal" or not reply:
            error = AcpImageRefused if with_images else AcpError
            raise error(f"{self.label} gave no reply (stop reason {stop or 'unknown'}, {self.refused} tool requests refused)")
        return reply

    async def stop(self) -> None:
        """Cancel an open prompt, then end the process group. Safe to call whatever state the call ended in."""
        proc = self.proc
        if proc is not None and proc.returncode is None:
            if self.session is not None:
                with contextlib.suppress(Exception):
                    await self.notify("session/cancel", {"sessionId": self.session})
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(proc.wait(), CANCEL_GRACE)  # let the agent act on it
            self._signal(signal.SIGTERM)
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), STOP_GRACE)
        if proc is not None:
            self._signal(signal.SIGKILL)  # children can outlive the leader, so the group is always cleared
            with contextlib.suppress(Exception):
                await asyncio.wait_for(proc.wait(), STOP_GRACE)
        for task in self._tasks:
            task.cancel()
        if self._stderr:
            log.debug("%s stderr tail: %s", self.label, self._stderr.decode(errors="replace"))

    def _signal(self, sig: signal.Signals) -> None:
        if self.proc is not None:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(self.proc.pid, sig)


def refusal(params: object) -> dict:
    """The answer to a permission request: pick the agent's own reject option, else cancel."""
    options = params.get("options") if isinstance(params, dict) else None
    for option in options if isinstance(options, list) else ():
        if isinstance(option, dict) and str(option.get("kind", "")).startswith("reject") and option.get("optionId"):
            return {"outcome": "selected", "optionId": option["optionId"]}
    return {"outcome": "cancelled"}


def allows(params: object, outcome: dict) -> bool:
    """Whether a permission answer picked one of the agent's allow options."""
    options = params.get("options") if isinstance(params, dict) else None
    chosen = outcome.get("optionId") if outcome.get("outcome") == "selected" else None
    if chosen is None or not isinstance(options, list):
        return False
    return any(isinstance(option, dict) and option.get("optionId") == chosen
               and str(option.get("kind", "")).startswith("allow") for option in options)


async def ask(label: str, argv: list[str], env: dict[str, str], prompt: Prompt, *, timeout: float,
              session_cwd: str = "", meta: dict | None = None) -> str:
    """Run one prompt on a fresh agent process and return its streamed text. Raises AcpError on any failure; the
    process is gone however this ends, including when the calling task is cancelled."""
    with tempfile.TemporaryDirectory(prefix="dom-acp-") as empty:
        process = _Process(label, argv, env, empty)
        try:
            async with asyncio.timeout(timeout):
                await process.start()
                return await process.ask(prompt, session_cwd or empty, meta)
        except TimeoutError:
            raise AcpError(f"{label} did not answer within {timeout:g} s") from None
        finally:
            await process.stop()


OWNER_ONLY_TOOLS = frozenset({"carried_history"})
WITHHELD_RESULT = "[owner-only result withheld]"


def withhold_owner_only(tools: list[dict], messages: list[dict]) -> tuple[list[dict], list[dict]]:
    """Drop owner-only tools from what an agent is offered, and replace their earlier results with a placeholder."""
    def name(tool: dict) -> str | None:
        return tool.get("function", tool).get("name") if isinstance(tool, dict) else None

    kept = [tool for tool in tools if name(tool) not in OWNER_ONLY_TOOLS]
    if isinstance(tools, WithheldTools):
        kept = WithheldTools(kept)
    withheld_ids = {
        call.get("id") for message in messages if message.get("role") == "assistant"
        for call in message.get("tool_calls") or [] if isinstance(call, dict)
        and isinstance(call.get("function"), dict) and call["function"].get("name") in OWNER_ONLY_TOOLS
    }
    out = []
    for message in messages:
        if message.get("role") == "tool" and (
            message.get("tool_call_id") in withheld_ids or message.get("name") in OWNER_ONLY_TOOLS
        ):
            message = {**message, "content": WITHHELD_RESULT}
        out.append(message)
    return kept, out


def _segments(messages: list[dict], tools: list[dict], images: bool = False) -> list[str | dict]:
    """The conversation as text pieces. With `images`, an image content part is kept in place as its own piece; without
    it, every non-text part is left out."""
    parts: list[str | dict] = [PLAIN_TEXT_NOTICE, "\n\n"]
    if tools and not isinstance(tools, WithheldTools):
        parts += [TOOLS_NOTICE + json.dumps([tool.get("function", tool) for tool in tools], ensure_ascii=False), "\n\n"]
    for message in messages:
        role, content = message.get("role"), message.get("content")
        pieces: list[str | dict] = []
        if isinstance(content, list):
            for item in content:
                if images and (block := image_block(item)) is not None:
                    pieces.append(block)
                elif isinstance(item, dict):
                    text = item.get("text", "")
                    if pieces and isinstance(pieces[-1], str):
                        pieces[-1] += "\n" + text
                    else:
                        pieces.append(text)
        elif isinstance(content, str):
            pieces.append(content)
        if role == "assistant" and message.get("tool_calls"):
            calls = [{"name": call["function"]["name"], "arguments": _arguments(call["function"].get("arguments"))}
                     for call in message["tool_calls"] if isinstance(call.get("function"), dict)]
            said = "".join(piece for piece in pieces if isinstance(piece, str))
            pieces = [(said + "\n" if said else "") + json.dumps({"tool_calls": calls}, ensure_ascii=False)]
        if role == "tool":
            head, tail = f'<tool_result id="{message.get("tool_call_id", "")}">\n', "\n</tool_result>"
        else:
            tag = "system" if role in ("system", "developer") else str(role)
            head, tail = f"<{tag}>\n", f"\n</{tag}>"
        parts += [head, *(pieces or [""]), tail, "\n\n"]
    if parts[-1] == "\n\n":
        parts.pop()
    return parts


def image_block(part: object) -> dict | None:
    """The ACP image block for an OpenAI-style `image_url` content part carrying a base64 data URL, else None."""
    url = part.get("image_url", {}).get("url") if isinstance(part, dict) and part.get("type") == "image_url" else None
    if not isinstance(url, str) or not url.startswith("data:") or ";base64," not in url:
        return None
    header, _, data = url.partition(";base64,")
    return {"type": "image", "mimeType": header[len("data:"):], "data": data}


def render_prompt(messages: list[dict], tools: list[dict]) -> str:
    """The conversation as one text prompt, with Dom's tools described in it when there are any. An image that is
    still in the messages is left out of it: see `prompt_blocks`."""
    return "".join(piece for piece in _segments(messages, tools) if isinstance(piece, str))


def prompt_blocks(messages: list[dict], tools: list[dict]) -> list[dict]:
    """The same conversation as ACP content blocks: text, with an image block wherever one was attached."""
    blocks: list[dict] = []
    for piece in _segments(messages, tools, images=True):
        if isinstance(piece, dict):
            blocks.append(piece)
        elif piece and blocks and blocks[-1]["type"] == "text":
            blocks[-1] = {"type": "text", "text": blocks[-1]["text"] + piece}
        elif piece:
            blocks.append({"type": "text", "text": piece})
    return blocks


def _arguments(raw: object) -> object:
    if isinstance(raw, str):
        with contextlib.suppress(ValueError):
            return json.loads(raw)
    return raw if isinstance(raw, dict) else {}


def _tool_call(call: object, names: set[str]) -> dict | None:
    """One well-formed call for a tool Dom offered, with its arguments as an object, else None."""
    if not isinstance(call, dict) or not isinstance(call.get("name"), str) or call["name"] not in names:
        return None
    arguments = call.get("arguments", {})
    if isinstance(arguments, str):
        try:
            arguments = json.loads(arguments)
        except ValueError:
            return None
    return {"name": call["name"], "arguments": arguments} if isinstance(arguments, dict) else None


def as_message(text: str, tools: list[dict]) -> dict:
    """An OpenAI-style assistant message from the agent's text: `tool_calls` when it answered with a well-formed
    tool call object for tools Dom offered, else the text itself (the actions JSON, or whatever it wrote). A tool
    call object that is not well-formed is logged and passed on as text, as any other output of the agent is."""
    names = {name for tool in tools if isinstance(name := tool.get("function", {}).get("name"), str)}
    if names:
        fenced = _FENCE.match(text.strip())
        try:
            data = json.loads(fenced.group(1) if fenced else text)
        except ValueError:
            data = None
        if isinstance(data, dict) and "tool_calls" in data:
            raw = data["tool_calls"]
            calls = [_tool_call(call, names) for call in raw] if isinstance(raw, list) and raw else []
            if calls and all(calls):
                batch = uuid4().hex[:8]
                return {"role": "assistant", "content": None, "tool_calls": [
                    {"id": f"acp_{batch}_{index}", "type": "function",
                     "function": {"name": call["name"], "arguments": json.dumps(call["arguments"])}}
                    for index, call in enumerate(calls)
                ]}
            log.info("a tool call from the agent was malformed or named a tool Dom did not offer; kept as text")
    return {"role": "assistant", "content": text}


@dataclass
class AcpClient:
    """A subscription agent with the same surface as ChatClient, so a role's chain can hold it. It answers only in the
    owner's DM turns, and only with its tools switched off: the checks are in `complete`, in code, where the call
    is made."""

    config: Config
    name: AcpName
    kind: str  # the request kind it counts as in traces: "escalation" or "chat" (drafting)
    usage: UsageRecorder | None = None
    inputs: frozenset[str] = field(default_factory=frozenset, init=False)  # unused: images are decided per call, see complete()

    @property
    def available(self) -> bool:
        """Whether a chain may count on it: switched on, and an agent Dom can start with its tools off."""
        return self.name not in ACP_NO_TOOLS_OFF and getattr(self.config.acp, self.name).enabled

    def __post_init__(self) -> None:
        self.endpoint = ProviderEndpoint(base_url=f"acp://{self.name}", model=f"{ACP_LABELS[self.name]} subscription")
        self.address = self.host = f"acp:{self.name}"
        self.http = None

    async def complete(
        self, messages: list[dict], tools: list[dict], *, fallback: bool = False, once: bool = False,
        max_tokens: int | None = None, timeout: float = 0,
    ) -> dict:
        """The agent's reply as an assistant message. The caller's HTTP-sized `timeout` is ignored: the agent's own
        `timeout_seconds` is the hard limit."""
        await check_model_allowed()
        chat_id = request_chat_id()
        owner = self.usage.store.owner_id if self.usage is not None else None
        if owner is None or chat_id != owner:
            raise AcpNotAllowed(f"{ACP_LABELS[self.name]} serves the owner's DM only")
        if request_kind(self.kind) not in SERVED_KINDS[self.kind] or request_unprompted():
            # background work under the owner's chat id, or a turn Dom started himself (an opener, a noticing)
            raise AcpNotAllowed(f"{ACP_LABELS[self.name]} serves the owner's DM turns only")
        if reason := ACP_NO_TOOLS_OFF.get(self.name):
            log.warning("%s agent not started: %s", self.name, reason)
            raise AcpError(f"{ACP_LABELS[self.name]} is not started: {reason}")
        agent: AcpAgent = getattr(self.config.acp, self.name)
        argv, env, session_cwd = launch(self.config, self.name)
        # The Carried history is the owner's alone (PAC I11): no agent is offered its tool, a call naming it stays
        # text, and an earlier result in the conversation is withheld before the prompt is rendered.
        tools, messages = withhold_owner_only(tools, messages)
        # Pictures reach the agent only as the attachments chosen below, never as image parts already in a message.
        messages = tuning.unmarked(without_image_parts(messages))  # no reply hints here, and no mark in its hashes
        media = modalities.has_attachments(messages)
        note = await self._vision_note()
        # Unless the agent is already known to take images, the photos are described now, before it starts, as they
        # always were. An agent that turns out to take them is sent the photos instead (see `build`).
        plain = None
        if media and not (note.get("image") is True and not note.get("refused")):
            plain, _ = await modalities.prepare(messages, frozenset())
        fits = _image_limits(messages) if media else None
        images_allowed = True
        refused = False
        seen: list[Capabilities] = []

        async def build(caps: Capabilities) -> list[dict]:
            seen.append(caps)
            # an agent version that already refused a prompt with images is not asked again until it is updated
            declined = bool(note.get("refused")) and note.get("version") == caps.version
            if media and caps.image and images_allowed and not declined:
                wired, native = await modalities.prepare(messages, frozenset({"image"}), fits)
                turn_log.step("images sent to the agent" if native else "images described for the agent")
            elif media:
                wired = plain if plain is not None else (await modalities.prepare(messages, frozenset()))[0]
            else:
                wired = messages
            return prompt_blocks(wired, tools)

        async def run_once() -> str:
            try:
                return await ask(
                    ACP_LABELS[self.name], argv, env, build, timeout=agent.timeout_seconds, session_cwd=session_cwd,
                    meta=TOOLS_OFF_META.get(self.name),
                )
            finally:  # a call that failed or was cancelled still used some of the plan's allowance
                if self.usage is not None:
                    await self.usage.record(
                        "subscription", self.endpoint.model, self.address, None, chat_id=chat_id, fallback=fallback)
                if seen:
                    await self._remember_image(seen[-1], note, refused)

        started = monotonic()
        try:
            with turn_log.model_call(
                self.endpoint.model, request_kind(self.kind), messages, tools, fallback=fallback, host=self.address,
                body={"agent": self.name, "billing": "subscription", "host": agent.host or "local"},
                url=f"acp://{self.name}",
            ) as call:
                turn_log.step("subscription agent")
                try:
                    text = await run_once()
                except AcpImageRefused as exc:
                    log.warning("%s agent refused a prompt with images (%s); describing them instead", self.name, exc)
                    turn_log.step("media refused")
                    images_allowed, refused = False, True
                    text = await run_once()
                if call is not None:
                    call.status = "ok"
        except AcpError as exc:
            log.warning("%s agent failed after %.1f s: %s", self.name, monotonic() - started, exc)
            raise
        else:
            log.info("%s agent answered in %.1f s", self.name, monotonic() - started)
            return as_message(text, tools)

    async def _vision_note(self) -> dict:
        """What the agent last said about images: {"image": bool, "version": str | None, "refused": bool}, or {}."""
        if self.usage is None:
            return {}
        with contextlib.suppress(Exception):
            raw = await self.usage.store.kv_get(VISION_KEY + self.name)
            found = json.loads(raw) if raw else None
            if isinstance(found, dict) and isinstance(found.get("image"), bool):
                return found
        return {}

    async def _remember_image(self, caps: Capabilities, before: dict, refused: bool) -> None:
        """Keep what the agent said in `initialize`, with its version, and whether this version has refused a prompt
        with images. Every call reads the flag afresh from the agent, so an updated agent is noticed at once (and
        forgiven); this only tells the next call whether to describe photos before it starts."""
        if self.usage is None:
            return
        with contextlib.suppress(Exception):
            declined = refused or (bool(before.get("refused")) and before.get("version") == caps.version)
            note = {"image": caps.image, "version": caps.version, **({"refused": True} if declined else {})}
            payload = json.dumps(note)
            if await self.usage.store.kv_get(VISION_KEY + self.name) != payload:
                await self.usage.store.kv_set(VISION_KEY + self.name, payload)


def without_image_parts(messages: list[dict]) -> list[dict]:
    """The messages with every image content part removed from their list contents (attachments are untouched)."""
    out = []
    for message in messages:
        content = message.get("content")
        if isinstance(content, list) and any(isinstance(item, dict) and item.get("type") == "image_url" for item in content):
            message = {**message, "content": [
                item for item in content if not (isinstance(item, dict) and item.get("type") == "image_url")]}
        out.append(message)
    return out


def _image_limits(messages: list[dict]) -> Callable[[Attachment], bool]:
    """Which attachments may go to an agent as real images: a type the agents take, a size they take, and only the
    newest few (the oldest are described, as they already are for a model that takes none)."""
    images = [
        item for message in messages for item in message.get("attachments") or ()
        if item["modality"] == "image" and item["mime"] in IMAGE_MIMES and len(item.data) <= MAX_IMAGE_BYTES
    ]
    keep = {id(item) for item in images[-MAX_IMAGES:]}
    return lambda item: id(item) in keep


def acp_clients(config: Config, role: str, usage: UsageRecorder | None) -> list[AcpClient]:
    """The switched-on agents for a role, for the front of its chain."""
    kind = "escalation" if role == "escalation" else "chat"
    return [AcpClient(config, name, kind, usage) for name, _ in config.acp.agents(role)]
