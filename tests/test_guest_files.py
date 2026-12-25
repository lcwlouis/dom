"""The screenshots a guest desktop task sent to its chat are kept for the owner, apart from the workspace."""

import asyncio
import os
import re
import struct
import time
import zlib
from datetime import timedelta
from types import SimpleNamespace

import pytest

from dom.actions import SendFile
from dom.deletion import deleted_root
from dom.desktop import guest_files
from dom.desktop.guest_files import GuestFileError, PNG
from dom.workspace import ensure_workspace
from tghelpers import GROUP, OWNER, png, ref

SHOT = png()
TOKEN, OTHER = "0123456789abcdef", "fedcba9876543210"


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):
    """The store sits beside DOM_HOME, and every make_app home shares one parent: give each test a folder of its own."""
    monkeypatch.setattr(guest_files, "FOLDER", f"guest-desktop-{tmp_path.name}")


@pytest.fixture
def home(tmp_path):
    folder = tmp_path / "home"
    folder.mkdir()
    return folder


def chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data))


def claimed(width: int, height: int) -> bytes:
    """A PNG whose header claims a size its data cannot back: the cheap way to ask a decoder for gigabytes."""
    header = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    return PNG + chunk(b"IHDR", header) + chunk(b"IDAT", zlib.compress(b"\x00" * 30)) + chunk(b"IEND", b"")


# ---- the store ------------------------------------------------------------------------------------------------------


def test_screenshots_are_kept_beside_the_home_never_in_the_workspace(home):
    ensure_workspace(home)
    kept = guest_files.save(home, TOKEN, [SendFile("front page.png", SHOT), SendFile("map.png", SHOT)], keep_days=14)
    assert kept == ["1-front_page.png", "2-map.png"]
    folder = guest_files.root(home) / TOKEN
    assert sorted(path.name for path in folder.iterdir()) == kept
    assert guest_files.read(home, TOKEN, "2-map.png", keep_days=14) == SHOT
    assert not list((home / "workspace").rglob("*.png"))  # nothing of it is in the owner's workspace
    assert (folder.stat().st_mode & 0o777, (folder / kept[0]).stat().st_mode & 0o777) == (0o700, 0o600)
    assert [(token, [f["name"] for f in files]) for token, files in guest_files.tasks(home).items()] == [(TOKEN, kept)]


def test_sibling_homes_never_share_screenshots(tmp_path):
    first, second = tmp_path / "dom-a", tmp_path / "dom-b"
    first.mkdir(), second.mkdir()
    guest_files.save(first, TOKEN, [SendFile("a.png", SHOT)], keep_days=14)
    assert guest_files.root(first) != guest_files.root(second)
    assert guest_files.tasks(second) == {}
    with pytest.raises(GuestFileError):
        guest_files.read(second, TOKEN, "1-a.png", keep_days=14)
    assert guest_files.prune(second, 0) == 0  # one instance's sweep never touches another's pictures
    assert list(guest_files.tasks(first)) == [TOKEN]


@pytest.mark.parametrize("token", ["", "7", "task-7", "../x", "0123456789ABCDEF", "0123456789abcde", "0123456789abcdef0", None, 7])
def test_only_a_token_the_store_made_names_a_task(home, token):
    saves = lambda: guest_files.save(home, token, [SendFile("a.png", SHOT)], keep_days=5)  # noqa: E731
    for call in (saves, lambda: guest_files.read(home, token, "1-a.png", keep_days=5), lambda: guest_files.delete(home, token)):
        with pytest.raises(GuestFileError):
            call()
    assert guest_files.tasks(home) == {}


def test_zero_days_keeps_none(home):
    assert guest_files.save(home, TOKEN, [SendFile("a.png", SHOT)], keep_days=0) == []
    assert guest_files.tasks(home) == {} and not (home.parent / guest_files.FOLDER).exists()


def test_a_sweep_over_the_total_drops_the_oldest_task_and_counts_each_picture_once(home):
    guest_files.save(home, TOKEN, [SendFile("old.png", SHOT), SendFile("a.png", SHOT), SendFile("b.png", SHOT)], keep_days=5)
    guest_files.save(home, OTHER, [SendFile("new.png", SHOT)], keep_days=5)
    stale = time.time() - 10 * 86400
    os.utime(guest_files.root(home) / TOKEN / "1-old.png", (stale, stale))
    for name in ("2-a.png", "3-b.png"):
        earlier = time.time() - 3600
        os.utime(guest_files.root(home) / TOKEN / name, (earlier, earlier))
    assert guest_files.prune(home, 5, max_total=len(SHOT)) == 3  # one past its time, two over the total
    assert list(guest_files.tasks(home)) == [OTHER]


# ---- only a real picture is kept --------------------------------------------------------------------------------------


@pytest.mark.parametrize("data", [
    b"not a picture",
    PNG + b"fake-screenshot",  # the signature alone is not a picture
    PNG,
    SHOT[: len(SHOT) // 2],  # cut off
    SHOT[:40] + bytes(b ^ 0xFF for b in SHOT[40:60]) + SHOT[60:],  # damaged inside
    claimed(100_000, 100_000),  # a header that asks for 10 billion pixels
    claimed(20_000, 1),  # too wide
    claimed(0, 5),
    PNG + b"x" * guest_files.MAX_FILE_BYTES,
])
def test_a_file_that_is_not_a_decodable_png_of_a_sane_size_is_never_kept(home, data):
    assert not guest_files.valid_png(data)
    assert guest_files.save(home, TOKEN, [SendFile("a.png", data)], keep_days=5) == []
    assert guest_files.tasks(home) == {} and not (home.parent / guest_files.FOLDER).exists()


def test_a_real_png_is_valid_and_a_bad_one_beside_it_does_not_stop_it(home):
    assert guest_files.valid_png(SHOT) and guest_files.valid_png(png(1280, 800))
    kept = guest_files.save(home, TOKEN, [SendFile("bad.png", PNG + b"junk"), SendFile("good.png", SHOT)], keep_days=5)
    assert kept == ["2-good.png"]


@pytest.mark.parametrize("name", ["../x.png", "task-1/a.png", "a.txt", ".hidden.png", "a/../../b.png", "", "a" * 200 + ".png"])
def test_a_name_that_is_not_a_picture_the_store_wrote_is_never_read_or_deleted(home, name):
    guest_files.save(home, TOKEN, [SendFile("a.png", SHOT)], keep_days=5)
    (home.parent / "outside.png").write_bytes(SHOT)
    with pytest.raises(GuestFileError):
        guest_files.read(home, TOKEN, name, keep_days=5)
    with pytest.raises(GuestFileError):
        guest_files.delete(home, TOKEN, name)
    assert (home.parent / "outside.png").exists()


# ---- links are never followed ---------------------------------------------------------------------------------------


def linked_task(home, target):
    """A task folder that is really a link to `target`, which holds a picture named as the store names them."""
    target.mkdir(exist_ok=True)
    (target / "1-a.png").write_bytes(SHOT)
    guest_files.save(home, OTHER, [SendFile("seed.png", SHOT)], keep_days=5)  # makes the folder that holds the tasks
    (guest_files.root(home) / TOKEN).symlink_to(target, target_is_directory=True)


@pytest.mark.parametrize("target", ["workspace", "elsewhere"])
def test_a_task_folder_that_is_a_link_cannot_be_read_written_listed_or_deleted_through(home, tmp_path, target):
    ensure_workspace(home)
    where = home / "workspace" if target == "workspace" else tmp_path / "elsewhere"
    linked_task(home, where)
    before = sorted(os.listdir(where))
    with pytest.raises(GuestFileError):
        guest_files.read(home, TOKEN, "1-a.png", keep_days=5)
    with pytest.raises(GuestFileError):
        guest_files.delete(home, TOKEN, "1-a.png")
    with pytest.raises(GuestFileError):
        guest_files.delete(home, TOKEN)
    with pytest.raises(GuestFileError):
        guest_files.save(home, TOKEN, [SendFile("new.png", SHOT)], keep_days=5)
    assert TOKEN not in guest_files.tasks(home)
    assert guest_files.prune(home, 0) == 1  # the real task goes; the link and what it leads to stay
    assert guest_files.retire(home, TOKEN) is False
    assert sorted(os.listdir(where)) == before and "1-a.png" in before and (where / "1-a.png").read_bytes() == SHOT


def test_a_link_in_place_of_the_whole_store_is_refused(home, tmp_path):
    (tmp_path / "elsewhere").mkdir()
    store = home.parent / guest_files.FOLDER
    store.symlink_to(tmp_path / "elsewhere", target_is_directory=True)
    with pytest.raises(GuestFileError):
        guest_files.save(home, TOKEN, [SendFile("a.png", SHOT)], keep_days=5)
    assert os.listdir(tmp_path / "elsewhere") == []
    assert guest_files.tasks(home) == {}
    with pytest.raises(GuestFileError):
        guest_files.read(home, TOKEN, "1-a.png", keep_days=5)


def test_a_link_in_the_folder_is_never_followed(home):
    guest_files.save(home, TOKEN, [SendFile("a.png", SHOT)], keep_days=5)
    secret = home.parent / "secret.png"
    secret.write_bytes(PNG + b"owner-private")
    os.symlink(secret, guest_files.root(home) / TOKEN / "9-link.png")
    with pytest.raises(GuestFileError):
        guest_files.read(home, TOKEN, "9-link.png", keep_days=5)
    with pytest.raises(GuestFileError):
        guest_files.delete(home, TOKEN, "9-link.png")
    assert [f["name"] for f in guest_files.tasks(home)[TOKEN]] == ["1-a.png"]  # the link is not even listed
    assert secret.exists()


def test_delete_one_picture_then_the_task_and_an_empty_task_disappears(home):
    guest_files.save(home, TOKEN, [SendFile("a.png", SHOT), SendFile("b.png", SHOT)], keep_days=5)
    assert guest_files.delete(home, TOKEN, "1-a.png") == 1
    assert [f["name"] for f in guest_files.tasks(home)[TOKEN]] == ["2-b.png"]
    assert guest_files.delete(home, TOKEN, "2-b.png") == 1
    assert guest_files.tasks(home) == {} and not (guest_files.root(home) / TOKEN).exists()
    guest_files.save(home, OTHER, [SendFile("a.png", SHOT), SendFile("b.png", SHOT)], keep_days=5)
    assert guest_files.delete(home, OTHER) == 2 and guest_files.tasks(home) == {}
    with pytest.raises(GuestFileError):
        guest_files.delete(home, OTHER)


# ---- time ---------------------------------------------------------------------------------------------------------


def age(home, token, days, name="1-old.png", now=None):
    old = (time.time() if now is None else now) - days * 86400
    os.utime(guest_files.root(home) / token / name, (old, old))


def test_pictures_expire_after_the_retention_and_the_oldest_tasks_go_when_over_the_cap(home):
    guest_files.save(home, TOKEN, [SendFile("old.png", SHOT)], keep_days=3)
    age(home, TOKEN, 4)
    guest_files.save(home, OTHER, [SendFile("new.png", SHOT)], keep_days=3)  # saving prunes
    assert list(guest_files.tasks(home)) == [OTHER]
    big = png(300, 300)
    tokens = ["a" * 16, "b" * 16, "c" * 16]
    for token in tokens:
        guest_files.save(home, token, [SendFile("p.png", big)], keep_days=30, max_total=2 * len(big) + len(SHOT) + 10)
        time.sleep(0.01)
    assert list(guest_files.tasks(home)) == [tokens[2], tokens[1]]  # the oldest went to stay under the cap


def test_an_expired_picture_cannot_be_read_even_before_a_sweep_removes_it(home):
    guest_files.save(home, TOKEN, [SendFile("old.png", SHOT)], keep_days=3)
    age(home, TOKEN, 4)
    with pytest.raises(GuestFileError):
        guest_files.read(home, TOKEN, "1-old.png", keep_days=3)
    assert guest_files.read(home, TOKEN, "1-old.png", keep_days=5) == SHOT  # inside a longer retention it is still there
    with pytest.raises(GuestFileError):
        guest_files.read(home, TOKEN, "1-old.png", keep_days=0)  # nothing is kept at zero days


def test_a_task_deleted_from_the_work_page_is_set_aside_not_listed_and_expires_on_the_guest_schedule(home):
    guest_files.save(home, TOKEN, [SendFile("a.png", SHOT)], keep_days=3)
    assert guest_files.retire(home, TOKEN) is True
    assert guest_files.tasks(home) == {}
    aside = guest_files.root(home) / guest_files.ASIDE / TOKEN
    assert [path.name for path in aside.iterdir()] == ["1-a.png"]
    with pytest.raises(GuestFileError):
        guest_files.read(home, TOKEN, "1-a.png", keep_days=3)  # gone from every view
    assert guest_files.retire(home, TOKEN) is False  # nothing left to set aside
    assert guest_files.prune(home, 3) == 0 and aside.exists()  # inside the retention it waits
    age(home, f"{guest_files.ASIDE}/{TOKEN}", 4, "1-a.png")
    assert guest_files.prune(home, 3) == 1
    assert not aside.exists()


async def test_a_periodic_sweep_drops_what_expired_without_a_save_or_a_listing(make_app):
    app = make_app()
    keep = app.config.desktop.guest.keep_artifacts_days
    guest_files.save(app.home.root, TOKEN, [SendFile("old.png", SHOT)], keep_days=keep)
    age(app.home.root, TOKEN, keep + 1)
    await app.guest_desktop.prune_artifacts()
    assert guest_files.tasks(app.home.root) == {}


# ---- the worker keeps what it sent; the dashboard shows it --------------------------------------------------------


async def sent_task(make_app, *, photo=None, shots=("frontpage",), hook=None):
    """Run a guest task that takes screenshots, with a bot whose photos go to `photo`."""
    from test_guest_desktop import SAY, approve, call, finished, guest_app, settled

    replies = [call("browse", url="https://garden.example.org/")]
    replies += [call("save_screenshot", name=name) for name in shots]
    replies += [call("finish", result="Here it is.", files=[f"/home/gem/outbox/guest-{name}.png" for name in shots]), SAY]
    app = guest_app(make_app, *replies, allow_screenshots=True)
    photos = []

    async def send_photo(chat_id, picture, **kwargs):
        if photo is not None:
            await photo(app, photos)
        photos.append(picture.filename)
        return SimpleNamespace(message_id=999)

    app.bot.send_photo = send_photo
    kept, keep = asyncio.Event(), app.guest_desktop._keep

    async def watched_keep(*args, **kwargs):  # the task is over for the owner's view once this has run
        try:
            await keep(*args, **kwargs)
        finally:
            kept.set()

    app.guest_desktop._keep = watched_keep
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest("show the front page", GROUP, "Book club", "Sam")
    if hook is not None:
        await hook(app, task_id)
    await finished(app, task_id)
    await settled(app)
    async with asyncio.timeout(3):
        await kept.wait()
    return app, task_id, photos


async def test_a_finished_guest_task_keeps_the_screenshots_it_sent_under_the_token_of_its_row(make_app):
    app, task_id, photos = await sent_task(make_app)
    row = await app.store.get_desktop_task(OWNER, task_id)
    assert photos == ["screenshot.png"] and re.fullmatch(r"[0-9a-f]{16}", row["artifact_token"])
    saved = guest_files.tasks(app.home.root)
    assert list(saved) == [row["artifact_token"]] and [f["name"] for f in saved[row["artifact_token"]]] == ["1-guest-frontpage.png"]


async def test_every_task_gets_its_own_token_and_an_owner_task_gets_none(make_app):
    app = make_app()
    first = await app.store.enqueue_desktop_task(OWNER, "one", "guest", guest=(GROUP, "Book club", "Sam"))
    await app.store.update_desktop_task(first, OWNER, ("queued",), "done", result="ok")
    second = await app.store.enqueue_desktop_task(OWNER, "two", "guest", guest=(GROUP, "Book club", "Sam"))
    own = await app.store.get_desktop_task(OWNER, first), await app.store.get_desktop_task(OWNER, second)
    assert own[0]["artifact_token"] != own[1]["artifact_token"] and all(row["artifact_token"] for row in own)
    await app.store.update_desktop_task(second, OWNER, ("queued",), "done", result="ok")
    mine = await app.store.enqueue_desktop_task(OWNER, "my own", "default")
    assert (await app.store.get_desktop_task(OWNER, mine))["artifact_token"] is None
    assert (await app.store.desktop_task_by_token(OWNER, own[1]["artifact_token"]))["id"] == second
    assert await app.store.desktop_task_by_token(OWNER, "0" * 16) is None


async def test_a_screenshot_the_chat_never_received_is_never_listed_as_sent(make_app):
    async def refuse(app, photos):
        raise RuntimeError("telegram said no")

    app, task_id, photos = await sent_task(make_app, photo=refuse)
    assert photos == [] and guest_files.tasks(app.home.root) == {}


async def test_only_the_screenshots_that_were_sent_are_kept(make_app):
    async def second_fails(app, photos):
        if photos:
            raise RuntimeError("telegram said no")

    app, task_id, photos = await sent_task(make_app, photo=second_fails, shots=("front", "map"))
    assert len(photos) == 1
    row = await app.store.get_desktop_task(OWNER, task_id)
    assert [f["name"] for f in guest_files.tasks(app.home.root)[row["artifact_token"]]] == ["1-guest-front.png"]


async def test_a_failed_save_never_loses_the_answer(make_app, monkeypatch):
    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(guest_files, "save", broken)
    app, task_id, photos = await sent_task(make_app)
    assert photos == ["screenshot.png"]  # the chat got its picture and its answer
    assert any("It opens at 9" in call[2] for call in app.bot.of("send", GROUP))


async def test_a_task_the_owner_deletes_while_it_is_still_being_told_leaves_no_folder_behind(make_app):
    from dom.telegram import owner

    async def delete_while_sending(app, photos):
        row = next(r for r in await app.store.desktop_tasks(OWNER) if r["guest_chat_id"] is not None)
        ok, message = await owner.delete_desktop_task(app, row["id"], row["created_at"])
        assert ok, message

    app, task_id, photos = await sent_task(make_app, photo=delete_while_sending)
    assert photos == ["screenshot.png"]
    assert guest_files.tasks(app.home.root) == {}
    root = guest_files.root(app.home.root)
    assert not root.exists() or [path.name for path in root.iterdir() if path.name != guest_files.ASIDE] == []


async def test_deleting_a_task_waits_for_its_screenshots_to_finish_saving_and_then_sets_them_aside(make_app, monkeypatch):
    from test_guest_desktop import SAY, approve, call, finished, guest_app

    from dom.telegram import owner

    real, saving, release = guest_files.save, asyncio.Event(), asyncio.Event()
    loop = asyncio.get_running_loop()

    def slow(*args, **kwargs):
        loop.call_soon_threadsafe(saving.set)
        asyncio.run_coroutine_threadsafe(release.wait(), loop).result()
        return real(*args, **kwargs)

    monkeypatch.setattr(guest_files, "save", slow)
    app = guest_app(
        make_app, call("browse", url="https://garden.example.org/"), call("save_screenshot", name="front"),
        call("finish", result="Here it is.", files=["/home/gem/outbox/guest-front.png"]), SAY, allow_screenshots=True,
    )

    async def send_photo(chat_id, picture, **kwargs):
        return SimpleNamespace(message_id=1)

    app.bot.send_photo = send_photo
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest("show the front page", GROUP, "Book club", "Sam")
    row = await finished(app, task_id)
    async with asyncio.timeout(3):
        await saving.wait()
        deleting = asyncio.create_task(owner.delete_desktop_task(app, task_id, row["created_at"]))
        await asyncio.sleep(0.05)
        assert not deleting.done()  # it waits its turn while the pictures are being written
        release.set()
        ok, message = await deleting
    assert ok, message
    await asyncio.sleep(0.05)
    assert guest_files.tasks(app.home.root) == {}  # nothing is left in the list
    aside = guest_files.root(app.home.root) / guest_files.ASIDE
    assert [path.name for path in aside.iterdir()] == [row["artifact_token"]]


async def test_deleting_a_guest_task_keeps_its_screenshots_out_of_the_backup_tree_and_on_the_guest_schedule(make_app):
    from dom.telegram import owner

    app = make_app()
    task_id = await app.store.enqueue_desktop_task(OWNER, "show the front page", "guest", guest=(GROUP, "Book club", "Sam"))
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "done", result="ok")
    row = await app.store.get_desktop_task(OWNER, task_id)
    token = row["artifact_token"]
    guest_files.save(app.home.root, token, [SendFile("front.png", SHOT)], keep_days=14)
    ok, message = await owner.delete_desktop_task(app, task_id, row["created_at"])
    assert ok, message
    assert guest_files.tasks(app.home.root) == {}
    archives = list(deleted_root(app.home.root).glob("*-desktop_task-*"))
    assert archives and not [path for folder in archives for path in folder.rglob("*.png")]  # nothing outlives the guest retention
    aside = guest_files.root(app.home.root) / guest_files.ASIDE / token
    assert [path.name for path in aside.iterdir()] == ["1-front.png"]
    age(app.home.root, f"{guest_files.ASIDE}/{token}", 15, "1-front.png")
    await app.guest_desktop.prune_artifacts()  # the periodic sweep, at the instance's own retention
    assert not aside.exists()


async def test_a_task_whose_database_row_could_not_be_deleted_keeps_its_screenshots_listed(make_app, monkeypatch):
    from dom.telegram import owner

    app = make_app()
    task_id = await app.store.enqueue_desktop_task(OWNER, "x", "guest", guest=(GROUP, "Book club", "Sam"))
    await app.store.update_desktop_task(task_id, OWNER, ("queued",), "done", result="ok")
    row = await app.store.get_desktop_task(OWNER, task_id)
    guest_files.save(app.home.root, row["artifact_token"], [SendFile("front.png", SHOT)], keep_days=14)
    ok, _ = await owner.delete_desktop_task(app, task_id, "not the stamp")
    assert not ok and list(guest_files.tasks(app.home.root)) == [row["artifact_token"]]


async def test_a_task_that_sent_nothing_keeps_nothing(make_app):
    from test_guest_desktop import SAY, approve, call, finished, guest_app

    app = guest_app(make_app, call("finish", result="Opens at 9."), SAY)
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest("opening hours", GROUP, "Book club", "Sam")
    await finished(app, task_id)
    assert guest_files.tasks(app.home.root) == {}


async def test_the_dashboard_lists_serves_and_deletes_guest_screenshots_apart_from_the_workspace(make_app, browser):
    app = make_app()
    ensure_workspace(app.home.root)
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book club")
    task_id = await app.store.enqueue_desktop_task(OWNER, "show the front page", "guest", guest=(GROUP, "Book club", "Sam"))
    token = (await app.store.get_desktop_task(OWNER, task_id))["artifact_token"]
    guest_files.save(app.home.root, token, [SendFile("front.png", SHOT)], keep_days=14)
    guest_files.save(app.home.root, OTHER, [SendFile("orphan.png", SHOT)], keep_days=14)  # a task whose row is gone
    async with browser(app) as client:
        origin = {"Origin": str(client.base_url).rstrip("/")}
        listing = (await client.get("/api/guest-files/list")).json()
        by_token = {item["token"]: item for item in listing["tasks"]}
        assert listing["keep_days"] == 14 and listing["bytes"] == 2 * len(SHOT)
        assert (by_token[token]["task"], by_token[token]["chat"], by_token[token]["asker"], by_token[token]["brief"]) == (
            ref(app, "d", task_id), "Book club", "Sam", "show the front page",
        )
        assert by_token[token]["files"] == [{"name": "1-front.png", "size": len(SHOT)}]
        assert by_token[OTHER]["task"] is None and by_token[OTHER]["chat"] is None and by_token[OTHER]["files"][0]["name"] == "1-orphan.png"
        picture = await client.get("/api/guest-files/raw", params={"token": token, "name": "1-front.png"})
        assert (picture.status_code, picture.headers["content-type"], picture.headers["content-disposition"], picture.content) == (
            200, "image/png", "inline", SHOT,
        )
        download = await client.get("/api/guest-files/raw", params={"token": token, "name": "1-front.png", "download": "true"})
        assert download.headers["content-type"] == "application/octet-stream" and "attachment" in download.headers["content-disposition"]
        named = await client.get("/api/guest-files/raw/1-front.png", params={"token": token, "name": "1-front.png", "download": "true"})
        assert (named.status_code, named.headers["content-disposition"]) == (200, download.headers["content-disposition"])
        assert (await client.get("/api/guest-files/raw", params={"token": token, "name": "../x.png"})).status_code in (404, 422)
        assert (await client.get("/api/guest-files/raw", params={"token": str(task_id), "name": "1-front.png"})).status_code in (404, 422)
        # The workspace's own API cannot reach these pictures, and the pictures' API cannot reach the workspace.
        assert (await client.get("/api/files/raw", params={"path": f"../guest-desktop/{token}/1-front.png"})).status_code in (404, 422)
        assert (await client.post("/api/guest-files/delete", json={"token": token})).status_code == 403  # needs a same-origin Origin
        gone = await client.post("/api/guest-files/delete", json={"token": token, "name": "1-front.png"}, headers=origin)
        assert gone.json()["message"] == "Deleted the screenshot 1-front.png."
        assert (await client.post("/api/guest-files/delete", json={"token": OTHER}, headers=origin)).json()["message"].startswith("Deleted the 1 screenshot")
        assert (await client.post("/api/guest-files/delete", json={"token": OTHER}, headers=origin)).status_code == 404
        assert (await client.get("/api/guest-files/list")).json()["tasks"] == []


async def test_an_expired_picture_is_refused_by_the_dashboard_before_any_sweep(make_app, browser):
    app = make_app()
    guest_files.save(app.home.root, TOKEN, [SendFile("old.png", SHOT)], keep_days=14)
    age(app.home.root, TOKEN, 15, now=app.dispatch.now().timestamp())  # the dashboard ages pictures on Dom's clock
    async with browser(app) as client:
        refused = await client.get("/api/guest-files/raw", params={"token": TOKEN, "name": "1-old.png"})
        assert refused.status_code == 404


async def test_the_dashboard_ages_guest_screenshots_on_dom_s_clock_not_the_machine_s(make_app, browser):
    # The screenshot preview pins Dom's clock to a fixed day and dates its pictures from it: they must stay listed and
    # served while that clock says they are fresh, however far the real date has moved on.
    app = make_app()
    await app.store.set_chat_auth_status(GROUP, "approved", title="Book club")
    guest_files.save(app.home.root, TOKEN, [SendFile("front.png", SHOT)], keep_days=14)
    taken = (app.dispatch.now() - timedelta(hours=5)).timestamp()
    assert taken < time.time() - 30 * 86400  # Dom's clock is far behind the real one
    for path in (guest_files.root(app.home.root) / TOKEN).iterdir():
        os.utime(path, (taken, taken))
    async with browser(app) as client:
        assert [item["token"] for item in (await client.get("/api/guest-files/list")).json()["tasks"]] == [TOKEN]
        assert (await client.get("/api/guest-files/raw", params={"token": TOKEN, "name": "1-front.png"})).content == SHOT
        # Fourteen days on by Dom's clock, they are past their time.
        app.dispatch.now.advance(days=14)
        assert (await client.get("/api/guest-files/raw", params={"token": TOKEN, "name": "1-front.png"})).status_code == 404
        assert (await client.get("/api/guest-files/list")).json()["tasks"] == []
