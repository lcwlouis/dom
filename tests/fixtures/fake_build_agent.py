"""A fake ACP coding agent with its tools on, for engine B tests: `fake_build_agent.py <mode> <log>`. Modes: build
(two tool calls, asks to edit a file in the project and to fetch a web page, writes the file, claims done), loop (the
same tool call over and over, then waits), many (a new tool call every time, then waits), hang (nothing), crash."""

import json
import os
import sys
import time

mode, log_path = sys.argv[1], sys.argv[2]


def log(**event):
    with open(log_path, "a") as handle:
        handle.write(json.dumps(event) + "\n")


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def update(session_update, **extra):
    send({"jsonrpc": "2.0", "method": "session/update", "params": {"sessionId": "s1", "update": {"sessionUpdate": session_update, **extra}}})


def text(chunk):
    update("agent_message_chunk", content={"type": "text", "text": chunk})


def ask(ident, kind, path):
    send({"jsonrpc": "2.0", "id": ident, "method": "session/request_permission", "params": {
        "sessionId": "s1", "toolCall": {"toolCallId": ident, "title": f"{kind} {path}", "kind": kind,
                                         "locations": [{"path": path}]},
        "options": [{"optionId": "yes", "name": "Allow", "kind": "allow_once"},
                    {"optionId": "always", "name": "Always", "kind": "allow_always"},
                    {"optionId": "no", "name": "Reject", "kind": "reject_once"}],
    }})


def answer():
    message = json.loads(sys.stdin.readline())
    log(event="permission_answer", id=message.get("id"), result=message.get("result"))
    return message.get("result", {}).get("outcome", {})


log(event="start", pid=os.getpid(), cwd=os.getcwd(), env=dict(os.environ))
for line in sys.stdin:
    message = json.loads(line)
    method, ident, params = message.get("method"), message.get("id"), message.get("params") or {}
    if method == "initialize":
        send({"jsonrpc": "2.0", "id": ident, "result": {"protocolVersion": 1, "agentCapabilities": {}}})
    elif method == "session/new":
        log(event="session_new", params=params)
        send({"jsonrpc": "2.0", "id": ident, "result": {"sessionId": "s1"}})
    elif method == "session/cancel":
        log(event="cancel")
    elif method == "session/prompt":
        log(event="prompt", text="".join(block.get("text", "") for block in params["prompt"]))
        if mode == "hang_ready":
            update("prompt_ready")
        if mode == "crash":
            sys.exit(3)
        if mode == "build":
            update("tool_call", toolCallId="t1", title="Read app.py", kind="read", rawInput={"path": "app.py"})
            ask("p1", "edit", os.path.join(os.getcwd(), "app.py"))
            if answer().get("optionId") == "yes":
                with open("app.py", "w") as handle:
                    handle.write("print('hi')\n")
            update("tool_call", toolCallId="t2", title="Fetch docs", kind="fetch", rawInput={"url": "https://x"})
            ask("p2", "fetch", "https://example.com/")
            answer()
            text("Made app.py.\n")
            text("OUTCOME: done")
            send({"jsonrpc": "2.0", "id": ident, "result": {"stopReason": "end_turn"}})
        elif mode in ("loop", "many"):
            for index in range(500):
                call = 0 if mode == "loop" else index
                update("tool_call", toolCallId=f"t{index}", title=f"Run step {call}", kind="execute", rawInput={"n": call})
                time.sleep(0.01)
        # hang, loop and many never answer the prompt
