# GitHub, Home Assistant and Proxmox in Today

The dashboard's Today page can show three read-only sources, to the owner only. Each one is off until you add its keys
to `.env` in Dom's home and switch it on. Dom only sends `GET` requests to them: there is nothing in this feature that
merges, comments, toggles a device or starts a guest.

After setting up a service and restarting Dom, open **Today → Connections** and choose **Show** for that service.
Choose **Hide** to stop reading it. Changing the connection settings requires opting in again. The same panel also
has [travel email, Google Tasks and shared calendars](google.md#travel-email-on-today).

The keys are set by editing `.env` by hand. The dashboard cannot change them, and Dom cannot ask for them, so nobody can
repoint a token at another server from the web or from a chat. Dom does not use `gh`, git credentials or any other token
it finds on the machine.

## GitHub

Today shows open pull requests that ask for your review (team requests included) and the open issues and pull requests
assigned to you, newest first, with their titles, repository names and links to github.com.

Make a [fine-grained personal access token](https://github.com/settings/personal-access-tokens) with an expiry date,
the repositories you want, and **Issues: read-only** and **Pull requests: read-only**:

```sh
DOM_TODAY_GITHUB_TOKEN=paste-the-token-here
```

A fine-grained token covers one account or organisation, so work in others is missing from Today. A classic token with
the `repo` scope covers them all, but it can also **write** to every repository you can. Dom does not use that access,
but anyone who copies the token can, so prefer the fine-grained one.

## Home Assistant

Today shows the sensors you list, with their friendly names and current readings.

```sh
DOM_TODAY_HA_URL=https://ha.example.com:8123
DOM_TODAY_HA_TOKEN=paste-the-long-lived-token-here
DOM_TODAY_HA_ENTITIES=sensor.kitchen_temperature,binary_sensor.washer_problem
```

Create the token under your Home Assistant profile → **Security** → **Long-lived access tokens**.

**A Home Assistant token cannot be made read only.** It can do everything its user can, including controlling devices.
Make a separate user without administrator rights for Dom, and revoke the token if `.env` is ever copied.

- At most 8 entity IDs, separated by commas. Only `sensor.` and `binary_sensor.` IDs.
- IDs with a word such as `location`, `geocoded`, `ssid`, `ip`, `mac`, `alarm` or `camera` are refused, and so are
  motion, occupancy and presence sensors and anything that carries coordinates. Do not list a sensor whose name or
  reading tells where someone is: the filter cannot recognise every one.
- Readings shown are numbers with their unit, on or off, a short word, or a time. Other text is not shown. Network
  addresses in friendly names are hidden.

## Proxmox

Today shows how many nodes are online, guests running and storages available, the shortest uptime among them, quorum and
failed high-availability guests. It names no node, guest or storage.

Give Dom a user and a token that can only audit. On a node, as root:

```sh
pveum user add dom@pve
pveum acl modify / -user dom@pve -role PVEAuditor
pveum user token add dom@pve today -privsep 1
pveum acl modify / -token 'dom@pve!today' -role PVEAuditor
```

The third command prints the token's secret once. Join the token ID and the secret with `=`:

```sh
DOM_TODAY_PVE_URL=https://pve.example.com:8006
DOM_TODAY_PVE_TOKEN=dom@pve!today=paste-the-secret-here
DOM_TODAY_PVE_CA_FILE=pve-root-ca.pem
```

`PVEAuditor` has to be on `/`. With less, Today says so instead of summing up only the part the token can see.

## Certificates and addresses

Both URLs must be `https://` with only a host and an optional port. Dom always checks the certificate and the host name,
follows no redirect and ignores proxy settings. **Plain `http://` does not work**, also on your own network: give Home
Assistant a certificate first (a reverse proxy or its remote access address will do).

A certificate from a public authority needs nothing more. For your own authority, or the one Proxmox makes for itself,
copy the CA certificate (on Proxmox `/etc/pve/pve-root-ca.pem`, never the `.key` file) into Dom's home and name it with
`DOM_TODAY_PVE_CA_FILE` or `DOM_TODAY_HA_CA_FILE`. A relative path is read from Dom's home. That source then trusts only
this authority. The host in the URL must be one the certificate names.

## Limits and privacy

- At most 8 rows from each source. Today says when GitHub has more.
- A source gets 15 seconds for all of its requests, 8 for each one, and replies over 2 MiB (64 KiB for one sensor) are
  refused. There is no paging.
- One load makes 3 GitHub searches, one request for each listed sensor, or 2 Proxmox requests. GitHub allows 30
  searches a minute, shared with anything else using your account.
- Errors are short fixed sentences. What a service answered, its address and your tokens are not shown or logged, and
  tokens are masked like Dom's other keys.
- The titles, repository names and friendly names are your own text and appear on Today as they are, apart from the
  masking above.
