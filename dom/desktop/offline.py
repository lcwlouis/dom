"""No internet in the owner's desktop container while a build runs in it.

The container stays on its Docker network, because Dom reaches the desktop API through the port Docker publishes
for it, and a container on an internal network, or on none, loses that port. Instead, for the length of the build, a
short-lived helper container joins the desktop container's network namespace and changes its routes:

- every default route goes, so nothing beyond the desktop network's own subnet has a route;
- Docker's own DNS resolver (127.0.0.11) is routed to a blackhole, so names stop resolving too (that resolver
  forwards from the host, so it would answer without a default route).

The desktop container has no NET_ADMIN, so nothing in it, root included, can put a route back. Its own loopback (the
browser looking at the app on localhost) and the published API keep working. The desktop network's subnet stays as
reachable as the desktop firewall already allows: the host's gateway address and any other container on that network.

The helper runs from an image pinned by digest, never pulled (`--pull=never`), with no capability but NET_ADMIN, and
then goes. Dom checks the cut from inside the desktop container itself (with `docker exec`, not through its shell)
before a build starts: no route through a gateway, and a name that does not resolve. A build whose cut could not be
applied or proven never starts. Restoring is the same helper in reverse, with the gateway Docker reports for the
network, followed by the same check the other way.
"""

from __future__ import annotations

import ipaddress
import json
import re

# alpine 3.22 (its multi-platform index, so the same digest on amd64 and arm64), for busybox `ip`. Pull it once
# with `docker pull` of this name; Dom never pulls.
IMAGE = "alpine@sha256:49340b346798875b5592e5d420241f2f9cfba5f47e62ebb1446a1b34734e898f"
DNS = "127.0.0.11"  # Docker's resolver inside a container on a user-defined network
TABLE = "200"  # a routing table of Dom's own, holding only the resolver's blackhole
SECONDS = 30  # one helper container, start to finish
LABEL = "dom.offline=1"
# Ends with nothing but on-link routes and the resolver blackholed. Rule 10 sends the resolver's address to table 200
# before the local table (moved from 0 to 100) can claim it as a loopback address; the main table follows as before.
CUT = f"""set -eu
while ip route del default 2>/dev/null; do :; done
while ip -6 route del default 2>/dev/null; do :; done
ip route replace blackhole {DNS}/32 table {TABLE}
ip rule show | grep -q '^10:' || ip rule add pref 10 to {DNS}/32 lookup {TABLE}
ip rule show | grep -q '^100:' || ip rule add pref 100 lookup local
if ip rule show | grep -q '^0:'; then ip rule del pref 0; fi
ip route show | grep -q '^default' && exit 3
exit 0
"""
# The other way, in an order that never leaves the local table out: rule 0 back first, then Dom's own rules and
# table, then the default route through the network's gateway ($1). (busybox `ip route show default` lists every
# route, so the default one is found by its first word.)
RESTORE = f"""set -eu
ip rule show | grep -q '^0:' || ip rule add pref 0 lookup local
while ip rule del pref 100 2>/dev/null; do :; done
while ip rule del pref 10 2>/dev/null; do :; done
ip route flush table {TABLE} 2>/dev/null || true
ip route show | grep -q '^default' || ip route add default via "$1"
exit 0
"""
# Run in the desktop container with `docker exec` as its own user (LocalSandbox.exec_helper): how many routes lead
# through a gateway (IPv4 and IPv6; a route to 0.0.0.0 or a ::/0 one counts even without one; reject routes are not a
# way out), and
# whether a public name resolves.
CHECK = r"""
import json, socket
def v4():
    count = 0
    with open('/proc/net/route') as f:
        for line in f.read().splitlines()[1:]:
            p = line.split()
            if len(p) >= 4 and (int(p[1], 16) == 0 or int(p[3], 16) & 0x2):
                count += 1
    return count
def v6():
    count = 0
    try:
        f = open('/proc/net/ipv6_route')
    except OSError:
        return 0
    with f:
        for line in f:
            p = line.split()
            if len(p) < 10 or int(p[8], 16) & 0x200:
                continue
            if p[1] == '00' or int(p[8], 16) & 0x2:
                count += 1
    return count
try:
    socket.getaddrinfo('example.com', 443)
    dns = 'resolves'
except OSError:
    dns = 'fails'
print(json.dumps({'routes': v4() + v6(), 'dns': dns}))
"""
_ANSWER = re.compile(r'\{"routes": \d+, "dns": "(?:resolves|fails)"\}')


def helper_argv(container: str, name: str, script: str, *args: str) -> list[str]:
    """`docker run` of the route helper in `container`'s network namespace: the pinned image, never pulled, no
    capability but NET_ADMIN, read-only, small, and gone when done."""
    return [
        "run", "--rm", "--name", name, "--pull=never", "--network", f"container:{container}", "--label", LABEL,
        "--cap-drop", "ALL", "--cap-add", "NET_ADMIN", "--security-opt", "no-new-privileges", "--read-only",
        "--memory", "32m", "--memory-swap", "32m", "--pids-limit", "16", "--no-healthcheck",
        "--entrypoint", "/bin/sh", IMAGE, "-c", script, "dom-offline", *args,
    ]


def gateway_ip(value: str) -> str:
    """The gateway as an IPv4 address, or ValueError: it goes on a command line."""
    return str(ipaddress.IPv4Address(value))


def read_check(answer: dict) -> dict:
    """What CHECK found, from LocalSandbox.exec_helper's answer: {"routes": int, "dns": "resolves" | "fails"}, or
    ValueError when the helper did not answer as CHECK does."""
    lines = (answer.get("stdout") or "").strip().splitlines()
    if answer.get("exit_code") != 0 or len(lines) != 1 or not _ANSWER.fullmatch(lines[0]):
        raise ValueError("the network check gave no answer")
    return json.loads(lines[0])


def is_cut(found: dict) -> bool:
    return found.get("routes") == 0 and found.get("dns") == "fails"


def is_open(found: dict) -> bool:
    """Restored: a route out again. DNS is not part of it: a host without internet has none either."""
    return isinstance(found.get("routes"), int) and found["routes"] > 0
