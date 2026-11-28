"""The screenshots a guest desktop task sent to its chat are kept for the owner, apart from the workspace."""

import os
import time

import pytest

from dom.actions import SendFile
from dom.desktop import guest_files
from dom.desktop.guest_files import GuestFileError, PNG
from dom.workspace import ensure_workspace
from tghelpers import GROUP, OWNER

SHOT = PNG + b"fake-screenshot"


@pytest.fixture(autouse=True)
def own_folder(tmp_path, monkeypatch):
    """The store sits beside DOM_HOME, and every make_app home shares one parent: give each test a folder of its own."""
    monkeypatch.setattr(guest_files, "FOLDER", f"guest-desktop-{tmp_path.name}")


@pytest.fixture
def home(tmp_path):
    folder = tmp_path / "home"
    folder.mkdir()
    return folder


def test_screenshots_are_kept_beside_the_home_never_in_the_workspace(home):
    ensure_workspace(home)
    kept = guest_files.save(home, 7, [SendFile("front page.png", SHOT), SendFile("map.png", SHOT)], keep_days=14)
    assert kept == ["1-front_page.png", "2-map.png"]
    folder = home.parent / guest_files.FOLDER / "task-7"
    assert sorted(path.name for path in folder.iterdir()) == kept
    assert guest_files.read(home, 7, "2-map.png") == SHOT
    assert not list((home / "workspace").rglob("*.png"))  # nothing of it is in the owner's workspace
    assert (folder.stat().st_mode & 0o777, (folder / kept[0]).stat().st_mode & 0o777) == (0o700, 0o600)
    assert [(task, [f["name"] for f in files]) for task, files in guest_files.tasks(home).items()] == [(7, kept)]


def test_only_real_pictures_of_a_sane_size_are_kept_and_zero_days_keeps_none(home):
    assert guest_files.save(home, 1, [SendFile("a.png", b"not a picture"), SendFile("b.png", PNG + b"x" * guest_files.MAX_FILE_BYTES)], keep_days=5) == []
    assert guest_files.tasks(home) == {}
    assert guest_files.save(home, 2, [SendFile("a.png", SHOT)], keep_days=0) == []
    assert guest_files.tasks(home) == {} and not (home.parent / guest_files.FOLDER).exists()


@pytest.mark.parametrize("name", ["../x.png", "task-1/a.png", "a.txt", ".hidden.png", "a/../../b.png", "", "a" * 200 + ".png"])
def test_a_name_that_is_not_a_picture_the_store_wrote_is_never_read_or_deleted(home, name):
    guest_files.save(home, 3, [SendFile("a.png", SHOT)], keep_days=5)
    (home.parent / "outside.png").write_bytes(SHOT)
    with pytest.raises(GuestFileError):
        guest_files.read(home, 3, name)
    with pytest.raises(GuestFileError):
        guest_files.delete(home, 3, name)
    assert (home.parent / "outside.png").exists()


def test_a_link_in_the_folder_is_never_followed(home):
    guest_files.save(home, 4, [SendFile("a.png", SHOT)], keep_days=5)
    secret = home.parent / "secret.png"
    secret.write_bytes(PNG + b"owner-private")
    folder = home.parent / guest_files.FOLDER / "task-4"
    os.symlink(secret, folder / "9-link.png")
    with pytest.raises(GuestFileError):
        guest_files.read(home, 4, "9-link.png")
    assert [f["name"] for f in guest_files.tasks(home)[4]] == ["1-a.png"]  # the link is not even listed
    (home.parent / guest_files.FOLDER / "task-5").symlink_to(home.parent)  # a task folder that leads out
    assert 5 not in guest_files.tasks(home)
    with pytest.raises(GuestFileError):
        guest_files.delete(home, 5)
    assert secret.exists()


def test_a_task_id_that_is_not_a_positive_number_is_refused(home):
    for task in (0, -1, True, "1"):
        with pytest.raises(GuestFileError):
            guest_files.read(home, task, "1-a.png")


def test_delete_one_picture_then_the_task_and_an_empty_task_disappears(home):
    guest_files.save(home, 6, [SendFile("a.png", SHOT), SendFile("b.png", SHOT)], keep_days=5)
    assert guest_files.delete(home, 6, "1-a.png") == 1
    assert [f["name"] for f in guest_files.tasks(home)[6]] == ["2-b.png"]
    assert guest_files.delete(home, 6, "2-b.png") == 1
    assert guest_files.tasks(home) == {} and not (home.parent / guest_files.FOLDER / "task-6").exists()
    guest_files.save(home, 8, [SendFile("a.png", SHOT), SendFile("b.png", SHOT)], keep_days=5)
    assert guest_files.delete(home, 8) == 2 and guest_files.tasks(home) == {}
    with pytest.raises(GuestFileError):
        guest_files.delete(home, 8)


def test_pictures_expire_after_the_retention_and_the_oldest_tasks_go_when_over_the_cap(home):
    guest_files.save(home, 1, [SendFile("old.png", SHOT)], keep_days=3)
    old = time.time() - 4 * 86400
    os.utime(home.parent / guest_files.FOLDER / "task-1" / "1-old.png", (old, old))
    guest_files.save(home, 2, [SendFile("new.png", SHOT)], keep_days=3)  # saving prunes
    assert list(guest_files.tasks(home)) == [2]
    big = PNG + b"x" * 1000
    for task in (3, 4, 5):
        guest_files.save(home, task, [SendFile("p.png", big)], keep_days=30, max_total=2500)
        time.sleep(0.01)
    assert list(guest_files.tasks(home)) == [5, 4]  # task 3, the oldest, went to stay under the cap


# ---- the worker keeps what it sent; the dashboard shows it --------------------------------------------------------


async def test_a_finished_guest_task_keeps_the_screenshots_it_sent_and_a_failed_save_never_loses_the_answer(make_app, monkeypatch):
    from types import SimpleNamespace

    from test_guest_desktop import SAY, approve, call, finished, guest_app, settled

    async def send_photo(chat_id, photo, **kwargs):
        return SimpleNamespace(message_id=999)

    app = guest_app(
        make_app, call("browse", url="https://garden.example.org/"), call("save_screenshot", name="frontpage"),
        call("finish", result="Here it is.", files=["/home/gem/outbox/guest-frontpage.png"]), SAY, allow_screenshots=True,
    )
    app.bot.send_photo = send_photo
    await approve(app)
    task_id = await app.desktop_worker.enqueue_guest("show the front page", GROUP, "Book club", "Sam")
    await finished(app, task_id)
    await settled(app)
    saved = guest_files.tasks(app.home.root)
    assert list(saved) == [task_id] and [f["name"] for f in saved[task_id]] == ["1-guest-frontpage.png"]

    def broken(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(guest_files, "save", broken)
    again = guest_app(
        make_app, call("browse", url="https://garden.example.org/"), call("save_screenshot", name="frontpage"),
        call("finish", result="Here it is.", files=["/home/gem/outbox/guest-frontpage.png"]), SAY, allow_screenshots=True,
    )
    again.bot.send_photo = send_photo
    await approve(again)
    second = await again.desktop_worker.enqueue_guest("show it again", GROUP, "Book club", "Sam")
    await finished(again, second)
    assert await settled(again)  # the chat still got its answer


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
    guest_files.save(app.home.root, task_id, [SendFile("front.png", SHOT)], keep_days=14)
    guest_files.save(app.home.root, 99, [SendFile("orphan.png", SHOT)], keep_days=14)  # a task whose row is gone
    origin = {"Origin": ""}
    async with browser(app) as client:
        origin["Origin"] = str(client.base_url).rstrip("/")
        listing = (await client.get("/api/guest-files/list")).json()
        by_task = {item["task"]: item for item in listing["tasks"]}
        assert listing["keep_days"] == 14 and listing["bytes"] == 2 * len(SHOT)
        assert (by_task[task_id]["chat"], by_task[task_id]["asker"], by_task[task_id]["brief"]) == ("Book club", "Sam", "show the front page")
        assert by_task[task_id]["files"] == [{"name": "1-front.png", "size": len(SHOT)}]
        assert by_task[99]["chat"] is None and by_task[99]["files"][0]["name"] == "1-orphan.png"
        picture = await client.get("/api/guest-files/raw", params={"task": task_id, "name": "1-front.png"})
        assert (picture.status_code, picture.headers["content-type"], picture.headers["content-disposition"], picture.content) == (
            200, "image/png", "inline", SHOT,
        )
        download = await client.get("/api/guest-files/raw", params={"task": task_id, "name": "1-front.png", "download": "true"})
        assert download.headers["content-type"] == "application/octet-stream" and "attachment" in download.headers["content-disposition"]
        assert (await client.get("/api/guest-files/raw", params={"task": task_id, "name": "../x.png"})).status_code in (404, 422)
        # The workspace's own API cannot reach these pictures, and the pictures' API cannot reach the workspace.
        assert (await client.get("/api/files/raw", params={"path": "../guest-desktop/task-%d/1-front.png" % task_id})).status_code in (404, 422)
        assert (await client.post("/api/guest-files/delete", json={"task": task_id})).status_code == 403  # needs a same-origin Origin
        gone = await client.post("/api/guest-files/delete", json={"task": task_id, "name": "1-front.png"}, headers=origin)
        assert gone.json()["message"] == "Deleted the screenshot 1-front.png."
        assert (await client.post("/api/guest-files/delete", json={"task": 99}, headers=origin)).json()["message"].startswith("Deleted the 1 screenshot")
        assert (await client.post("/api/guest-files/delete", json={"task": 99}, headers=origin)).status_code == 404
        assert (await client.get("/api/guest-files/list")).json()["tasks"] == []


async def test_deleting_a_guest_task_from_the_work_page_archives_its_screenshots_too(make_app):
    from dom.telegram import owner

    app = make_app()
    task_id = await app.store.enqueue_desktop_task(OWNER, "show the front page", "guest", guest=(GROUP, "Book club", "Sam"))
    row = await app.store.update_desktop_task(task_id, OWNER, ("queued",), "running")
    await app.store.update_desktop_task(task_id, OWNER, ("running",), "done", result="ok")
    guest_files.save(app.home.root, task_id, [SendFile("front.png", SHOT)], keep_days=14)
    row = await app.store.get_desktop_task(OWNER, task_id)
    ok, message = await owner.delete_desktop_task(app, task_id, row["created_at"])
    assert ok, message
    assert guest_files.tasks(app.home.root) == {}  # moved out with the task's deletion archive, which can bring it back
