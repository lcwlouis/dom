"""Fictional owner, duplicate calls, pinned Telegram cards and independent dashboard edits."""
import asyncio
from dataclasses import replace
import json

from dom.models import StoredMessage, VISIBILITY_OWNER_PRIVATE
from dom.tools import TurnCtx, enabled_tools
from test_tracer import JSON, SAME_SITE
from tghelpers import OWNER, FRIEND

CREATE = {"action": "create", "title": "Rain walk", "kind": "markdown", "body": "# Saturday\n\nMuseum ☔"}
BASE = "/api/artifacts/"


async def request_turn(app, msg_id, thread=None, reply=None, text="Make a private artifact"):
    await app.store.set_chat_auth_status(OWNER, "approved", title="Owner")
    row = StoredMessage(chat_id=str(OWNER), role="user", sender_user_id=OWNER, authored=True, thread_id=thread,
                        msg_id=msg_id, reply_to_msg_id=reply, text=text, visibility_scope=VISIBILITY_OWNER_PRIVATE,
                        created_at=app.dispatch.now().isoformat())
    row.id = await app.store.record_new_message(row)
    return TurnCtx("owner_dm", OWNER, OWNER, app.home, app.store, OWNER, app=app, reply_turn=True, thread_id=thread,
                   owner_texts=(text,), owner_texts_unread=True, artifact_request=row)


async def capability(app):
    app.config = app.config.model_copy(update={"web": app.config.web.model_copy(update={"public_url": "https://dashboard.example"})})
    for scope in ("friend_dm", "group"):
        assert "artifact" not in {t.name for t in await enabled_tools(app, scope)}
    tools = {t.name: t for t in await enabled_tools(app, "owner_dm")}
    assert "artifact" in tools
    return tools["artifact"].handler


async def test_journey(make_app, browser):
    app = make_app()
    call = await capability(app)
    ctx = await request_turn(app, 1)
    results = await asyncio.gather(call(CREATE, ctx), call(CREATE, ctx))
    first, second = map(json.loads, results)
    assert first["id"] == second["id"] and first["version"] == second["version"] == 1
    [card] = app.bot.of("send")
    assert first["id"] in card[3]["reply_markup"].inline_keyboard[0][0].url
    assert CREATE["body"] not in card[2]
    path = BASE + first["id"]
    async with browser(app) as client:
        chat = (await client.get("/api/talk", headers=SAME_SITE)).json()["messages"]
        msg = next(m for m in chat if m.get("artifact"))
        assert msg["artifact"] == {"id": first["id"], "version": 1, "title": "Rain walk"}
        assert (await client.get(path, headers={"Sec-Fetch-Site":"cross-site"})).status_code == 403
        assert (await client.post(path + "/delete", json={"base_version": 1})).status_code == 403
        edit = {"base_version": 1, "operation_id": "edit-1", "body": "# Sunday"}
        for _ in range(2):
            response = await client.post(path + "/edit", json=edit, headers=JSON)
            assert response.status_code == 200 and response.json()["version"] == 2, response.text
        stale = await request_turn(app, 2, reply=msg["msg_id"])
        assert (await call({"action":"revise","body":"Do not overwrite","base_version":1}, stale)).startswith("error:")
        assert (await client.get(path + "/download?version=1", headers=SAME_SITE)).content == CREATE["body"].encode()
        assert (await client.get(path, headers=SAME_SITE)).json()["body"] == "# Sunday"
        restore = {"base_version": 2, "version": 1, "operation_id": "restore-1"}
        assert (await client.post(path + "/restore", json=restore, headers=JSON)).json()["version"] == 3
        other = await request_turn(app, 3, thread=75)
        assert (await call({"action":"read","id":first["id"]}, other)).startswith("error:")
        duplicate = json.loads(await call(CREATE, other))
        assert duplicate["id"] != first["id"]
        assert len((await client.get(BASE+"list", headers=SAME_SITE)).json()["items"]) == 2
        app.store.owner_id = FRIEND
        try:
            assert (await client.get(path, headers=SAME_SITE)).status_code == 404
            assert (await call(CREATE, ctx)).startswith("error:")
        finally:
            app.store.owner_id = OWNER
        assert (await client.post(path+"/delete", json={"base_version":3}, headers=JSON)).status_code == 200
        assert (await client.get(path+"/download?version=1", headers=SAME_SITE)).status_code == 404
        assert (await call(CREATE, ctx)).startswith("error:")


async def test_dispatch_from_telegram_and_selected_dashboard_reply(make_app, browser):
    from test_agent import Script, call, make_client, reply, tool_result
    from test_dispatch import deliver
    from dom import artifacts
    from dom.presence import parse_habits
    from tghelpers import drain_dispatch

    app = make_app()
    await capability(app)
    await app.store.set_chat_auth_status(OWNER, "approved")
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    script = Script(reply(tool_calls=[call("artifact", CREATE)]),
                    reply('{"bubbles":[{"text":"Here is your itinerary."}]}'))
    app.client = make_client(script)
    await deliver(app, 12, chat_id=OWNER, sender=OWNER, text="Create a private artifact for a rainy weekend")
    [draft] = await artifacts.listing(app.store, OWNER)
    assert json.loads(tool_result(script.requests[1]))["card_confirmed"]
    await artifacts.create(app.store, OWNER, None, 14, CREATE["title"], "markdown", None, "other", "other")
    script.responses.extend([
        reply(tool_calls=[call("artifact", {"action":"read"})]),
        reply(tool_calls=[call("artifact", {"action":"revise", "base_version":1, "body":"# Rainy Sunday"}, "edit")]),
        reply('{"bubbles":[{"text":"Sunday is indoors now."}]}'),
    ])
    async with browser(app) as client:
        post = {"artifact_id":draft["id"], "artifact_version":1, "text":"Change Sunday in this draft"}
        result = await client.post("/api/talk/send", json=post, headers=JSON)
        assert result.status_code == 200, result.text
        await drain_dispatch(app.dispatch)
        assert (await artifacts.get(app.store, OWNER, draft["id"]))["body"] == "# Rainy Sunday"
        assert (await client.post("/api/talk/send", json=post, headers=JSON)).status_code == 409
        jump = await client.get("/api/talk", params={"message": draft["message_id"]}, headers=SAME_SITE)
        assert jump.json()["messages"][0]["id"] == draft["message_id"]


async def test_ambiguous_or_ineligible_and_network_failure(make_app, monkeypatch):
    app = make_app()
    call = await capability(app)
    ctx = await request_turn(app, 20)
    for bad in [replace(ctx, owner_texts_unread=False), replace(ctx, reply_turn=False), replace(ctx, scheduled_job=True),
                replace(ctx, scope="friend_dm"), replace(ctx, sender_id=FRIEND)]:
        assert (await call(CREATE, bad)).startswith("error:")
    attempts = []
    async def lost(*args, **kwargs):
        attempts.append(args)
        raise TimeoutError()
    monkeypatch.setattr(app.bot, "send_message", lost)
    first = json.loads(await call(CREATE, ctx))
    assert first["saved"] and not first["card_confirmed"]
    assert json.loads(await call(CREATE, ctx)) == first
    assert len(attempts) == 1
    other = await request_turn(app, 21)
    assert json.loads(await call(CREATE, other))["id"] != first["id"]
    edit = {"action":"revise", "base_version":1, "body":"Ambiguous", "id":first["id"]}
    refused = await call(edit, await request_turn(app, 22, text="Change it"))
    assert refused.startswith("error:") and "which draft" in refused


async def test_traces_do_not_keep_artifact_bodies():
    from dom import tracer, turn_log

    trace = turn_log.TurnTrace()
    trace.add_event("tool", {"name": "artifact", "arguments": json.dumps(CREATE), "result": "saved"})
    trace.add_event("model_call", {"request": {"messages": [CREATE]}, "response": {"content": CREATE["body"]}})
    saved = tracer.encode(trace, [])
    assert "Museum" not in json.dumps(saved)
    assert saved["truncated"] and [e["type"] for e in saved["events"]] == ["tool", "model_call"]


async def test_deleted_selection_does_not_redirect_edit_to_remaining_document(make_app):
    from dom import artifacts

    app = make_app()
    call = await capability(app)
    old = json.loads(await call(CREATE, await request_turn(app, 1)))
    other = json.loads(await call(CREATE, await request_turn(app, 2)))
    ctx = await request_turn(app, 3)
    ctx.artifact_request.origin = "dashboard-artifact"
    await artifacts.select_version(app.store, OWNER, 3, old["id"], 1)
    await artifacts.delete(app.store, OWNER, old["id"], 1)
    assert (await call({"action":"read"}, ctx)).startswith("error:")
    assert (await call({"action":"revise","base_version":1,"body":"Wrong one"}, ctx)).startswith("error:")
    assert (await artifacts.get(app.store, OWNER, other["id"]))["version"] == 1


async def test_replacement_requires_entire_selected_version_and_a_stale_card_stays_pinned(make_app):
    from dom import artifacts, artifact_tool

    app = make_app()
    call = await capability(app)
    body = "a" * artifact_tool.READ_LIMIT + "tail"
    draft = json.loads(await call(dict(CREATE, body=body), await request_turn(app, 1)))
    card = await artifacts.card_message(app.store, OWNER, draft["id"], 1)
    turn = await request_turn(app, 2, reply=card)
    edit = {"action": "revise", "body": "replacement", "base_version": 1}
    assert (await call(CREATE, turn)).startswith("error:")
    assert "offset 0" in await call(edit, turn)
    assert "tail" in await call({"action": "read", "offset": artifact_tool.READ_LIMIT}, turn)
    assert "offset 0" in await call(edit, turn)
    await call({"action": "read"}, turn)
    assert f"offset {artifact_tool.READ_LIMIT}" in await call(edit, turn)
    await call({"action": "read", "offset": artifact_tool.READ_LIMIT}, turn)
    for _ in range(2):
        assert json.loads(await call(edit, turn))["version"] == 2
    assert len(app.bot.of("send")) == 2
    stale = await request_turn(app, 3, reply=card)
    assert (await call({"action": "read", "base_version": 2}, stale)).startswith("error:")
    await call({"action": "read"}, stale)
    await call({"action": "read", "offset": artifact_tool.READ_LIMIT}, stale)
    assert "newer version" in await call(edit, stale)
    assert (await artifacts.get(app.store, OWNER, draft["id"]))["version"] == 2


async def test_private_code_download_and_credential_refusal(make_app, browser):
    app = make_app()
    call = await capability(app)
    code = dict(CREATE, kind="code", language="python", title="雨", body="print('雨')\n")
    ctx = await request_turn(app, 1)
    secret = "https://user:fictional@example.org"
    assert "credentials" in await call(dict(code, body=secret), ctx)
    draft = json.loads(await call(code, ctx))
    path = BASE + draft["id"]
    async with browser(app) as client:
        result = await client.get(path + "/download?version=1", headers=SAME_SITE)
        assert result.content == code["body"].encode()
        assert result.headers["content-type"] == "application/octet-stream"
        assert result.headers["content-disposition"].endswith("%E9%9B%A8-v1.py")
        payload = {"base_version": 1, "body": secret, "operation_id": "change"}
        assert (await client.post(path + "/edit", json=payload, headers=JSON)).status_code == 422
        assert (await client.get(path, headers=SAME_SITE)).json()["version"] == 1


async def test_saved_and_sent_claims_have_independent_evidence(make_app):
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    app = make_app()
    ctx = await request_turn(app, 1)
    ledger = TurnLedger()
    function = {"name": "artifact", "arguments": json.dumps(CREATE)}

    async def checked(text):
        result = await verify(Actions(bubbles=[Bubble(text=text)]), ledger, (), ctx, True)
        return " ".join(b.text for b in result.bubbles)

    assert "couldn't confirm" in await checked("Saved the private draft.")
    for bad in ("error: conflict", "{}", '{"saved":true}'):
        assert ledger.record(function, bad, ("artifact", "create", 0)).outcome == "refused"
        assert "couldn't confirm" in await checked("Done.")
    data = {"saved": True, "id": "a" * 32, "version": 1, "card_confirmed": False}
    ledger.record(function, json.dumps(data), ("artifact", "create", 0))
    assert "Saved the private draft." == await checked("Saved the private draft.")
    assert "couldn't confirm the Telegram card" in await checked("Sent the draft card.")
    ledger.record(function, json.dumps(dict(data, card_confirmed=True)), ("artifact", "create", 0))
    assert "Sent the draft card." == await checked("Sent the draft card.")


async def test_delete_during_dashboard_send_still_records_the_accepted_message(make_app, monkeypatch):
    from dom import artifacts, talk

    app = make_app()
    handler = await capability(app)
    doc = json.loads(await handler(CREATE, await request_turn(app, 1)))
    send = app.bot.send_message

    async def during_send(*args, **kwargs):
        sent = await send(*args, **kwargs)
        await artifacts.delete(app.store, OWNER, doc["id"], 1)
        return sent

    monkeypatch.setattr(app.bot, "send_message", during_send)
    outcome = await talk.send_from_dashboard(app, "Change the heading", artifact_id=doc["id"], artifact_version=1)
    recorded = await app.store.get_message(OWNER, outcome.msg_id)
    assert recorded.origin == "dashboard-artifact" and recorded.text == "Change the heading"
    assert not await artifacts.listing(app.store, OWNER)


async def test_restarted_read_rebuilds_progress_and_rechecks_deletion(make_app):
    from dom import artifacts, turn_log
    from dom.artifact_tool import ARTIFACT_TOOL
    from dom.dispatch import TurnAttempt
    from test_agent import call

    app = make_app()
    handler = await capability(app)
    doc = json.loads(await handler({**CREATE, "kind": "code", "body": "if (a < b && c > d) {}"}, await request_turn(app, 1)))
    ctx = await request_turn(app, 2)
    offered = {"artifact": ARTIFACT_TOOL}
    cache = {}

    async def read(turn):
        attempt = TurnAttempt(asyncio.current_task(), 2, turn_log.TurnTrace(), app.dispatch.now(), tool_results=cache)
        return await attempt.run_tool(call("artifact", {"action": "read"}), offered, turn)

    result = await read(ctx)
    restarted = replace(ctx, artifact_reads={})
    assert await read(restarted) == result
    assert restarted.artifact_reads == ctx.artifact_reads != {}
    assert "literal" in ARTIFACT_TOOL.description and "&lt;" in result and "&amp;" in result
    await artifacts.delete(app.store, OWNER, doc["id"], 1)
    assert (await read(replace(ctx, artifact_reads={}))).startswith("error:")


async def test_card_edit_can_correct_one_batch_of_invalid_artifact_calls(make_app):
    from dom import artifacts
    from dom.presence import parse_habits
    from test_agent import Script, call, make_client, reply, tool_result
    from test_dispatch import deliver
    from tghelpers import BOT_USER, tg

    app = make_app()
    handler = await capability(app)
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    original = CREATE["body"] + "\n\n# Sunday\n\nBeach"
    revised = original.replace("Beach", "Gallery")
    draft = json.loads(await handler({**CREATE, "body": original}, await request_turn(app, 12)))
    card = await artifacts.card_message(app.store, OWNER, draft["id"], 1)
    message = tg(chat_id=OWNER, sender=app.bot_id, msg_id=card, text="Rain walk · v1")
    edit = {"action": "revise", "base_version": 1, "body": revised}
    script = Script(
        reply(tool_calls=[call("artifact", {"action": "read"}, "read")]),
        reply(tool_calls=[call("artifact", {**edit, "title": f"wrong {i}"}, f"bad{i}") for i in range(3)]),
        reply(tool_calls=[call("artifact", edit, "corrected")]),
        reply('{"bubbles":[{"text":"Sunday is indoors now."}]}'),
    )
    app.client = make_client(script)
    await deliver(app, 13, chat_id=OWNER, sender=OWNER, text="Change Sunday to indoors. Keep Saturday.",
                  reply_to=message.model_copy(update={"from_user": BOT_USER}))

    current = await artifacts.get(app.store, OWNER, draft["id"])
    assert current["version"] == 2 and current["body"] == revised
    assert (await artifacts.get(app.store, OWNER, draft["id"], 1))["body"] == original
    assert await artifacts.card_message(app.store, OWNER, draft["id"], 2)
    repair = script.requests[2]
    assert any(t["function"]["name"] == "artifact" for t in repair["tools"])
    errors = [m for m in repair["messages"] if m.get("tool_call_id", "").startswith("bad")]
    assert len(errors) == 3
    assert all("base_version" in m["content"] and "wrong" not in m["content"] for m in errors)
    assert json.loads(tool_result(script.requests[3]))["card_confirmed"]


async def test_invalid_artifact_edits_still_stop_after_three_model_responses(make_app):
    from dom import artifacts
    from dom.agent import run_turn
    from dom.artifact_tool import ARTIFACT_TOOL
    from test_agent import FINAL, Script, call, make_client, reply

    app = make_app()
    handler = await capability(app)
    draft = json.loads(await handler(CREATE, await request_turn(app, 12)))
    ctx = await request_turn(app, 13, text="Change my draft")
    await handler({"action": "read"}, ctx)
    script = Script(
        *[reply(tool_calls=[call("artifact", {"action": "update", "body": str(i), "base_version": 1}, str(i))])
          for i in range(3)],
        reply(content=json.dumps(FINAL)),
    )
    await run_turn(make_client(script), [], [ARTIFACT_TOOL], ctx)
    assert len(script.requests) == 4
    assert all("tools" in r for r in script.requests[:3]) and "tools" not in script.requests[3]
    assert (await artifacts.get(app.store, OWNER, draft["id"]))["version"] == 1
    assert await artifacts.card_message(app.store, OWNER, draft["id"], 2) is None
