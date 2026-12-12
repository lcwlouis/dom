"""The owner queue counts each decision once, separately from undo-window sends."""
from datetime import timedelta
from unittest.mock import AsyncMock

from dom.store.store import UNDO_SENT_SOURCE
from dom.web import owner_queue
from test_cross_chat import process_ready
from test_cross_chat_undo import client, draft, ready  # noqa: F401  (client is a fixture)
from tghelpers import FRIEND


async def test_queue_projections_expiry_filters_and_settlement(make_app, browser, client, monkeypatch):
    app = await ready(make_app, client)
    await app.memory_import.run("chatgpt", "- Likes tea\n- Likes books\n- Likes walks")
    await app.store.set_chat_auth_status(FRIEND, "pending_approval", title="A friend")
    await draft(app, text="A private message")
    await process_ready(app)
    now = app.dispatch.now()
    desktop = await app.store.create_desktop_permission_request(
        action="download", site="example.org", detail="private detail", token_hash="desktop", created_at=now.isoformat(),
    )
    secret = await app.store.create_secret_request(
        label="Private credential", reason="private reason", target="env", target_key="KEY", token_hash="secret",
        created_at=now.isoformat(), expires_at=(now + timedelta(minutes=1)).isoformat(),
    )
    async with browser(app) as web:
        statements = []
        app.store._conn.set_trace_callback(statements.append)
        shell = (await web.get('/api/shell')).json()
        app.store._conn.set_trace_callback(None)
        # Query-count note: the whole shell answer is about ten SQL statements (queue reads, presence, status).
        assert len(statements) <= 15, len(statements)  # 10 when measured
        assert shell['status']['line'] == '6 things need you, 1 sending by itself'
        queue = shell['queue']
        assert (queue['count'], queue['decisions'], queue['automatic_sends']) == (7, 6, 1)
        home = (await web.get('/api/home')).json()['waiting']
        waiting = (await web.get('/api/waiting')).json()
        assert [(view['count'], view['decisions'], view['automatic_sends']) for view in (home, waiting)] == [(7, 6, 1)] * 2
        assert all(item['target']['type'] in ('queue', 'proposal') for item in home['items'])
        assert home['imminent_send'] is True and home['items'][0]['label'] == 'Permission: Download files from desktop'
        assert len(home['items']) == 3 and home['items'][2]['label'] == 'Memory imported from ChatGPT'
        assert (home['items'][2]['units'], home['items'][2]['detail']) == (3, '3 facts')
        assert all(item['mode'] == 'requires_decision' for item in home['items'])
        send = (await owner_queue.read(app, 'cross_chat', summaries=True))['items'][0]
        assert send['mode'] == 'automatic_send' and send['label'] == 'Sending soon' and 'approv' not in str(send).lower()
        assert 'A private message' not in str(home)
        filtered = (await web.get('/api/waiting?kind=memory_fact&source=import:chatgpt')).json()
        assert (filtered['count'], filtered['decisions'], filtered['automatic_sends']) == (3, 3, 0)
        sends = await owner_queue.read(app, 'cross_chat', UNDO_SENT_SOURCE, summaries=True)
        assert (sends['count'], sends['decisions'], sends['automatic_sends']) == (1, 0, 1)
        assert sends['items'][0]['target']['type'] == 'pendingSend'
        # The shell must not invoke any detail rendering or settled-history read.
        monkeypatch.setattr(app.proposals, 'settled', AsyncMock(side_effect=AssertionError('history')))
        monkeypatch.setattr('dom.web.shared.inline_rows', lambda *a: (_ for _ in ()).throw(AssertionError('diff')))
        assert (await web.get('/api/shell')).json()['queue']['count'] == 7
        app.dispatch.now.advance(seconds=61)
        expired = await owner_queue.read(app)
        assert (expired['count'], expired['decisions'], expired['automatic_sends']) == (6, 5, 1)
        await app.store.decide_desktop_permission_request(desktop, 'denied', 'dashboard', app.dispatch.now().isoformat())
        await app.store.set_chat_auth_status(FRIEND, 'ignored')
        [send] = await app.store.pending_cross_chat_sends()
        await app.dispatch.cross_chat.cancel_send(send['id'])
        settled = await owner_queue.read(app)
        assert (settled['count'], settled['decisions'], settled['automatic_sends']) == (3, 3, 0)
        assert (await app.store.get_secret_request(secret))['status'] == 'expired'
