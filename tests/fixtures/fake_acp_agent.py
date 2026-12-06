"""A fake ACP agent for tests: JSON-RPC over stdio, in the mode named by argv[1], logging what it saw to the JSON
lines file named by argv[2]. Modes: ok, noise, permission, hang (ignores a cancel), cancellable (exits on a cancel),
crash, auth, empty, tools.
Image modes: vision (advertises promptCapabilities.image and answers); vision_refuses, vision_limit and vision_auth
(advertise it, but answer a prompt with an image block with an invalid-params error, a usage-limit error and a sign-in
error); vision_empty (no reply to such a prompt); vision_hang and vision_crash (hang or exit on one); vision_permission
(asks for a permission); no_vision (the flag is false); bad_flag (the flag is the string "true"). Every prompt logs
its content blocks."""

import json
import os
import sys

mode = sys.argv[1] if len(sys.argv) > 1 else "ok"
log_path = sys.argv[2] if len(sys.argv) > 2 else None


def log(**event):
    if log_path:
        with open(log_path, "a") as handle:
            handle.write(json.dumps(event) + "\n")


def send(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def update(session, kind, text=None, **extra):
    content = {"type": "text", "text": text} if text is not None else None
    send({"jsonrpc": "2.0", "method": "session/update", "params": {
        "sessionId": session, "update": {"sessionUpdate": kind, **({"content": content} if content else {}), **extra},
    }})


log(event="start", pid=os.getpid(), cwd=os.getcwd(), initial_agent_mode=os.environ.get("INITIAL_AGENT_MODE"),
    codex_config=os.environ.get("CODEX_CONFIG"), claudeai_mcp=os.environ.get("ENABLE_CLAUDEAI_MCP_SERVERS"), has_secret=bool(os.environ.get("DOM_TEST_SECRET")),
    has_api_key=bool(os.environ.get("FAKE_API_KEY")), env_keys=sorted(os.environ))
if mode == "noise":
    sys.stdout.write("agent starting up...\n")
    sys.stdout.flush()
signed_in = mode not in ("auth", "signed_out")  # "signed_out" offers no way to sign in
waiting_prompt = None  # the prompt request waiting for the permission answer

for line in sys.stdin:
    message = json.loads(line)
    method, ident = message.get("method"), message.get("id")
    params = message.get("params") or {}
    if method is None:  # a response to a request of ours
        if ident == "perm-1":
            log(event="permission_answer", result=message.get("result"))
            update("s1", "agent_message_chunk", "done after refusal")
            send({"jsonrpc": "2.0", "id": waiting_prompt, "result": {"stopReason": "end_turn"}})
        continue
    if method == "initialize":
        log(event="initialize", params=params)
        result = {"protocolVersion": 1, "agentCapabilities": {}}
        if mode.startswith("vision"):
            result["agentCapabilities"] = {"promptCapabilities": {"image": True}}
            result["agentInfo"] = {"name": "fake", "version": "2.0"}
        elif mode == "bad_flag":
            result["agentCapabilities"] = {"promptCapabilities": {"image": "true"}}
        elif mode == "no_vision":
            result["agentCapabilities"] = {"promptCapabilities": {"image": False}}
        if mode == "auth":
            result["authMethods"] = [{"id": "login", "name": "Login"}]
        send({"jsonrpc": "2.0", "id": ident, "result": result})
    elif method == "authenticate":
        log(event="authenticate", params=params)
        signed_in = True
        send({"jsonrpc": "2.0", "id": ident, "result": {}})
    elif method == "session/new":
        log(event="session_new", params=params)
        if not signed_in:
            send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32000, "message": "Authentication required"}})
        else:
            send({"jsonrpc": "2.0", "id": ident, "result": {"sessionId": "s1"}})
    elif method == "session/cancel":
        log(event="cancel", params=params)
        if mode == "cancellable":
            sys.exit(0)
    elif method == "session/prompt":
        blocks = params["prompt"]
        text = "".join(block["text"] for block in blocks if block.get("type") == "text")
        has_image = any(block.get("type") == "image" for block in blocks)
        log(event="prompt", text=text, blocks=blocks)
        if mode == "vision_refuses" and has_image:
            send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32602, "message": "Invalid params: image"}})
            continue
        if mode == "vision_limit" and has_image:
            send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32603, "message": "Usage limit reached for this plan"}})
            continue
        if mode == "vision_auth" and has_image:
            send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32000, "message": "Authentication required"}})
            continue
        if mode == "vision_hang" and has_image:
            continue
        if mode == "vision_crash" and has_image:
            sys.exit(3)
        if mode == "vision_empty" and has_image:
            send({"jsonrpc": "2.0", "id": ident, "result": {"stopReason": "refusal"}})
            continue
        if mode in ("hang", "cancellable"):
            continue  # never answers
        if mode == "crash":
            sys.exit(3)
        if mode in ("permission", "vision_permission"):
            waiting_prompt = ident
            send({"jsonrpc": "2.0", "id": "perm-1", "method": "session/request_permission", "params": {
                "sessionId": "s1", "toolCall": {"toolCallId": "t1", "title": "Run ls"},
                "options": [{"optionId": "yes", "name": "Allow", "kind": "allow_once"},
                            {"optionId": "no", "name": "Reject", "kind": "reject_once"}],
            }})
            continue
        if mode == "empty":
            send({"jsonrpc": "2.0", "id": ident, "result": {"stopReason": "refusal"}})
            continue
        update("s1", "agent_thought_chunk", "thinking about it")
        update("s1", "tool_call", toolCallId="t0", title="ignored")
        if mode == "tools":
            reply = ['{"tool_calls": [{"name": "remind", ', '"arguments": {"text": "tea"}}]}']
        else:
            reply = ["Hello, ", "owner."]
        for chunk in reply:
            update("s1", "agent_message_chunk", chunk)
        send({"jsonrpc": "2.0", "id": ident, "result": {"stopReason": "end_turn"}})
    else:
        send({"jsonrpc": "2.0", "id": ident, "error": {"code": -32601, "message": "Method not found"}})
