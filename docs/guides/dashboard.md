# Dashboard

Open the owner dashboard on the machine that runs Dom, or put it behind Cloudflare Access for use on other devices.

## Set it up

Pick the dashboard's door once, in first setup or later with `dom setup <home> dashboard`: **Off**, **This machine
only** or **Cloudflare Access**. The running dashboard never changes this part: **Settings → Setup → Dashboard** shows the
command to run on the machine Dom runs on. Setup checks the port, and for Access it fetches your team's signing key.
Outside Dom you only create the Cloudflare tunnel and Access application, as described [below](#publish-with-cloudflare-access).

## This machine only

This is the default on a first run. The dashboard listens on `127.0.0.1` (port 8484 unless you pick another; the media studio
uses 8080 by default) and keeps a random token in `DOM_DASHBOARD_TOKEN` in `.env`. Run this on the machine that runs
Dom:

```sh
uv run dom dashboard-link ~/dom-home
```

It prints a one-time link such as `http://127.0.0.1:8484/app/login#c=<code>`. Open it in a browser on that machine. The
link works once and expires in 10 minutes. Your browser then holds a sign-in cookie for 14 days, named for the port
(`dom_session_8484`), so two Doms on one machine don't sign each other out. A new link signs in another browser.

- The code travels after the `#`, so it never reaches a log or a request line.
- The cookie is accepted only by a dashboard with just a token on this machine. It is never accepted behind Cloudflare
  Access or on a network address, and changing `DOM_DASHBOARD_TOKEN` signs every browser out.
- The page answers only to the `Host` names `127.0.0.1`, `localhost` and `[::1]` with its port, and to the host of
  `web.public_url` when a proxy on this machine serves it there (such as Tailscale Serve, which ends HTTPS and
  forwards to loopback). Changes from that address must come from exactly `web.public_url`'s origin, `https` included.
- On a Raspberry Pi over SSH, `dom dashboard-link` also prints the `ssh -L` line to run on your own computer first.
  [Raspberry Pi deployment](raspberry-pi.md#set-up-dom-on-the-pi).
- A phone or another computer can't reach this address. For those, use Cloudflare Access.

### Use the token without a browser

To set it up by hand, set `enabled = true`, `bind = "127.0.0.1"` and `port = 8484` in `[web]`, leave `access_team` and
`access_aud` empty, and set `dev_token_env = "DOM_DASHBOARD_TOKEN"`. Put a random value of at least 32 characters under
`DOM_DASHBOARD_TOKEN` in the environment or `DOM_HOME/.env`. Dom refuses to start if the token is shorter, if `bind` is
not a loopback address, or if `access_team` or `access_aud` is also set. A script or `curl` can supply that value as an
`Authorization: Bearer <token>` header on each request.

Restart Dom after changing `config.toml`. To verify access locally, paste your token at the hidden prompt in
Bash or Zsh. You should see HTTP 200.

```sh
printf 'Dashboard token: '
read -rs dom_dashboard_token
printf '\n'
curl --silent --output /dev/null --write-out '%{http_code}\n' \
  --header "Authorization: Bearer $dom_dashboard_token" http://127.0.0.1:8484/app
unset dom_dashboard_token
```

Switching to Access with `dom setup <home> dashboard` removes the local token from `.env`.

## Publish with Cloudflare Access

The dashboard runs inside `dom run` and is off by default. Use the existing
self-hosted Cloudflare Access application with an allow policy for the owner.
The tunnel validates Access before forwarding the request. Dom independently
validates the signed assertion against the same team and application audience.
[Cloudflare Access JWT validation](https://developers.cloudflare.com/cloudflare-one/access-controls/applications/http-apps/authorization-cookie/validating-json/).

## Docker bridge

Use this layout when Dom runs on the host and `cloudflared` runs in Docker on
an existing private bridge. The example public hostname is
`dashboard.example.org` and the tunnel is `<tunnel>`. Keep the existing ingress
service `http://<forwarder>:8080` and its Access validation.

Find the IPv4 gateway of the bridge used by `cloudflared`.

```sh
docker network inspect '<tunnel-network>' --format '{{json .IPAM.Config}}'
```

Set these keys in `DOM_HOME/config.toml`. Replace `<bridge-gateway>` with that
gateway address, `<team>` with the bare Cloudflare Access team name, and
`<aud>` with the dashboard application's audience tag.

```toml
[web]
enabled = true
bind = "<bridge-gateway>"
port = 8080
access_team = "<team>"
access_aud = "<aud>"
dev_token_env = ""
```

Optionally add `access_emails = ["<owner-email>"]` to also require the
verified assertion's `email` claim to be on that list (compared
case-insensitively). Without it, Dom accepts anyone the Access policy admits,
which is right while the policy allows only the owner. Use the list as a
second lock if the policy is ever widened.

Restart Dom with its existing service or `dom run '<DOM_HOME>'`.
The listening address is the bridge gateway. Keep TCP port 8080 reachable
from the dashboard bridge and block it at the LAN interface if the host
routes LAN traffic to the bridge.

Build the forwarder with Alpine and socat, then run it on the same network
as `cloudflared`. Use the same gateway value as `web.bind`.

```sh
docker build -t dom-dashboard-forwarder - <<'DOCKERFILE'
FROM alpine:3
RUN apk add --no-cache socat
ENTRYPOINT ["socat"]
DOCKERFILE

docker run -d --name '<forwarder>' \
  --network '<tunnel-network>' \
  --restart unless-stopped --memory 16m \
  dom-dashboard-forwarder TCP-LISTEN:8080,reuseaddr,fork 'TCP:<bridge-gateway>:8080'
```

The container listens on the Docker network with no published host port.
The ingress can continue to use the same service name. Keep the original
public `Host` and Cloudflare's `X-Forwarded-Proto` through the proxy so
the browser origin matches on dashboard actions.
[Cloudflare tunnel origin parameters](https://developers.cloudflare.com/cloudflare-one/networks/connectors/cloudflare-tunnel/configure-tunnels/origin-parameters/),
[Cloudflare request headers](https://developers.cloudflare.com/fundamentals/reference/http-headers/#x-forwarded-proto).

## Loopback alternative

When `cloudflared` and Dom share the host's network namespace, set
`bind = "127.0.0.1"` and point the existing Access-protected ingress at
`http://127.0.0.1:8080`. The loopback address in a bridge-mode container
belongs to that container, so use the bridge setup in that case.

## Check the deployment

- From the origin host, request the configured address and port without an
  assertion. Dom should respond with HTTP 403.
- Open the public hostname in a private browser window and confirm that
  the Access sign-in appears. Sign in as the owner, open the dashboard, and
  check a same-origin action such as saving an edit to a memory file.
- In the bridge setup, check from a LAN device that the host's dashboard
  listener is unreachable.

## Documents on the Files page

Open a Word, Excel, PowerPoint or PDF file (or an older or OpenDocument one) in Library → Files and you see its first 20
pages as pictures, roughly as they would print. **Text** switches to the words where Dom can read them. A sheet with
many columns is made one page wide.

This needs Docker on the computer that runs Dom. Dom sets up what draws the pages there by himself (about 1 GB), or run
`dom build-page-images <home>`. Without it the page shows what it showed before. Each file is drawn in a fresh
container with no network and nothing of yours mounted; macros are off and outside links are not loaded. A file
protected with a password has no pictures. Pages are drawn when a document reaches Dom in your DM, when you upload one
or when Dom saves one; anything else is drawn when you first open it.

## Google's OAuth callback

Connecting Google (see [Google Calendar and Gmail](google.md)) sends the browser back to
`<web.public_url>/api/integrations/google/callback`. That is a top-level navigation, so the browser sends its Access
session cookie and the callback authenticates like any dashboard request: do not add an Access bypass for it. Allow
that exact URI in the Google OAuth client. On a bearer-token dashboard a browser cannot send the token on that redirect, so
this one `GET` path skips the token check and is authenticated by its single-use `state` matching the cookie the
authenticated connect request set; every other path still needs the token.
