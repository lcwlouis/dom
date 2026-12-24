"""Page pictures of documents (dom/previews), with a fake docker CLI. tests/test_page_previews_docker.py runs the real one."""

from __future__ import annotations

import asyncio
import json
import os
import stat
import tarfile

import pytest

from dom import doctor, previews, workspace
from dom.backup import backup
from dom.previews import Converter, Failed, Previews, image
from dom.store import Store

IMAGE_ID = "sha256:" + "a" * 64
JPEG = b"\xff\xd8\xff\xe0 a made-up picture \xff\xd9"
PATHS = "/api/files"


def answer(*pages: bytes, more: bool = False) -> bytes:
    return json.dumps({"sizes": [len(page) for page in pages], "more": more}).encode() + b"\n" + b"".join(pages)


class Stdin:
    def __init__(self):
        self.data = b""

    def write(self, data):
        self.data += data

    async def drain(self):
        pass

    def close(self):
        pass


class Process:
    def __init__(self, out=b"", code=0, *, hang=False):
        self.out, self.code, self.hang = out, code, hang
        self.returncode = None
        self.stdin = Stdin()
        self.stdout = self
        self.killed = False

    async def read(self, n=-1):
        if self.hang:
            await asyncio.sleep(60)
        chunk, self.out = self.out[:n], self.out[n:]
        return chunk

    async def communicate(self, data=None):
        if data:
            self.stdin.write(data)
        if self.hang:
            await asyncio.sleep(60)
        self.returncode = self.code
        return self.out, b""

    async def wait(self):
        if self.returncode is None:
            self.returncode = self.code
        return self.returncode

    def kill(self):
        self.killed = True
        self.hang = False
        self.returncode = -9


class Docker:
    """The docker CLI: what was asked of it, and what it answers."""

    def __init__(self):
        self.calls: list[list[str]] = []
        self.present = True
        self.built = True
        self.desktop = b""
        self.listed = b""
        self.left = b""
        self.output = answer(JPEG, JPEG)
        self.exit = 0
        self.hang = False
        self.build_exit = 0
        self.runs: list[Process] = []
        self.running = self.most = 0
        self.slow = 0.0

    async def __call__(self, *argv, **kwargs):
        args = list(argv)[list(argv).index("docker") + 1:]
        self.calls.append(args)
        if not self.present:
            raise FileNotFoundError("docker")
        match args[0]:
            case "version":
                return Process(b"28.0\n")
            case "image":
                return Process(IMAGE_ID.encode() + b"\n") if self.built else Process(code=1)
            case "ps":
                return Process(self.desktop if "name=^dom-desktop" in args else self.left)
            case "images":
                return Process(self.listed)
            case "build":
                self.built = self.build_exit == 0
                return Process(code=self.build_exit)
            case "run":
                process = Process(self.output, self.exit, hang=self.hang)
                self.runs.append(process)
                self.running += 1
                self.most = max(self.most, self.running)
                await asyncio.sleep(self.slow)
                return process
            case "rm" if args[1] == "-f":
                self.running -= 1
        return Process()

    def did(self, verb):
        return [call for call in self.calls if call[0] == verb]


@pytest.fixture
def docker(monkeypatch, tmp_path):
    monkeypatch.setattr(image, "LOCK", tmp_path / "build.lock")
    return Docker()


@pytest.fixture
def home(tmp_path):
    folder = tmp_path / "home"
    folder.mkdir()
    workspace.ensure_workspace(folder)
    return folder


@pytest.fixture
async def pictures(home, docker):
    made = Previews(home, run=docker)
    yield made
    await made.close()


async def settled(made: Previews) -> None:
    for _ in range(200):
        await asyncio.sleep(0.01)
        busy = [t for t in (*made._jobs.values(), made._building) if t is not None and not t.done()]
        if not busy and not [t for t in made._tasks if t.get_coro().__name__ != "_upkeep" and not t.done()]:
            return
    raise AssertionError("the work did not end")


def put(home, name, data=b"a made-up document"):
    path = home / "workspace" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


async def drawn(made: Previews, name: str) -> dict:
    tree = workspace.workspace(made.home)
    await made.state(tree, name)
    await settled(made)
    return await made.state(tree, name)


# ---- a document as a PDF, for the files tool --------------------------------------------------------------


PDF = b"%PDF-1.7 made up"


async def test_a_document_comes_back_as_a_pdf(pictures, docker):
    docker.output = json.dumps({"pdf": len(PDF)}).encode() + b"\n" + PDF
    assert await pictures.pdf(".docx", b"words") == PDF
    run, = docker.did("run")
    assert run[-2:] == [".docx", "pdf"] and IMAGE_ID in run and docker.runs[0].stdin.data == b"words"


@pytest.mark.parametrize("output", [
    b"", b"{}\n" + PDF, answer(JPEG), b'{"pdf": 3}\n' + PDF, b'{"pdf": true}\n%', b'{"pdf": 4}\n<htm',
])
async def test_anything_but_a_pdf_is_dropped(pictures, docker, output):
    docker.output = output
    with pytest.raises(Failed, match="broken"):
        await pictures.pdf(".docx", b"words")


async def test_a_pdf_asked_for_too_early_starts_the_setup(pictures, docker):
    docker.built = False
    docker.desktop = b"dom-desktop\n"
    with pytest.raises(Failed, match="desktop"):
        await pictures.pdf(".docx", b"words")
    assert not docker.did("build")
    docker.desktop = b""
    with pytest.raises(Failed, match="preparing"):
        await pictures.pdf(".docx", b"words")
    await settled(pictures)
    assert docker.did("build") and not docker.did("run")
    docker.present = False
    with pytest.raises(Failed, match="none"):
        await pictures.pdf(".docx", b"words")


# ---- the container --------------------------------------------------------------------------------------


def test_every_container_is_fully_shut_in():
    argv = Converter("dom.pages.run=abc", None).argv(IMAGE_ID, ".docx", "dom-pages-1", script="SCRIPT")
    assert argv == [
        "run", "--rm", "-i", "--name", "dom-pages-1", "--pull=never", "--network", "none", "--read-only",
        "--no-healthcheck", "--user", "65534:65534", "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
        "--memory", "512m", "--memory-swap", "512m", "--pids-limit", "128", "--cpus", "2",
        "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=192m", "--log-driver", "none", "--label", "dom.pages.run=abc",
        "--workdir", "/tmp", "--entrypoint", "/usr/bin/timeout", IMAGE_ID, "-s", "KILL", "70s",
        "/usr/local/bin/python3", "-I", "-c", "SCRIPT", ".docx",
    ]
    assert not {"-v", "--mount", "--volume", "--privileged"} & set(argv)


async def test_the_file_goes_in_on_stdin_and_the_container_is_removed(docker):
    pages, more = await Converter("l=1", docker).convert(IMAGE_ID, ".docx", b"the bytes")
    assert pages == [JPEG, JPEG] and not more
    assert docker.runs[0].stdin.data == b"the bytes"
    name = docker.calls[0][docker.calls[0].index("--name") + 1]
    assert docker.did("rm") == [["rm", "-f", name]]


@pytest.mark.parametrize("output", [
    b"", b"not json\n", b"[1]\n", b'{"sizes": [], "more": false}\n',
    b'{"sizes": [true], "more": false}\nx', b'{"sizes": [99], "more": false}\n' + JPEG,
    answer(JPEG) + b"left over", answer(b"<html>not a picture</html>"), answer(JPEG[:-2]),
    answer(*[JPEG] * 21), answer(b"\xff\xd8\xff" + bytes(previews.PAGE_BYTES) + b"\xff\xd9"),
    b'{"sizes": [' + b"9," * 2000 + b'9], "more": false}\n',
])
async def test_output_that_does_not_check_out_is_refused(docker, output):
    docker.output = output
    with pytest.raises(Failed) as refused:
        await Converter("l=1", docker).convert(IMAGE_ID, ".docx", b"x")
    assert refused.value.reason == "broken" and docker.did("rm")


@pytest.mark.parametrize("code, reason", [(137, "big"), (125, "docker"), (1, "broken")])
async def test_how_the_container_ended_names_the_reason(docker, code, reason):
    docker.exit = code
    with pytest.raises(Failed) as refused:
        await Converter("l=1", docker).convert(IMAGE_ID, ".docx", b"x")
    assert refused.value.reason == reason


async def test_too_much_output_is_cut_off(docker, monkeypatch):
    monkeypatch.setattr(previews, "TOTAL_BYTES", 10)
    with pytest.raises(Failed) as refused:
        await Converter("l=1", docker).convert(IMAGE_ID, ".docx", b"x")
    assert refused.value.reason == "big" and docker.did("rm")


async def test_a_conversion_out_of_time_is_killed_and_removed(docker, monkeypatch):
    monkeypatch.setattr(previews, "SECONDS", 0.05)
    docker.hang = True
    with pytest.raises(Failed) as refused:
        await Converter("l=1", docker).convert(IMAGE_ID, ".docx", b"x")
    assert refused.value.reason == "big" and docker.runs[0].killed and docker.did("rm")


# ---- kept pictures --------------------------------------------------------------------------------------


async def test_pictures_are_drawn_once_kept_owner_only_and_follow_the_bytes(home, docker, pictures):
    put(home, "letter.docx")
    state = await drawn(pictures, "letter.docx")
    assert state["state"] == "ready" and state["pages"] == 2 and not state["more"]
    folder = home / "page_previews" / state["key"]
    assert pictures.page(state["key"], 2) == JPEG and pictures.page(state["key"], 3) is None
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700 and stat.S_IMODE((folder / "1.jpg").stat().st_mode) == 0o600
    assert (await drawn(pictures, "letter.docx"))["state"] == "ready" and len(docker.runs) == 1
    assert docker.did("run")[0].count(IMAGE_ID) == 1  # pinned by id
    put(home, "letter.docx", b"a new version")
    assert (await drawn(pictures, "letter.docx"))["key"] != state["key"] and len(docker.runs) == 2


async def test_one_file_is_converted_at_a_time(home, docker, pictures):
    docker.slow = 0.03
    tree = workspace.workspace(home)
    for number in range(3):
        put(home, f"{number}.docx", str(number).encode())
        await pictures.state(tree, f"{number}.docx")
    await settled(pictures)
    assert len(docker.runs) == 3 and docker.most == 1


async def test_a_file_that_cannot_be_drawn_says_why_and_is_not_tried_over_and_over(home, docker, pictures):
    docker.output = b'{"error": "password"}\n'
    put(home, "locked.pdf")
    state = await drawn(pictures, "locked.pdf")
    assert state == {"state": "failed", "message": previews.FAILURES["password"]} and len(docker.runs) == 1


async def test_other_files_have_no_pages(home, docker, pictures):
    put(home, "notes.md")
    assert await pictures.state(workspace.workspace(home), "notes.md") == {"state": "none"} and not docker.calls


async def test_without_docker_the_page_says_so(home, docker, pictures):
    docker.present = False
    put(home, "letter.docx")
    state = await drawn(pictures, "letter.docx")
    assert state["state"] == "unavailable" and "needs Docker" in state["message"]


async def test_a_delete_by_dom_takes_the_pictures_at_once_and_a_sweep_takes_the_rest(home, docker, pictures):
    pictures.start(eager=False)
    put(home, "one.docx", b"one")
    put(home, "two.docx", b"two")
    put(home, "copy.docx", b"two")
    first, second = await drawn(pictures, "one.docx"), await drawn(pictures, "two.docx")
    workspace.workspace(home).delete("one.docx")
    await settled(pictures)
    assert not (home / "page_previews" / first["key"]).exists()
    (home / "workspace" / "two.docx").unlink()  # removed some other way, but a copy is still there
    await pictures.sweep()
    assert (home / "page_previews" / second["key"]).exists()
    (home / "workspace" / "copy.docx").unlink()
    await pictures.sweep()
    assert not (home / "page_previews" / second["key"]).exists()


async def test_a_replaced_file_loses_its_old_pictures(home, docker, pictures):
    pictures.start(eager=False)
    put(home, "form.xlsx", b"old")
    old = await drawn(pictures, "form.xlsx")
    workspace.workspace(home).write_bytes("form.xlsx", b"new")
    await settled(pictures)
    assert not (home / "page_previews" / old["key"]).exists()


async def test_a_file_deleted_while_it_is_drawn_keeps_nothing(home, docker, pictures):
    docker.slow = 0.05
    put(home, "gone.docx")
    await pictures.state(workspace.workspace(home), "gone.docx")
    await asyncio.sleep(0.02)
    (home / "workspace" / "gone.docx").unlink()
    await settled(pictures)
    assert not list((home / "page_previews").glob("*"))


async def test_the_oldest_pictures_go_first_when_full(home, docker, pictures, monkeypatch):
    keys = []
    for number in range(3):
        put(home, f"{number}.docx", str(number).encode())
        keys.append((await drawn(pictures, f"{number}.docx"))["key"])
        os.utime(home / "page_previews" / keys[-1], (number, number))
    size = sum(f.stat().st_size for f in (home / "page_previews" / keys[0]).iterdir())
    monkeypatch.setattr(previews, "CACHE_BYTES", size * 2)
    pictures._evict(keys[2])
    assert sorted(p.name for p in (home / "page_previews").iterdir()) == sorted(keys[1:])


async def test_new_files_are_drawn_without_being_asked_but_not_what_others_send(home, docker, pictures):
    pictures.start(eager=True)
    tree = workspace.workspace(home)
    tree.save_new("shared/inbox/7", "theirs.docx", b"from a group")
    await settled(pictures)
    assert not docker.runs
    tree.save_new("inbox", "mine.docx", b"from the owner")
    await settled(pictures)
    assert len(docker.runs) == 1


async def test_without_a_dashboard_nothing_is_drawn_or_built(home, docker, pictures):
    docker.built = False
    pictures.start(eager=False)
    workspace.workspace(home).save_new("inbox", "mine.docx", b"x")
    await settled(pictures)
    assert not docker.did("build") and not docker.runs


async def test_containers_a_killed_dom_left_are_removed_at_startup(home, docker, pictures):
    docker.left = b"abc\ndef\n"
    pictures.start(eager=False)
    await settled(pictures)
    await asyncio.sleep(0.05)
    assert ["rm", "-f", "abc", "def"] in docker.calls
    assert f"label={pictures.converter.label}" in docker.did("ps")[0]  # only this home's


async def test_the_pictures_are_left_out_of_backups(home, docker, pictures):
    Store(home, owner_id=1).close()
    put(home, "letter.docx")
    await drawn(pictures, "letter.docx")
    archive = backup(home)
    with tarfile.open(archive) as tar:
        assert not [name for name in tar.getnames() if name.startswith("page_previews")]
        assert "workspace/letter.docx" in tar.getnames()


# ---- the build ------------------------------------------------------------------------------------------


async def test_the_image_is_built_from_the_pinned_base_and_old_ones_go(home, docker):
    docker.built = False
    docker.listed = f"dom-pages:{'0' * 16}\n{image.tag()}\nsomething:else\n".encode()
    assert await image.build(home / "page_previews", docker) == "ready"
    [build] = docker.did("build")
    assert build == ["build", "--cpu-shares", "2", "--label", "dom.pages=1", "--build-arg", f"BASE={image.BASE}",
                     "-t", image.tag(), "-"]
    assert docker.did("rmi") == [["rmi", f"dom-pages:{'0' * 16}"]]
    from dom.plugins import container_runner
    assert image.BASE == container_runner.IMAGE and "sha256:" in image.BASE
    assert "FROM ${BASE}" in image.DOCKERFILE.read_text()


async def test_a_failed_build_waits_longer_each_time(home, docker):
    folder = home / "page_previews"
    docker.built, docker.build_exit = False, 1
    assert await image.build(folder, docker) == "failed"
    assert await image.build(folder, docker) == "later" and len(docker.did("build")) == 1
    count, at = image.failures(folder)
    assert count == 1 and image.waiting_to_retry(folder, at + 3599) and not image.waiting_to_retry(folder, at + 3601)
    assert await image.build(folder, docker, force=True) == "failed"
    assert image.waiting_to_retry(folder, image.failures(folder)[1] + 3601)
    docker.build_exit = 0
    assert await image.build(folder, docker, force=True) == "ready" and image.failures(folder) == (0, 0.0)


async def test_no_build_without_docker_beside_a_desktop_or_twice_at_once(home, docker):
    folder = home / "page_previews"
    docker.built, docker.desktop = False, b"dom-desktop\n"
    assert await image.build(folder, docker) == "desktop"
    docker.desktop = b""
    with image._lock() as held:
        assert held and await image.build(folder, docker) == "busy"
    docker.present = False
    assert await image.build(folder, docker) == "docker"
    assert not docker.did("build")


async def test_no_build_on_a_disk_that_is_nearly_full(home, docker, pictures, monkeypatch):
    docker.built = False
    put(home, "letter.docx")
    monkeypatch.setattr(image, "ROOM", 1 << 60)
    assert await image.build(home / "page_previews", docker, force=True) == "disk"
    state = await pictures.state(workspace.workspace(home), "letter.docx")
    assert state["state"] == "unavailable" and "disk space" in state["message"]
    assert not docker.did("build")


async def test_opening_a_file_before_the_image_is_there_starts_the_build(home, docker, pictures):
    docker.built = False
    put(home, "letter.docx")
    state = await pictures.state(workspace.workspace(home), "letter.docx")
    assert state["state"] == "preparing"
    await settled(pictures)
    assert docker.did("build") and (await pictures.state(workspace.workspace(home), "letter.docx"))["state"] == "ready"


# ---- the dashboard and doctor ---------------------------------------------------------------------------


async def test_the_api_serves_pictures_only_for_the_file_as_it_is(make_app, browser, docker):
    app = make_app()
    app.page_previews = Previews(app.home.root, run=docker)
    workspace.ensure_workspace(app.home.root)
    put(app.home.root, "letter.docx")
    (app.home.root / ".env").write_text("TOKEN=secret")
    async with browser(app) as client:
        await client.get(f"{PATHS}/pages", params={"path": "letter.docx"})
        await settled(app.page_previews)
        state = (await client.get(f"{PATHS}/pages", params={"path": "letter.docx"})).json()
        assert state["state"] == "ready"
        query = {"path": "letter.docx", "key": state["key"]}
        page = await client.get(f"{PATHS}/pages/1", params=query)
        assert page.content == JPEG and page.headers["content-type"] == "image/jpeg"
        assert page.headers["x-content-type-options"] == "nosniff" and "no-store" in page.headers["cache-control"]
        assert (await client.get(f"{PATHS}/pages/3", params=query)).status_code == 404
        assert (await client.get(f"{PATHS}/pages/1", params={**query, "key": "0" * 64})).status_code == 404
        # Another area has no such file, so the key alone opens nothing.
        assert (await client.get(f"{PATHS}/pages/1", params={**query, "area": "projects"})).status_code == 404
        for path in ("../.env", ".env", "missing.docx"):
            refused = await client.get(f"{PATHS}/pages", params={"path": path})
            assert refused.status_code in (404, 422) or refused.json() == {"state": "none"}
            assert "secret" not in refused.text
        for route in ("pages", "pages/1"):
            crossed = await client.get(f"{PATHS}/{route}", params=query, headers={"Sec-Fetch-Site": "cross-site"})
            assert crossed.status_code == 403
        put(app.home.root, "letter.docx", b"changed")
        assert (await client.get(f"{PATHS}/pages/1", params=query)).status_code == 404
    await app.page_previews.close()


def test_doctor_has_one_line_for_page_pictures(make_app, monkeypatch):
    app = make_app()
    monkeypatch.setattr(doctor.shutil, "which", lambda _: None)
    check = doctor._page_previews(app.config, app.home.root)
    assert check.id == "page-previews" and check.status == "ok" and doctor.anchor_for(check.id)
