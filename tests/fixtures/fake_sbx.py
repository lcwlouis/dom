"""A fake of Docker's `sbx` CLI for engine B tests. Run as `fake_sbx.py <mode> <log> <sbx args...>`; it logs every call
(its arguments and environment keys) to the JSON lines file <log>, and for `exec` it runs the command after the
sandbox name, in the -w folder, with the -e variables, as `sbx exec -i` would inside the sandbox. Modes:
ok, ssh_on (SSH agent forwarding is on), create_fails, balanced (a probe host is allowed), vendor_denied (the vendor is
not allowed), check_error (policy check fails), leaky (the policy log shows a host outside the vendor), no_log (the log
cannot be read), rm_fails."""

import json
import os
import subprocess
import sys

mode, log_path, args = sys.argv[1], sys.argv[2], sys.argv[3:]
VENDOR = {"api.anthropic.com", "api.openai.com"}


def log(**event):
    with open(log_path, "a") as handle:
        handle.write(json.dumps(event) + "\n")


log(event="call", args=args, env_keys=sorted(os.environ))
assert args and args[0] == "--no-input", "every call runs without prompts"
args = args[1:]
if args[:2] == ["settings", "get"]:
    print("true" if mode == "ssh_on" else "false")
elif args[0] == "create":
    sys.exit(1 if mode == "create_fails" else 0)
elif args[:3] == ["policy", "allow", "network"]:
    pass
elif args[:3] == ["policy", "check", "network"]:
    if mode == "check_error":
        sys.exit(125)
    host = args[-1]
    allowed = (host in VENDOR and mode != "vendor_denied") or (mode == "balanced" and host == "pypi.org")
    print("Allowed" if allowed else "Denied")
    sys.exit(0 if allowed else 1)
elif args[:2] == ["policy", "log"]:
    if mode == "no_log":
        print("not json")
    else:
        allowed = [{"sandbox_id": args[2], "host": "api.anthropic.com:443", "count": 7, "rule": "r1"}]
        if mode == "leaky":
            allowed.append({"sandbox_id": args[2], "host": "evil.example:443", "count": 1})
        print(json.dumps({"updated_at": "x", "allowed": allowed, "blocked": [{"host": "github.com", "count": 2}]}))
elif args[0] == "rm":
    sys.exit(1 if mode == "rm_fails" else 0)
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
    log(event="exec", name=name, folder=folder, env=env, command=command)
    sys.exit(subprocess.call(command, cwd=folder, env=env))
else:
    sys.exit(2)
