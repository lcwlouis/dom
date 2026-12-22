"""Measure fresh containers locally with no network, port publishing, user data or image pulls.

Run with python -m scripts.desktop_startup_eval. The browser-only arm uses the very same
Chromium binary. It measures a lower bound, with no viewer, sandbox server or task support.
This times container services only. Dom must still check its network, mounts, gateway and
browser isolation before any desktop can be used.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import subprocess
import time

from dom.desktop.sandbox import (
    BROWSER_ARGS, BROWSER_POLICY_MOUNT, CAPABILITY_ARGS, CONTAINER_MEMORY_MB, GATEWAY_MOUNTS, SECCOMP_PROFILE,
)

# Probe inside the isolated container. Read only readiness signals, no content or credentials.
PROBE = r"""
import http.client, json, sys, time
pending = {'cdp': (9222, '/json/list')}
if sys.argv[1] != 'browser':
    pending['api'] = (8080, '/v1/ping')
times = {}
end = time.monotonic() + 120
while pending and time.monotonic() < end:
    for name, (port, path) in list(pending.items()):
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=.3)
        try:
            conn.request('GET', path)
            response = conn.getresponse()
            if response.status == 200 and (name == 'api' or any(
                page.get('type') == 'page' for page in json.load(response))):
                times[name] = time.monotonic()
                del pending[name]
        except (OSError, http.client.HTTPException):
            pass
        finally:
            conn.close()
    if pending:
        time.sleep(.05)
print(json.dumps({k: time.monotonic() - t for k, t in times.items()}))
sys.exit(bool(pending))
"""


def run(image: str, arm: str) -> dict:
    args = [
        "docker", "run", "--pull=never", "-d", "--network=none", "--shm-size=1g",
        "--memory", f"{CONTAINER_MEMORY_MB}m", "--memory-swap", f"{CONTAINER_MEMORY_MB}m",
        "--pids-limit=512", "--cpus=3", "--security-opt=no-new-privileges",
        f"--security-opt=seccomp={SECCOMP_PROFILE}", *BROWSER_POLICY_MOUNT,
    ]
    if arm == "browser":
        args.extend([
            "--cap-drop=ALL", "--cap-add=SYS_CHROOT", "--user=65534:65534", "-e", "HOME=/tmp", "--entrypoint=/opt/browser/chrome",
            image, "--user-data-dir=/tmp/synthetic", "--headless", "--disable-background-networking",
            "--no-first-run", "--remote-debugging-port=9222", *BROWSER_ARGS.split(), "about:blank",
        ])
    else:
        args.extend([
            *CAPABILITY_ARGS, *GATEWAY_MOUNTS, "-e", "SANDBOX_API_KEY", "-e", "DISABLE_CODE_SERVER=true",
            "-e", "DISABLE_NODEJS_REPL=true", "-e", "DISABLE_MCP_BROWSER=true", "-e", "DISABLE_JUPYTER=true",
            "-e", f"BROWSER_EXTRA_ARGS={BROWSER_ARGS}",
        ])
        args.append(image)

    start = time.monotonic()
    cid = subprocess.check_output(args, text=True, env={**os.environ, "SANDBOX_API_KEY": secrets.token_urlsafe(32)}).strip()
    try:
        boot = time.monotonic() - start
        probe = subprocess.run(
            ["docker", "exec", cid, "python3", "-c", PROBE, arm], capture_output=True, text=True, timeout=130,
        )
        elapsed = time.monotonic() - start
        if probe.returncode:
            raise RuntimeError(f"{arm} container exited or service unavailable at {elapsed:.2f}s")
        return {"arm": arm, "launch_s": round(boot, 3),
                **{f"{k}_s": round(elapsed - age, 3) for k, age in json.loads(probe.stdout).items()}}
    finally:
        subprocess.run(["docker", "rm", "-fv", cid], check=True, stdout=subprocess.DEVNULL)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--image", default="ghcr.io/agent-infra/sandbox:latest")
    parser.add_argument("--samples", type=int, default=3, choices=range(1, 11))
    parser.add_argument("--arms", nargs="+", choices=["desktop", "browser"],
                        default=["desktop", "browser"])
    args = parser.parse_args()
    image = subprocess.check_output(
        ["docker", "image", "inspect", "--format={{.Id}}", "--", args.image], text=True,
    ).strip()
    print(json.dumps({"image": image, "platform": os.uname().machine}), flush=True)
    for i in range(args.samples):
        for arm in args.arms[i % len(args.arms):] + args.arms[:i % len(args.arms)]:
            print(json.dumps({"round": i + 1, **run(image, arm)}), flush=True)


if __name__ == "__main__":
    main()
