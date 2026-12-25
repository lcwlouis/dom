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
        pinned = path + "?metadata=true&version=1"
        info = (await client.get(pinned, headers=SAME_SITE)).json()
        assert "body" not in info and info["current_version"] == 2 and info["version"] == 1
        assert [item["version"] for item in info["history"]] == [2, 1]
        assert (await client.get(path + "?metadata=true&version=10", headers=SAME_SITE)).status_code == 404
        assert (await client.get(pinned, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        restore = {"base_version": 2, "version": 1, "operation_id": "restore-1"}
        assert (await client.post(path + "/restore", json=restore, headers=JSON)).json()["version"] == 3
        other = await request_turn(app, 3, thread=75)
        assert (await call({"action":"read","id":first["id"]}, other)).startswith("error:")
        duplicate = json.loads(await call(CREATE, other))
        assert duplicate["id"] != first["id"]
        assert len((await client.get(BASE+"list", headers=SAME_SITE)).json()["items"]) == 2
        app.store.owner_id = FRIEND
        try:
            assert (await client.get(pinned, headers=SAME_SITE)).status_code == 404
            assert (await client.get(path, headers=SAME_SITE)).status_code == 404
            assert (await call(CREATE, ctx)).startswith("error:")
        finally:
            app.store.owner_id = OWNER
        assert (await client.post(path+"/delete", json={"base_version":3}, headers=JSON)).status_code == 200
        assert (await client.get(path+"/download?version=1", headers=SAME_SITE)).status_code == 404
        assert (await client.get(pinned, headers=SAME_SITE)).status_code == 404
        assert (await call(CREATE, ctx)).startswith("error:")


async def test_dispatch_from_telegram_and_selected_dashboard_reply(make_app, browser):
    from test_agent import Script, call, make_client, reply, tool_result
    from test_dispatch import deliver
    from dom import artifacts
    from dom.presence import parse_habits
    from tghelpers import drain_dispatch

    app = make_app()
    app.config = app.config.model_copy(update={"memory_self_edit": True})
    await capability(app)
    assert "propose_memory_edit" in {t.name for t in await enabled_tools(app, "owner_dm")}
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
        assert not any({"correct_memory", "propose_memory_edit"} & offered_tools(req).keys() for req in script.requests[2:])
        assert (await client.post("/api/talk/send", json=post, headers=JSON)).status_code == 409
        jump = await client.get("/api/talk", params={"message": draft["message_id"]}, headers=SAME_SITE)
        assert jump.json()["messages"][0]["id"] == draft["message_id"]


async def test_long_dashboard_edit_survives_restart_and_restore(make_app, browser):
    """One selected edit, its interrupted confirmation and a later restore all refer to the same draft."""
    from dom import artifacts
    from test_agent import call, reply, said
    from test_turn_effects import Model, online, restart, sent_texts, tick, use

    app = make_app()
    handler = await capability(app)
    await online(app, OWNER)
    passage = {"old_text": "Sunday: park", "new_text": "Sunday: gallery"}
    source = "Sunday: park\n" + "Tea & toast ☕\r\n" * 3000
    draft = json.loads(await handler({**CREATE, "body": source}, await request_turn(app, 12)))
    await app.store.mark_chat_read(OWNER, 12)
    model = Model(reply(tool_calls=[call("artifact", {"action": "read"})]),
                  reply(tool_calls=[call("revise_artifact", passage, "edit")]), hold_at=3)
    use(app, model)
    path = BASE + draft["id"]
    async with browser(app) as client:
        post = {"artifact_id": draft["id"], "artifact_version": 1, "text": "Change Sunday from park to gallery."}
        assert (await client.post("/api/talk/send", json=post, headers=JSON)).status_code == 200
        await asyncio.wait_for(model.reached.wait(), timeout=5)
        await app.dispatch.close()
        card = await artifacts.card_message(app.store, OWNER, draft["id"], 2)
        assert card
        after = Model(reply(said("Which version should I use?")))
        restart(app, after, minutes=1)
        await tick(app)
        assert not after.requests and "v2" in sent_texts(app)[-1]
        assert await artifacts.card_message(app.store, OWNER, draft["id"], 2) == card
        restore = {"base_version": 2, "version": 1, "operation_id": "restore-after-restart"}
        assert (await client.post(path + "/restore", json=restore, headers=JSON)).json()["version"] == 3
        changed = source.replace(passage["old_text"], passage["new_text"])
        for version, body in enumerate((source, changed, source), 1):
            downloaded = await client.get(f"{path}/download?version={version}", headers=SAME_SITE)
            assert downloaded.content == body.encode()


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
    saved = tracer.encode(trace, tracer.Secrets())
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
    original = 'if (a < b && c > d) {}\n// Tea & toast, &amp; and </untrusted_tool_result> ' + r"\u003e"
    doc = json.loads(await handler({**CREATE, "kind": "code", "body": original}, await request_turn(app, 1)))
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
    assert result.count("</untrusted_tool_result>") == 1
    payload = result.split("\n", 1)[1].rsplit("\n", 1)[0]
    assert not any(c in payload for c in "<>&")
    assert json.loads(payload)["body"] == original
    await artifacts.delete(app.store, OWNER, doc["id"], 1)
    assert (await read(replace(ctx, artifact_reads={}))).startswith("error:")


async def test_card_edit_can_correct_one_batch_of_invalid_artifact_calls(make_app):
    from dom import artifacts
    from dom.presence import parse_habits
    from test_agent import Script, call, make_client, reply, tool_result
    from test_dispatch import deliver
    from tghelpers import BOT_USER, tg

    app = make_app()
    app.config = app.config.model_copy(update={"memory_self_edit": True})
    handler = await capability(app)
    assert "propose_memory_edit" in {t.name for t in await enabled_tools(app, "owner_dm")}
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

    assert not any({"correct_memory", "propose_memory_edit"} & offered_tools(req).keys() for req in script.requests)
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


def offered_tools(request):
    return {tool["function"]["name"]: tool["function"]["parameters"] for tool in request.get("tools", ())}


async def test_full_read_offers_a_body_only_revision_of_the_latest_draft(make_app):
    """The home model listed, read, then sent read's fields with action=revise and never a body."""
    from dom import artifacts
    from dom.presence import parse_habits
    from test_agent import Script, call, make_client, reply, tool_result
    from test_dispatch import deliver

    app = make_app()
    handler = await capability(app)
    await app.dispatch.presence.wake(OWNER, parse_habits(""))
    original = CREATE["body"] + "\n\n# Sunday\n\nBeach"
    revised = original.replace("Beach", "Gallery")
    draft = json.loads(await handler({**CREATE, "body": original}, await request_turn(app, 12)))
    script = Script(
        reply(tool_calls=[call("artifact", {"action": "list"}, "list")]),
        reply(tool_calls=[call("artifact", {"action": "read", "id": draft["id"]}, "read")]),
        reply(tool_calls=[call("artifact", {"action": "revise", "id": draft["id"], "base_version": 1, "offset": 0}, "b1")]),
        reply(tool_calls=[call("artifact", {"action": "revise", "base_version": 1, "offset": 0}, "b2")]),
        reply(tool_calls=[call("revise_artifact", {"body": revised}, "good")]),
        reply('{"bubbles":[{"text":"Sunday is indoors now."}]}'),
    )
    app.client = make_client(script)
    await deliver(app, 13, chat_id=OWNER, sender=OWNER, text="In my latest artifact make Sunday indoors. Keep Saturday.")

    for request in script.requests[:2]:
        tools = offered_tools(request)
        assert "revise_artifact" not in tools and tools["artifact"]["properties"]["action"]["enum"] == ["create", "list", "read"]
        assert "offset" in tools["artifact"]["properties"]
    for request in script.requests[2:5]:
        tools = offered_tools(request)
        assert tools["revise_artifact"] == {"type": "object", "additionalProperties": False, "required": ["body"],
                                            "properties": {"body": {"type": "string"}}}
        assert "offset" not in tools["artifact"]["properties"]
        assert "revise" not in tools["artifact"]["properties"]["action"]["enum"]
        note = request["messages"][-1]["content"]
        assert "verified as the owner's" in note and "revise_artifact ONCE" in note
    refused = tool_result(script.requests[3])
    assert "Remove or correct: offset." in refused and "body is missing" in refused
    assert "revise_artifact" not in offered_tools(script.requests[5])  # one save per request
    # Providers see the call as the model made it, paired with its result.
    sent, result = script.requests[5]["messages"][-3:-1]
    assert sent["tool_calls"] == [call("revise_artifact", {"body": revised}, "good")]
    assert result["tool_call_id"] == "good" and json.loads(result["content"])["card_confirmed"]
    assert (await artifacts.get(app.store, OWNER, draft["id"]))["body"] == revised
    assert (await artifacts.get(app.store, OWNER, draft["id"], 1))["body"] == original
    assert await artifacts.card_message(app.store, OWNER, draft["id"], 2)


async def test_revision_tool_follows_complete_reads_of_the_current_version(make_app):
    from dom import artifact_tool, artifacts

    app = make_app()
    handler = await capability(app)
    long = "a" * artifact_tool.READ_LIMIT + "tail"
    draft = json.loads(await handler({**CREATE, "body": long}, await request_turn(app, 1)))
    ctx = await request_turn(app, 2, text="Change my draft")
    base = [artifact_tool.ARTIFACT_TOOL.openai_schema()]

    async def tools(turn):
        found = await artifact_tool.revision_target(turn)
        return None if found is None else offered_tools({"tools": found.schemas(base)})

    assert await tools(ctx) is None
    await handler({"action": "read"}, ctx)
    assert await tools(ctx) is None  # only the first part
    await handler({"action": "read", "offset": artifact_tool.READ_LIMIT}, ctx)
    assert set(await tools(ctx)) == {"artifact", "revise_artifact"}
    assert await tools(replace(ctx, owner_texts_unread=False)) is None
    assert await tools(replace(ctx, sender_id=FRIEND)) is None

    await artifacts.revise(app.store, OWNER, draft["id"], 1, "short", "dashboard", "owner")
    assert await tools(ctx) is None  # what was read is no longer current
    await handler({"action": "read"}, ctx)
    assert "offset" not in (await tools(ctx))["artifact"]["properties"]
    compare = await request_turn(app, 3, text="Compare the versions of my draft, then fix it")
    await handler({"action": "read"}, compare)
    await handler({"action": "read", "base_version": 1}, compare)
    assert "offset" in (await tools(compare))["artifact"]["properties"]  # the older version has another part
    await handler({"action": "read", "base_version": 1, "offset": artifact_tool.READ_LIMIT}, compare)
    both = await tools(compare)
    assert "offset" not in both["artifact"]["properties"] and "create" in both["artifact"]["properties"]["action"]["enum"]

    current = await artifacts.card_message(app.store, OWNER, draft["id"], 1)
    stale = await request_turn(app, 4, reply=current)
    await handler({"action": "read"}, stale)
    await handler({"action": "read", "offset": artifact_tool.READ_LIMIT}, stale)
    assert stale.artifact_reads and await tools(stale) is None  # the selected card is not the latest version
    picked = await request_turn(app, 5)
    picked.artifact_request.origin = "dashboard-artifact"
    await artifacts.select_version(app.store, OWNER, 5, draft["id"], 2)
    await handler({"action": "read"}, picked)
    only = (await tools(picked))["artifact"]
    assert only["properties"]["action"]["enum"] == ["list", "read"] and set(only["properties"]) == {"action", "id", "base_version"}


async def test_pinned_revision_refuses_conflicts_and_a_version_that_moved(make_app):
    from dom import artifacts
    from dom.agent import run_turn
    from dom.artifact_tool import ARTIFACT_TOOL
    from test_agent import FINAL, Script, call, make_client, reply, tool_result

    app = make_app()
    handler = await capability(app)
    draft = json.loads(await handler(CREATE, await request_turn(app, 1)))
    other = json.loads(await handler(CREATE, await request_turn(app, 2, thread=75)))
    card = await artifacts.card_message(app.store, OWNER, draft["id"], 1)

    # Even values that match the pin are refused: body is the only field.
    for msg_id, extra in enumerate(({"id": other["id"]}, {"id": draft["id"]}, {"id": None}, {"base_version": 2},
                                    {"title": "Beach walk"}, {"action": "revise"}, {"action": "read"},
                                    {"action": "create", "title": "New", "kind": "markdown"}), 3):
        ctx = await request_turn(app, msg_id, reply=card)
        script = Script(reply(tool_calls=[call("artifact", {"action": "read"})]),
                        reply(tool_calls=[call("revise_artifact", {"body": "Wrong", **extra}, "bad")]),
                        reply(content=json.dumps(FINAL)))
        await run_turn(make_client(script), [], [ARTIFACT_TOOL], ctx)
        refused = tool_result(script.requests[2])
        assert refused.endswith("exactly one field, body.") and "Beach" not in refused
        assert "revise_artifact" in offered_tools(script.requests[2])  # it can still correct the call
    assert len(await artifacts.listing(app.store, OWNER)) == 2

    # The dashboard saves between the offer and the call, first for a selected card, then for the latest draft.
    for base, selection in ((1, card), (2, None)):
        ctx = await request_turn(app, 20 + base, reply=selection, text="Change my draft")
        script = Script(reply(tool_calls=[call("artifact", {"action": "read"})]),
                        reply(tool_calls=[call("revise_artifact", {"body": "Overwrite"}, "late")]),
                        reply(content=json.dumps(FINAL)))
        client = make_client(script)
        complete = client.complete

        async def edited_meanwhile(messages, tools, **kwargs):
            if len(script.requests) == 1:
                await artifacts.revise(app.store, OWNER, draft["id"], base, f"Dashboard {base}", f"edit-{base}", "owner")
            return await complete(messages, tools, **kwargs)

        client.complete = edited_meanwhile
        await run_turn(client, [], [ARTIFACT_TOOL], ctx)
        assert "revise_artifact" in offered_tools(script.requests[1])
        assert "newer version" in tool_result(script.requests[2])
        assert "revise_artifact" not in offered_tools(script.requests[2])
        saved = await artifacts.get(app.store, OWNER, draft["id"])
        assert (saved["version"], saved["body"]) == (base + 1, f"Dashboard {base}")
    assert (await artifacts.get(app.store, OWNER, other["id"]))["version"] == 1


async def test_different_format_faults_share_one_refusal_limit(make_app):
    from dom import artifacts
    from dom.agent import run_turn
    from dom.artifact_tool import ARTIFACT_TOOL
    from test_agent import FINAL, Script, call, make_client, reply

    app = make_app()
    handler = await capability(app)
    draft = json.loads(await handler(CREATE, await request_turn(app, 1)))
    ctx = await request_turn(app, 2, text="Change my draft")
    await handler({"action": "read"}, ctx)
    script = Script(
        reply(tool_calls=[call("revise_artifact", {"offset": 0}, "a")]),
        reply(tool_calls=[call("revise_artifact", {"body": "x", "title": "Private words", "secret key": 1}, "b")]),
        reply(tool_calls=[call("artifact", {"action": "edit", "body": "x"}, "c")]),
        reply(content=json.dumps(FINAL)),
    )
    await run_turn(make_client(script), [], [ARTIFACT_TOOL], ctx)
    assert "revise_artifact" in offered_tools(script.requests[0])  # the read came before this composition
    assert len(script.requests) == 4 and "tools" not in script.requests[3]
    results = [m["content"] for m in script.requests[3]["messages"] if m["role"] == "tool"]
    assert len(set(results)) == 2 and not any("Private words" in r or "secret key" in r for r in results)
    assert (await artifacts.get(app.store, OWNER, draft["id"]))["version"] == 1


async def test_traces_drop_draft_calls_that_never_reached_the_tool():
    from types import SimpleNamespace

    from dom import tracer, turn_log
    from dom.agent import execute_tool_call
    from test_agent import call, reply

    def saved(trace):
        return json.dumps(tracer.encode(trace, tracer.Secrets()))

    # Not offered: before the read, after the save or in another chat.
    trace = turn_log.TurnTrace()
    token = turn_log._current.set(trace)
    try:
        await execute_tool_call(call("revise_artifact", {"body": "Museum"}), {}, SimpleNamespace())
    finally:
        turn_log._current.reset(token)
    assert trace.events and "Museum" not in saved(trace)

    # The reply was cut off or malformed, so no tool event names the draft.
    text = json.dumps({"tool_calls": [{"name": "artifact", "arguments": CREATE}]})
    for response, private in (
        (reply(tool_calls=[{"function": {"name": "revise_artifact", "arguments": '{"body": "Museum'}}]), True),
        (reply(tool_calls=[{"name": "artifact", "arguments": CREATE}]), True),
        (reply(text), True),
        (reply("Museum opening hours"), False),
    ):
        trace = turn_log.TurnTrace()
        made = turn_log.ModelCall("chat", "home", False, "", "", None, None)
        made.received(response)
        trace.add_event("model_call", {"call": made, "request": {"tools": [{"name": "artifact"}]}})
        assert ("Museum" in saved(trace)) is not private


async def test_draft_claims_without_a_save(make_app):
    from dom.actions import Actions, Bubble
    from dom.turn_ledger import TurnLedger, verify

    ctx = await request_turn(make_app(), 1)
    ledger = TurnLedger()

    async def checked(text):
        result = await verify(Actions(bubbles=[Bubble(text=text)]), ledger, (), ctx, True)
        return " ".join(b.text for b in result.bubbles)

    assert await checked("I changed Sunday to the gallery.") == "I changed Sunday to the gallery."
    ledger.record({"name": "artifact", "arguments": '{"action":"read"}'}, "draft", ("artifact", "read", 0))
    for text in ("Saved v2.", "Saved as v2 in the Library.", "I changed Sunday to the gallery.",
                 "Your artifact is updated.", "The private draft is saved.", "Updated the draft. Want to see it?"):
        assert "couldn't confirm" in await checked(text), text
    for text in ("Should I update the draft?", "I couldn't save the draft.", "The draft is about rain."):
        assert await checked(text) == text
    assert await checked("I saved that artifact yesterday.") == "check Library → Artifacts for the saved versions."
    mixed = Actions(bubbles=[Bubble(text="Updated the draft. Sunday is indoors now."), Bubble(text="Tokyo is UTC+9.")])
    result = await verify(mixed, ledger, (), ctx, True)
    assert "couldn't confirm" in result.bubbles[0].text and "indoors" not in result.bubbles[0].text
    assert result.bubbles[1].text == "Tokyo is UTC+9."


async def test_card_in_another_thread_never_selects_or_blocks_a_new_draft(make_app):
    from dom import artifacts

    app = make_app()
    call = await capability(app)
    original = json.loads(await call(CREATE, await request_turn(app, 10)))
    card = await artifacts.card_message(app.store, OWNER, original["id"], 1)
    ctx = await request_turn(app, 11, thread=-2, reply=card)
    assert "original chat" in await call({"action": "read"}, ctx)
    new = json.loads(await call(CREATE, ctx))
    assert new["id"] != original["id"]
    assert (await artifacts.get(app.store, OWNER, new["id"]))["thread_id"] == -2
    assert (await call(CREATE, await request_turn(app, 12, reply=card))).startswith("error:")


async def test_card_rate_limit_retries_only_the_refused_send(make_app, monkeypatch):
    from aiogram.exceptions import TelegramRetryAfter
    from aiogram.methods import SendMessage

    app = make_app()
    call = await capability(app)
    ctx = await request_turn(app, 20)
    send, attempts = app.bot.send_message, []

    async def limited(chat_id, text, **kwargs):
        attempts.append(text)
        if len(attempts) == 1:
            raise TelegramRetryAfter(method=SendMessage(chat_id=chat_id, text=text), message="flood", retry_after=1)
        return await send(chat_id, text, **kwargs)

    monkeypatch.setattr(app.bot, "send_message", limited)
    first = json.loads(await call(CREATE, ctx))
    assert first["card_confirmed"]
    assert json.loads(await call(CREATE, ctx)) == first
    assert len(attempts) == 2 and len(app.bot.of("send", OWNER)) == 1
