"""The owner's queue, counted one way for every surface: Shell, Home, the DM panel and Waiting.

One unit is one eligible pending row: a proposal (a memory import counts one per fact), a chat request, a desktop
permission request or a secret request. A message waiting out its undo window is an automatic send: it needs no
decision, so it is counted apart and never called an approval. `count` is the legacy total, units plus sends.

This builds no rendered diffs and reads no settled history, and it reads no proposal bodies beyond one import-batch
field and a send's target title. Expiry runs first (`close_stale` reads memory edits only), so nothing counted
could only fail. In a summary, `label` and `detail` are the old Home list's display text and `detail` can carry a
secret's label or a permission's site; typed consumers use `title`, `units`, `mode` and `target`. Summaries are for
the owner's dashboard only, never a group prompt.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

from dom.store.store import UNDO_SENT_SOURCE
from dom.telegram import owner
from dom.web.shared import IMPORT_SERVICES, _proposal_label

SUMMARIES = 3


def plural(count: int, one: str, many: str) -> str:
    return one if count == 1 else many


def describe(decisions: int, automatic: int) -> str:
    """The queue in one line, for the status pill and Telegram's /pending: what needs the owner, then (apart) what
    sends by itself. Empty when neither."""
    sending = f"{automatic} {plural(automatic, 'message', 'messages')} sending by itself"
    if not decisions:
        return sending if automatic else ""
    line = f"{decisions} {plural(decisions, 'thing needs', 'things need')} you"
    return f"{line}, {sending}" if automatic else line


IMMINENT = timedelta(seconds=60)  # a send due this soon is worth a nudge, apart from the counts
QUEUE = {"type": "queue", "href": "/app/waiting"}  # no safe address of its own: the page, never a secret-entry link


async def read(app, kind: str = "", source: str = "", *, summaries: bool = False, eligibility: bool = False) -> dict:
    await app.proposals.close_stale()
    await app.secret_requests.expire_pending()
    now = app.dispatch.now().astimezone(timezone.utc)
    everything = not kind and not source

    def select():
        conn = app.store._conn
        decisions = 0

        # Keep one eligibility predicate per source. The shell needs only counts,
        # Waiting also needs proposal IDs and Today needs the actual summaries.
        def collect(columns: str, query: str, params: tuple = (), *, order: str = "id") -> list[dict]:
            nonlocal decisions
            if not columns:
                decisions += conn.execute(f"SELECT count(*) {query}", params).fetchone()[0]
                return []
            items = [dict(row) for row in conn.execute(f"SELECT {columns} {query} ORDER BY {order}", params)]
            decisions += len(items)
            return items

        proposals = "FROM proposals WHERE status = 'pending'"
        if kind:
            proposals += " AND kind = ?"
        if source:
            proposals += " AND source = ?"
        columns = "id" if eligibility else ""
        if summaries:
            columns = ("id, public_id, kind, source, title, CASE WHEN kind = 'memory_fact' AND source GLOB 'import:*' "
                       "THEN json_extract(body_json, '$.import_batch') END AS batch")
        rows = collect(columns, proposals, tuple(value for value in (kind, source) if value))
        chats = collect(
            "chat_id, title, invited_by_handle" if summaries else "",
            "FROM chats WHERE authorization_status = 'pending_approval' AND reachable = 1 AND hidden = 0",
            order="chat_id",
        ) if (not kind or kind == "chat_approval") and not source else []
        desktop = collect("action, site, detail" if summaries else "",
                          "FROM desktop_permission_history WHERE status = 'pending'") if everything else []
        secrets = collect("label" if summaries else "", "FROM secret_requests WHERE status = 'pending' AND expires_at > ?",
                          (now.isoformat(),)) if everything else []
        sends = []
        if (not kind or kind == "cross_chat") and source in ("", UNDO_SENT_SOURCE):
            delivery = "SELECT c.send_after, c.preview_msg_id FROM cross_chat c "
            if summaries:
                delivery = (
                    "SELECT c.id, c.send_after, c.preview_msg_id, p.public_id, json_extract(p.body_json, '$.target_title') AS title "
                    "FROM cross_chat c LEFT JOIN proposals p ON p.id = c.proposal_id "
                )
            sends = [dict(row) for row in conn.execute(
                delivery + "WHERE c.status = 'queued' AND c.send_after IS NOT NULL ORDER BY c.send_after, c.id"
            )]
        return decisions, rows, chats, sends, desktop, secrets

    decisions, rows, chats, sends, desktop, secrets = await app.store._run(select)
    for send in sends:  # the undo window starts when the preview reaches the owner's DM; until then send_after is a placeholder
        send["seconds_left"] = max(0, int((datetime.fromisoformat(send["send_after"]) - now).total_seconds())) if send["preview_msg_id"] else None
    result = {
        "count": decisions + len(sends), "decisions": decisions, "automatic_sends": len(sends), "as_of": now.isoformat(),
        "imminent_send": any(send["seconds_left"] is not None and send["seconds_left"] <= IMMINENT.total_seconds() for send in sends),
    }
    if eligibility:
        result["proposal_ids"] = {row["id"] for row in rows}
    if summaries:
        result.update(items=_summaries(app, rows, chats, sends, desktop, secrets)[:SUMMARIES], href=QUEUE["href"])
        # For Home's upcoming list: its caller takes this out before the answer goes to the dashboard.
        result["sending"] = [{"title": send["title"] or "another chat", "seconds_left": send["seconds_left"]} for send in sends]
    return result


def _summaries(app, rows: list[dict], chats: list[dict], sends: list[dict], desktop: list[dict], secrets: list[dict]) -> list[dict]:
    """`label` and `detail` are what the old Home list showed; `target`, `mode`, `title` and `units` are the typed shape."""
    from dom.desktop.permissions import ACTION_META

    found: list[dict] = []
    batches: dict[tuple, dict] = {}

    def add(label: str, detail: str, target: dict, mode: str = "requires_decision") -> dict:
        found.append({"target": target, "mode": mode, "title": label, "units": 1, "label": label, "detail": detail})
        return found[-1]

    for request in desktop:
        add(f"Permission: {ACTION_META.get(request['action'], {}).get('label', request['action'])}", request["site"] or request["detail"], QUEUE)
    for request in secrets:
        add("Secret requested", request["label"], QUEUE)  # the dedicated secret flow, never a link built from this
    for row in rows:
        target = {"type": "proposal", "publicId": row["public_id"]}
        if row["kind"] == "memory_fact" and row["source"].startswith("import:"):
            key = (row["source"], row["batch"])
            if key in batches:
                batches[key]["units"] += 1
                batches[key]["detail"] = f"{batches[key]['units']} facts"
                continue
            service = row["source"].partition(":")[2]
            batches[key] = add(f"Memory imported from {IMPORT_SERVICES.get(service, service)}", "1 fact", target)
        else:
            add(_proposal_label(row["kind"], row["source"]), row["title"], target)
    for send in sends:
        target = {"type": "pendingSend", "id": send["id"], "proposalId": send["public_id"]} if send["public_id"] else QUEUE
        add("Sending soon", send["title"] or "another chat", target, "automatic_send")
    for chat in chats:
        add("Group approval" if int(chat["chat_id"]) < 0 else "Stranger DM approval", owner.display_title(chat, app.owner_id), QUEUE)
    return found
