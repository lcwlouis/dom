"""A fake of Docker's `sbx` CLI for engine B tests. Run as `fake_sbx.py <mode> <log> <sbx args...>`; it logs every call
(its arguments and environment keys) to the JSON lines file <log>, and for `exec` it runs the command after the
sandbox name, in the -w folder, with the -e variables, as `sbx exec -i` would inside the sandbox. Modes:
ok, ssh_on (SSH agent forwarding is on), create_fails, create_hangs, balanced (a probe host is allowed), vendor_denied (the vendor is
not allowed), check_error (policy check fails), check_text (a check answers in plain text),
check_no_decision (a check's JSON has no decision), leaky (the policy log shows a host outside the vendor), no_log (the log
cannot be read), odd_log (the log has an entry with no host), rm_fails, leftovers (a sandbox a crashed build left,
and one not Dom's), ls_fails (sbx ls and rm fail), rm_hangs. It keeps the sandboxes that exist in <log>.state."""

import json
import os
import subprocess
import sys

mode, log_path, args = sys.argv[1], sys.argv[2], sys.argv[3:]
VENDOR = {"api.anthropic.com", "api.openai.com"}


def log(**event):
    with open(log_path, "a") as handle:
        handle.write(json.dumps(event) + "\n")


def made(add=None, drop=None):
    """The sandboxes that exist, kept in <log>.state; `leftovers` mode starts with two a crashed build left."""
    path = log_path + ".state"
    names = json.load(open(path)) if os.path.exists(path) else (
        ["dom-build-d9", "someone-else"] if mode in ("leftovers", "ls_fails") else [])
    names = [name for name in names if name != drop] + ([add] if add and add not in names else [])
    with open(path, "w") as handle:
        json.dump(names, handle)
    return names


log(event="call", args=args, env_keys=sorted(os.environ))
assert args and args[0] == "--no-input", "every call runs without prompts"
args = args[1:]
if args[:2] == ["settings", "get"]:
    print("true" if mode == "ssh_on" else "false")
elif args[0] == "create":
    if mode == "create_hangs":
        import time
        time.sleep(30)
    if mode == "create_fails":
        sys.exit(1)
    made(add=args[args.index("--name") + 1])
elif args[0] == "ls":
    if mode == "ls_fails":
        sys.exit(1)
    print(json.dumps([{"name": name, "created_at": "x"} for name in made()]))
elif args[:3] == ["policy", "allow", "network"]:
    pass
elif args[:3] == ["policy", "check", "network"]:
    if mode == "check_error":
        sys.exit(125)
    assert "--json" in args, "a policy check is read as JSON"
    host = args[-1]
    allowed = (host in VENDOR and mode != "vendor_denied") or (mode == "balanced" and host == "pypi.org")
    if mode == "check_text":  # an answer with no JSON: exit 1 alone is not a denial
        print("Denied")
        sys.exit(1)
    if mode == "check_no_decision":
        print(json.dumps({"target": host, "governance": "local"}))
        sys.exit(0 if allowed else 1)
    print(json.dumps({"target": host, "decision": "Allowed" if allowed else "Denied"}))
    sys.exit(0 if allowed else 1)
elif args[:2] == ["policy", "log"]:
    assert args[3:] == ["--json", "--type", "network", "--limit", "0"], "the whole network log, as JSON"
    if mode == "no_log":
        print("not json")
    else:
        allowed = [{"sandbox_id": args[2], "host": "api.anthropic.com:443", "count": 7, "rule": "r1"}]
        if mode == "leaky":
            allowed.append({"sandbox_id": args[2], "host": "evil.example:443", "count": 1})
        if mode == "odd_log":  # an entry with no host: the log is not read as clean
            allowed.append({"sandbox_id": args[2], "domain": "evil.example", "count": 1})
        print(json.dumps({"updated_at": "x", "allowed": allowed, "blocked": [{"host": "github.com", "count": 2}]}))
elif args[0] == "rm":
    if mode == "rm_hangs":
        import time
        time.sleep(30)
    if mode in ("rm_fails", "ls_fails"):
        sys.exit(1)
    for name in args[2:]:
        made(drop=name)
elif args[0] == "exec":
    rest, env, folder = args[1:], {"PATH": os.environ.get("PATH", "")}, None
    while rest and rest[0].startswith("-"):
        flag = rest.pop(0)
        if flag == "-w":
            folder = rest.pop(0)
        elif flag == "-e":
            key, _, value = rest.pop(0).partition("=")
            env[key] = value
    name, command = rest[0], rest[1:]
    assert command[:1] == ["--"], "the agent's command comes after --"
    command = command[1:]
    log(event="exec", name=name, folder=folder, env=env, command=command)
    sys.exit(subprocess.call(command, cwd=folder, env=env))
else:
    sys.exit(2)
