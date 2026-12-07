"""No internet in the owner's desktop container while a build runs in it.

The container stays on its Docker network, because Dom reaches the desktop API through the port Docker publishes
for it, and a container on an internal network, or on none, loses that port. Instead, before the build starts, a
short-lived helper container joins the desktop container's network namespace and cuts it off:

- every default route goes, so nothing beyond the desktop network's own subnet has a route;
- Docker's own DNS resolver (127.0.0.11, which forwards from the host) is routed to a blackhole;
- and, because routes only steer sockets that ask the routing table (a socket bound to a device with
  SO_BINDTODEVICE skips the blackhole), the packets themselves are dropped with `tc` on each interface's way out:
  on loopback, everything to the resolver; on every other interface, everything but ARP and plain IPv4 packets to
  the network's gateway (which the published API's replies go to): version 4 with a 20-byte header, so no IP
  options, and so no source route that names another hop. Other containers on the desktop network get no answer.

The desktop container has no NET_ADMIN, so nothing in it, root included, can change a route or a filter. Its own
loopback (the browser looking at the app on localhost) and the published API keep working.

The helper is the desktop container's own image, by the id Docker reports for that container (`--pull=never`), so
its `ip` and `tc` are the image's, untouched by anything that ran in the container. It joins the container by id, so
it can never act on a newer container of the same name, has no capability but NET_ADMIN, and is gone when done. Dom
then checks the cut from inside the desktop container (with `docker exec`, not through its shell): no route through
a gateway, a name that does not resolve, and no answer from the resolver to a socket bound to loopback. A build whose
cut could not be applied or proven never starts.

Nothing puts the network back: after the build, Dom removes the container (worker._return_build), so whatever the
build left running there goes with it, and the next task starts a fresh container with its usual network.
"""

from __future__ import annotations

import ipaddress
import json
import re

DNS = "127.0.0.11"  # Docker's resolver inside a container on a user-defined network
TABLE = "200"  # a routing table of Dom's own, holding only the resolver's blackhole
SECONDS = 30  # one helper container, start to finish
LABEL = "dom.offline=1"
CONTAINER_ID = re.compile(r"[0-9a-f]{64}")
IMAGE_ID = re.compile(r"sha256:[0-9a-f]{64}")
# Run as root in the helper, with the network's gateway as $1. Rule 10 sends the resolver's address to table 200
# before the local table (moved from 0 to 100) can claim it as a loopback address. busybox and iproute2 differ in
# what `ip route show default` lists, so the default route is found by its first word. Exit 3: the cut is not all
# there afterwards.
CUT = f"""set -eu
gw="$1"
while ip route del default 2>/dev/null; do :; done
while ip -6 route del default 2>/dev/null; do :; done
ip route replace blackhole {DNS}/32 table {TABLE}
ip rule show | grep -q '^10:' || ip rule add pref 10 to {DNS}/32 lookup {TABLE}
ip rule show | grep -q '^100:' || ip rule add pref 100 lookup local
if ip rule show | grep -q '^0:'; then ip rule del pref 0; fi
tc qdisc replace dev lo clsact
tc filter del dev lo egress 2>/dev/null || true
tc filter add dev lo egress pref 10 protocol ip u32 match ip dst {DNS}/32 action drop
devs=$(ip -o link show | awk -F': ' '{{print $2}}' | sed 's/@.*//' | grep -vx lo || true)
[ -n "$devs" ] || exit 3
for dev in $devs; do
  tc qdisc replace dev "$dev" clsact
  tc filter del dev "$dev" egress 2>/dev/null || true
  tc filter add dev "$dev" egress pref 10 protocol arp u32 match u32 0 0 action pass
  tc filter add dev "$dev" egress pref 20 protocol ip u32 match ip dst "$gw"/32 match u8 0x45 0xff at 0 action pass
  tc filter add dev "$dev" egress pref 30 protocol all u32 match u32 0 0 action drop
done
ip route show | grep -q '^default' && exit 3
tc filter show dev lo egress | grep -q 'gact action drop' || exit 3
for dev in $devs; do
  [ "$(tc filter show dev "$dev" egress | grep -c 'gact action drop')" = 1 ] || exit 3
done
exit 0
"""
# Run in the desktop container with `docker exec` as its own user (LocalSandbox.exec_helper): how many routes lead
# through a gateway (IPv4 and IPv6; a route to 0.0.0.0 or a ::/0 one counts even without one; reject routes are not a
# way out), whether a public name resolves, and whether the resolver answers a socket bound to loopback, over UDP or
# TCP (the way past a blackhole route).
CHECK = r"""
import json, socket, struct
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
def bound():
    query = struct.pack('>6H', 0x4444, 0x0100, 1, 0, 0, 0) + b'\x07example\x03com\x00' + struct.pack('>2H', 1, 1)
    for kind in (socket.SOCK_DGRAM, socket.SOCK_STREAM):
        s = socket.socket(socket.AF_INET, kind)
        s.settimeout(2)
        try:
            try:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BINDTODEVICE, b'lo')
            except OSError:
                pass
            s.bind(('127.0.0.1', 0))
            if kind == socket.SOCK_DGRAM:
                s.sendto(query, ('127.0.0.11', 53))
            else:
                s.connect(('127.0.0.11', 53))
                s.sendall(struct.pack('>H', len(query)) + query)
            if s.recv(512):
                return 'answers'
        except OSError:
            pass
        finally:
            s.close()
    return 'silent'
try:
    socket.getaddrinfo('example.com', 443)
    dns = 'resolves'
except OSError:
    dns = 'fails'
print(json.dumps({'routes': v4() + v6(), 'dns': dns, 'resolver': bound()}))
"""
_ANSWER = re.compile(r'\{"routes": \d+, "dns": "(?:resolves|fails)", "resolver": "(?:answers|silent)"\}')


def helper_argv(container_id: str, image_id: str, name: str, script: str, *args: str) -> list[str]:
    """`docker run` of the route helper in the network namespace of the container with this id: the desktop's own
    image by id, never pulled, root with no capability but NET_ADMIN, read-only, small, and gone when done."""
    if not CONTAINER_ID.fullmatch(container_id) or not IMAGE_ID.fullmatch(image_id):
        raise ValueError("the helper runs only by a container's and an image's full ids")
    return [
        "run", "--rm", "--name", name, "--pull=never", "--network", f"container:{container_id}", "--label", LABEL,
        "--user", "0:0", "--cap-drop", "ALL", "--cap-add", "NET_ADMIN", "--security-opt", "no-new-privileges",
        "--read-only", "--memory", "64m", "--memory-swap", "64m", "--pids-limit", "32", "--no-healthcheck",
        "--entrypoint", "/bin/sh", image_id, "-c", script, "dom-offline", *args,
    ]


def gateway_ip(value: str) -> str:
    """The gateway as an IPv4 address, or ValueError: it goes on a command line."""
    return str(ipaddress.IPv4Address(value))


def read_check(answer: dict) -> dict:
    """What CHECK found, from LocalSandbox.exec_helper's answer: {"routes": int, "dns": "resolves" | "fails",
    "resolver": "answers" | "silent"}, or ValueError when the helper did not answer as CHECK does."""
    lines = (answer.get("stdout") or "").strip().splitlines()
    if answer.get("exit_code") != 0 or len(lines) != 1 or not _ANSWER.fullmatch(lines[0]):
        raise ValueError("the network check gave no answer")
    return json.loads(lines[0])


def is_cut(found: dict) -> bool:
    return found.get("routes") == 0 and found.get("dns") == "fails" and found.get("resolver") == "silent"
