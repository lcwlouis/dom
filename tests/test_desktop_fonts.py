"""The desktop image's font index: made once after a desktop stops, then mounted read-only into every start."""

import io
import json
import logging
import tarfile

import httpx
import pytest

from dom.desktop import fonts
from dom.desktop.sandbox import LocalSandbox
from test_desktop_sandbox import FakeDocker, Process, local_config

KEY = "a" * 16
NAME = "0" * 31 + "{}-le64.cache-11"


def index(*members):
    """A tar of (name, bytes) files, as the container writes it."""
    held = io.BytesIO()
    with tarfile.open(fileobj=held, mode="w") as tar:
        for name, data in members:
            info = tarfile.TarInfo(name)
            info.size = len(data)
            tar.addfile(info, io.BytesIO(data))
    return held.getvalue()


INDEX = index(("./CACHEDIR.TAG", b"tag"), ("./" + NAME.format(1), b"one"), ("./" + NAME.format(2), b"two"))


class ImageDocker(FakeDocker):
    """A Docker whose image has an id, and which can make the image's index."""

    def __init__(self, made=(0, INDEX), key=KEY):
        super().__init__()
        self.made = made
        self.key = key

    async def __call__(self, *args, **kwargs):
        if fonts.MAKE in args:
            self.calls.append(args)
            return Process(*self.made)
        done = await super().__call__(*args, **kwargs)
        return Process(0, json.dumps([{"Id": "sha256:" + self.key * 4}]).encode()) if args[1] == "image" else done

    def makes(self):
        return [call for call in self.calls if fonts.MAKE in call]


@pytest.fixture
async def http():
    reply = httpx.MockTransport(lambda request: httpx.Response(200, json={"success": True, "data": []}))
    async with httpx.AsyncClient(transport=reply) as client:
        yield client


def mounted(docker):
    return [part for part in docker.started()[-1] if part.endswith(":/home/gem/.fontconfig:ro")]


async def test_the_index_is_made_once_after_a_stop_and_every_later_start_gets_it(tmp_path, http, caplog):
    caplog.set_level(logging.INFO, "dom.desktop.sandbox")
    config, docker = local_config(tmp_path), ImageDocker()
    sandbox = LocalSandbox(config, run=docker, http=http)
    await sandbox.ensure_running()
    assert not mounted(docker) and not docker.makes()  # nothing is kept yet, and no start waits for it
    await sandbox.stop()
    await sandbox._fonts_task
    kept = fonts.folder(config.home, KEY)
    assert sorted(path.name for path in kept.iterdir()) == [NAME.format(1), NAME.format(2)]
    assert kept.stat().st_mode & 0o777 == 0o755 and (kept / NAME.format(1)).stat().st_mode & 0o777 == 0o644
    assert "kept the desktop's font index (2 files)" in caplog.text

    for name in ("default", "guest"):
        other = LocalSandbox(config, run=docker, http=http, name=name)
        await other.ensure_running()
        assert mounted(docker) == [f"{kept}:/home/gem/.fontconfig:ro"]
        await other.stop()
        await other.close()
    assert len(docker.makes()) == 1
    await sandbox.close()


async def test_the_container_that_makes_it_has_no_network_and_none_of_the_owners_folders(tmp_path, http):
    docker = ImageDocker()
    sandbox = LocalSandbox(local_config(tmp_path), run=docker, http=http)
    await sandbox.ensure_running()
    await sandbox.stop()
    await sandbox._fonts_task
    [call] = docker.makes()
    assert call[call.index("--network") + 1] == "none" and call[call.index("--cap-drop") + 1] == "ALL"
    assert {"--rm", "--read-only", "no-new-privileges"} <= set(call)
    assert "-v" not in call and str(tmp_path) not in " ".join(call)
    await sandbox.close()


@pytest.mark.parametrize("made", [
    (1, b""), (0, b""), (0, b"not a tar"), (0, index(("./CACHEDIR.TAG", b"tag"))), (0, INDEX[:700]),
], ids=["failed", "nothing", "no tar", "no index", "cut short"])
async def test_a_failed_index_is_logged_kept_nowhere_and_tried_once(tmp_path, http, caplog, made):
    config, docker = local_config(tmp_path), ImageDocker(made)
    sandbox = LocalSandbox(config, run=docker, http=http)
    for _ in range(2):
        await sandbox.ensure_running()
        assert not mounted(docker)
        await sandbox.stop()
        await sandbox._fonts_task
    assert len(docker.makes()) == 1 and caplog.text.count("could not keep the desktop's font index") == 1
    assert not list((config.home / fonts.FOLDER).glob("*")) and not list((config.home / fonts.FOLDER).glob(".new-*"))
    await sandbox.close()


async def test_dom_closing_makes_no_index(tmp_path, http):
    docker = ImageDocker()
    sandbox = LocalSandbox(local_config(tmp_path), run=docker, http=http)
    await sandbox.ensure_running()
    await sandbox.close()
    assert not docker.makes()


def test_only_index_files_are_kept_and_an_older_images_index_goes(tmp_path):
    fonts.keep(tmp_path, "b" * 16, INDEX)
    outside = index(("../" + NAME.format(1), b"x"), ("/etc/" + NAME.format(1), b"x"), ("./run.sh", b"x"), ("./" + NAME.format(3), b"ok"))
    assert fonts.keep(tmp_path, KEY, outside) == 1
    assert [path.name for path in (tmp_path / fonts.FOLDER).iterdir()] == [KEY]
    assert [path.name for path in fonts.folder(tmp_path, KEY).iterdir()] == [NAME.format(3)]


def test_an_index_that_is_too_large_is_refused(tmp_path, monkeypatch):
    monkeypatch.setattr(fonts, "SIZE_LIMIT", 5)
    with pytest.raises(tarfile.TarError, match="too large"):
        fonts.keep(tmp_path, KEY, INDEX)
    assert fonts.mount(tmp_path, KEY) == ()


@pytest.mark.parametrize("inspected", [b"", b"[]", b"[{}]", b'[{"Id": "../../etc"}]', b'[{"Id": 5}]', b"null"])
def test_an_image_without_a_readable_id_gets_no_index(tmp_path, inspected):
    assert fonts.image_key(inspected) is None and fonts.mount(tmp_path, None) == ()
