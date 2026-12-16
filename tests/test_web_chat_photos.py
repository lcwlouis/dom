"""Chat list portraits use the current dashboard and chat permissions."""

import asyncio
from io import BytesIO
from types import SimpleNamespace

import pytest
from PIL import Image

from tghelpers import FRIEND, GROUP, OWNER


@pytest.mark.parametrize("chat_id", [GROUP, FRIEND])
async def test_portrait_is_a_private_thumbnail_with_no_telegram_reference(make_app, browser, chat_id):
    app = make_app()
    await app.store.set_chat_auth_status(chat_id, "approved")
    calls = []
    path = f"/api/chats/photo?chat_id={chat_id}"

    async def get_chat(room):
        calls.append(room)
        return SimpleNamespace(photo=SimpleNamespace(small_file_id="small"))

    async def download(key):
        calls.append(key)
        source = BytesIO()
        Image.new("RGB", (160, 160), "teal").save(source, "JPEG", comment=b"do not retain")
        source.seek(0)
        return source

    app.bot.get_chat = get_chat
    app.bot.download = download
    async with browser(app) as client:
        assert (await client.get(path, headers={"Authorization": ""})).status_code == 403
        assert (await client.get(path, headers={"Sec-Fetch-Site": "cross-site"})).status_code == 403
        assert not calls
        one, two = await asyncio.gather(client.get(path), client.get(path))
        assert one.status_code == two.status_code == 200
        assert one.headers["cache-control"] == "no-store"
        assert one.headers["content-type"] == "image/jpeg" and one.content == two.content
        jpeg = one.content
        assert b"do not retain" not in jpeg
        with Image.open(BytesIO(jpeg)) as saved:
            assert saved.format == "JPEG" and saved.size == (96, 96)
        await app.store.set_chat_reachable(chat_id, False)
        assert (await client.get(path)).status_code == 404
        assert calls == [chat_id, "small"]


async def test_unknown_pending_hidden_and_owner_chats_never_request_photos(make_app, browser):
    app = make_app()
    await app.store.set_chat_auth_status(FRIEND, "pending_approval")
    await app.store.set_chat_auth_status(GROUP, "approved")
    await app.store.set_chat_reachable(GROUP, False)
    await app.store.hide_chat(GROUP)
    calls = []

    async def get_chat(room):
        calls.append(room)

    app.bot.get_chat = get_chat
    async with browser(app) as client:
        for chat_id in (OWNER, GROUP, FRIEND, 999):
            assert (await client.get(f"/api/chats/photo?chat_id={chat_id}")).status_code == 404
    assert not calls


@pytest.mark.parametrize("mode", ["missing", "unavailable", "invalid", "removed"])
async def test_portrait_fallback_and_approval_during_lookup(make_app, browser, mode):
    app = make_app()
    await app.store.set_chat_auth_status(FRIEND, "approved")
    path = f"/api/chats/photo?chat_id={FRIEND}"
    calls = []

    async def get_chat(room):
        calls.append(room)
        if mode == "unavailable":
            raise TimeoutError
        return SimpleNamespace(photo=None if mode == "missing" else SimpleNamespace(small_file_id="small"))

    async def download(key):
        if mode == "removed":
            await app.store.set_chat_reachable(FRIEND, False)
            photo = BytesIO()
            Image.new("RGB", (32, 32)).save(photo, "JPEG")
            photo.seek(0)
            return photo
        return BytesIO(b"not an image")

    app.bot.get_chat = get_chat
    app.bot.download = download
    async with browser(app) as client:
        for _ in range(2):
            result = await client.get(path)
            if mode == "removed":
                assert result.status_code == 404
            else:
                assert result.status_code == 204 and not result.content
    assert calls == [FRIEND]
