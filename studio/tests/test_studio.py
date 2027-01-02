import asyncio
import base64
from contextlib import suppress
from ipaddress import ip_network
import json
import os
from pathlib import Path
import re
import signal
import socket
import subprocess
import sys
import time

import httpx
import pytest

from studio_service.config import Config, GIB, MIB, read_token
from studio_service.http import VERSION, create_app
from studio_service.memory import DarwinMemory, Reading, VMStatistics64, available_bytes
from studio_service.process import WHERE, WorkerError
from studio_service.service import DEADLINES, LowMemory, Studio
from studio_service.sources import Sources

PEER = ("192.0.2.2", 1234)
TOKEN = b"k" * 48


class Memory:
    available = 64 * GIB

    async def __call__(self, groups):
        return Reading(self.available, len(groups) * GIB)


@pytest.fixture
def config(tmp_path):
    encoder = tmp_path / "encoder"
    encoder.write_text(f"#!{sys.executable}\nfrom pathlib import Path\nimport sys\n"
                       "Path(sys.argv[-1]).write_bytes(b'fake')\n")
    encoder.chmod(0o700)
    portrait = tmp_path / "portrait.png"
    portrait.write_bytes(b"portrait")
    return Config.model_validate({
        "bind_host": "192.0.2.1", "port": 8080, "token_file": tmp_path / "token",
        "allowed_sources": ["192.0.2.0/24"],
        "ffmpeg": encoder, "default_outfit": "default",
        "outfits": {"default": {"portrait": portrait, "turnaround": tmp_path / "turnaround.png"}},
        "workers": {
            kind: {"command": [sys.executable, str(Path(__file__).with_name("fake_worker.py")), kind]}
            for kind in DEADLINES
        },
    })


@pytest.fixture
async def studio(config):
    studio = Studio(config, Memory())
    await studio.read_memory()
    yield studio
    await studio.close()


def client(studio, peer=PEER, *, authorized=True, extra_headers=None):
    app = create_app(studio, Sources(studio.config), TOKEN)
    headers = {"authorization": "Bearer " + TOKEN.decode()} if authorized else {}
    headers.update(extra_headers or {})
    return httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app, client=peer),
        base_url="http://studio.example", headers=headers,
    )


def test_available_memory_counts_what_vm_stat_reports():
    stats = VMStatistics64(free_count=166 + 40, speculative_count=40, inactive_count=952632, purgeable_count=142153,
                           active_count=7)
    assert available_bytes(stats, 16384) == (166 + 952632 + 142153) * 16384
    with pytest.raises(OSError):
        available_bytes(VMStatistics64(free_count=1, speculative_count=2), 16384)
    with pytest.raises(OSError):
        available_bytes(stats, 0)


def test_short_native_sample_is_unavailable():
    import ctypes

    def short_read(host, flavor, stats, count):
        ctypes.cast(count, ctypes.POINTER(ctypes.c_uint32))[0] = VMStatistics64.speculative_count.offset // 4
        return 0

    memory = DarwinMemory.__new__(DarwinMemory)
    memory.host, memory.page_size, memory.statistics = 1, 16384, short_read
    with pytest.raises(OSError, match="incomplete"):
        memory._available()


@pytest.mark.skipif(sys.platform != "darwin", reason="host memory telemetry is macOS only")
def test_native_sample_matches_vm_stat_and_process_groups():
    import re
    import subprocess

    memory = DarwinMemory()
    raw = subprocess.check_output(["/usr/bin/vm_stat"], text=True, timeout=5)
    page = int(re.search(r"page size of ([0-9]+) bytes", raw)[1])
    pages = dict(re.findall(r"(?m)^(Pages free|Pages inactive|Pages purgeable):\s+(\d+)\.$", raw))
    assert memory.page_size == page
    assert abs(memory._available() - page * sum(map(int, pages.values()))) < 2 * GIB  # moments apart
    child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"], start_new_session=True)
    try:
        assert memory._members(child.pid) == [child.pid]
        assert memory._sample({child.pid}).footprint > 0
        assert memory._members(2**22) == []
    finally:
        child.kill()
        child.wait()


def test_reserve_and_token(config):
    desktop = {"max_containers": 2, "container_memory_mb": 1600, "min_free_memory_mb": 768}
    config = Config.model_validate({**config.model_dump(), "desktop": desktop})
    assert config.reserve == 16 * GIB + 3968 * MIB
    config.token_file.write_bytes(TOKEN + b"\n")
    config.token_file.chmod(0o644)
    with pytest.raises(ValueError):
        read_token(config.token_file)
    config.token_file.chmod(0o600)
    assert read_token(config.token_file) == TOKEN


@pytest.mark.parametrize("suffix", ["local", "tailnet-example." + "ts.net"])
@pytest.mark.parametrize("lookup_error", [socket.gaierror, TimeoutError])
async def test_source_policy_and_dns_replacement(config, monkeypatch, lookup_error, suffix):
    allowed = ["0.0.0.0/0", "::/0"]
    deny = ["198.51.100.0/24"]
    source = Sources(config.model_copy(update={"allowed_sources": allowed, "denied_sources": deny}),
                     ["192.0.2.3"])
    default_vm_peer = str(ip_network("192.168.65.0/24")[5])
    bridge_peer = str(ip_network("172.16.0.0/12")[3])
    for host in ("127.0.0.1", "::1", "::ffff:127.0.0.1", default_vm_peer, bridge_peer,
                 "192.0.2.1", "192.0.2.3", "198.51.100.1"):
        assert not source.permits((host, 1))
    assert source.permits(PEER)

    name = "bot." + suffix
    source = Sources(config.model_copy(update={"allowed_sources": [name]}))

    async def lookup(host, *args, **kwargs):
        assert host == name
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", PEER)]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", lookup)
    await source.refresh()
    assert source.permits(PEER)

    async def fail(*args, **kwargs):
        raise lookup_error()

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", fail)
    await source.refresh()
    assert source.permits(PEER)

    replacement = ("192.0.2.4", 1234)

    async def new_lookup(*args, **kwargs):
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", replacement)]

    monkeypatch.setattr(asyncio.get_running_loop(), "getaddrinfo", new_lookup)
    await source.refresh()
    assert not source.permits(PEER)
    assert source.permits(replacement)


@pytest.mark.parametrize("method,path,payload", [
    ("GET", "/v1/health", None),
    ("GET", "/v1/portrait/default", None),
    ("POST", "/v1/voice", {"text": "hello"}),
    ("POST", "/v1/video_note", {"text": "hello"}),
    ("POST", "/v1/image", {"scene": "hello"}),
])
async def test_auth_and_source(studio, method, path, payload):
    async with client(studio, authorized=False) as external:
        assert (await external.request(method, path, json=payload)).status_code == 401
    async with client(studio, peer=("127.0.0.1", 1),
                      extra_headers={"x-forwarded-for": PEER[0]}) as forbidden:
        response = await forbidden.request(method, path, json=payload)
        assert response.status_code == 403
        assert not response.content


@pytest.mark.parametrize("path,payload,mime", [
    ("voice", {"text": "x" * 600, "seed": 2**64 - 1}, "audio/ogg"),
    ("video_note", {"text": "x" * 200}, "video/mp4"),
    ("video_note", {"text": "x" * 120, "special": True}, "video/mp4"),
    ("image", {"scene": "hello", "outfit": "unknown", "size": 768}, "image/png"),
])
async def test_generate(studio, path, payload, mime):
    async with client(studio) as http:
        response = await http.post(f"/v1/{path}", json=payload)
        assert response.status_code == 200
        assert response.headers["content-type"] == mime
        assert response.headers["cache-control"] == "no-store"
        assert response.content == b"fake"
        health = (await http.get("/v1/health")).json()
        assert health["workers"]
        assert health["queue_depth"] == 0
        assert health["available_memory_bytes"] == 64 * GIB
        assert health["version"] == VERSION  # the package reports its own version
        assert health["video_still"] is True


async def test_portrait(studio):
    async with client(studio) as http:
        assert (await http.get("/v1/portrait/unknown")).status_code == 404
        response = await http.get("/v1/portrait/default")
        assert response.headers["content-type"] == "image/png"
        assert response.content == b"portrait"


@pytest.mark.parametrize("path,payload", [
    ("voice", {"text": "x" * 601}),
    ("voice", {"text": "hello", "seed": -1}),
    ("voice", {"text": "hello", "seed": 2**64}),
    ("voice", {"text": 12}),
    ("image", {"scene": "x" * 301}),
    ("image", {"scene": "hello", "size": 512}),
    ("image", {"scene": "hello", "size": 768.0}),
    ("video_note", {"text": "hello", "special": "true"}),
    ("video_note", {"text": "hello", "extra": "field"}),
    ("video_note", {"text": "x" * 201}),
    ("video_note", {"text": "x" * 121, "special": True}),
    ("image", {"scene": "hello", "outfit": 12}),
])
async def test_validation(studio, path, payload):
    async with client(studio) as http:
        assert (await http.post(f"/v1/{path}", json=payload)).status_code == 422


@pytest.mark.parametrize("path,payload,mime", [
    ("image", {"scene": "hello"}, "image/png"),
    ("video_note", {"text": "hello"}, "video/mp4"),
])
@pytest.mark.parametrize("outfit", ["", "x" * 129])
async def test_unusable_outfits_use_default(studio, path, payload, mime, outfit):
    # Even a configured outfit with an overlong name is ignored.
    studio.config.outfits["x" * 129] = studio.config.outfits["default"].model_copy(
        update={"portrait": Path("wrong.png")},
    )
    async with client(studio) as http:
        response = await http.post(f"/v1/{path}", json={**payload, "outfit": outfit})
        assert response.status_code == 200
        assert response.headers["content-type"] == mime


async def test_body_limits(studio):
    async with client(studio) as http:
        assert (await http.post("/v1/voice", content="x")).status_code == 415
        response = await http.post("/v1/voice", content="x" * (17 * 1024),
                                   headers={"content-type": "application/json"})
        assert response.status_code == 413


@pytest.mark.parametrize("kind", ["voice", "special"])
async def test_missing_memory_reading_refuses_without_evicting_workers(studio, kind):
    await studio.workers["image"].start()

    async def unavailable(groups):
        return None

    studio.sample = unavailable
    with pytest.raises(LowMemory):
        await studio.admit(kind, {kind, "voice"})
    assert studio.workers["image"].loaded


async def test_admission_evicts_lru_and_keeps_voice(studio):
    await asyncio.gather(*(studio.workers[kind].start() for kind in ("voice", "video", "image")))
    studio.workers["video"].last_used = 1
    studio.workers["image"].last_used = 2

    async def sample(groups):
        return Reading((18 if len(groups) == 3 else 23) * GIB, 0)

    studio.sample = sample
    await studio.admit("voice", {"voice"})
    assert studio.workers["image"].loaded
    assert not studio.workers["video"].loaded
    studio.sample = Memory()
    await studio.admit("special", {"special", "voice"})
    assert studio.workers["voice"].loaded
    assert not studio.workers["image"].loaded
    studio.sample.available = 40 * GIB
    with pytest.raises(LowMemory):
        await studio.admit("special", {"special", "voice"})


async def wait_until(predicate):
    async with asyncio.timeout(3):
        while not predicate():
            await asyncio.sleep(0.01)


async def test_watchdog_cancels_worker(studio):
    async with client(studio) as http:
        task = asyncio.create_task(http.post("/v1/voice", json={"text": "slow"}))
        await wait_until(lambda: studio.workers["voice"].loaded)
        studio.sample.available = 17 * GIB
        response = await task
        assert (response.status_code, response.json()) == (503, {"error": "low-memory"})
        assert not studio.workers["voice"].loaded
        assert not studio.lane.locked()


async def test_queue_deadline_and_health(studio, monkeypatch):
    monkeypatch.setitem(DEADLINES, "voice", 0.5)
    async with client(studio) as http:
        tasks = [asyncio.create_task(http.post("/v1/voice", json={"text": "slow"}))]
        await wait_until(lambda: studio.lane.locked())
        tasks.extend(asyncio.create_task(http.post("/v1/voice", json={"text": "slow"})) for _ in range(3))
        await wait_until(lambda: len(studio.pending) == 3)
        assert (await http.get("/v1/health")).json()["queue_depth"] == 3
        busy = await http.post("/v1/voice", json={"text": "slow"})
        assert (busy.status_code, busy.json()) == (503, {"error": "busy"})
        for response in await asyncio.gather(*tasks):
            assert response.status_code == 504
        assert not studio.pending
        assert not studio.workers["voice"].loaded


async def test_crash_backoff(studio):
    worker = studio.workers["voice"]
    with pytest.raises(WorkerError):
        await worker.run({"text": "crash"})
    assert not worker.loaded
    with pytest.raises(WorkerError, match="backoff"):
        await worker.start()


async def test_supervisor_death_reaps_inflight_process_group():
    # A worker and its child both hold the stdout pipe. EOF proves both exited.
    worker_code = """
import os
import subprocess
import sys
import time

subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
print(os.getpgrp(), flush=True)
time.sleep(60)
"""
    supervisor_code = """
import asyncio
import sys

from studio_service.process import spawn

async def main():
    worker = await spawn(sys.executable, "-c", sys.argv[1])
    await worker.wait()

asyncio.run(main())
"""
    supervisor = await asyncio.create_subprocess_exec(
        sys.executable, "-c", supervisor_code, worker_code, stdout=asyncio.subprocess.PIPE,
    )
    group = None
    try:
        async with asyncio.timeout(5):
            group = int(await supervisor.stdout.readline())
            supervisor.kill()
            assert await supervisor.stdout.read() == b""
            group = None
    finally:
        if supervisor.returncode is None:
            with suppress(ProcessLookupError):
                supervisor.kill()
        if group is not None:
            with suppress(ProcessLookupError):
                os.killpg(group, signal.SIGKILL)
        await supervisor.wait()


async def test_disconnect_reaps_render(studio):
    app = create_app(studio, Sources(studio.config), TOKEN)
    events = asyncio.Queue()
    events.put_nowait({"type": "http.request", "body": b'{"text":"slow"}', "more_body": False})
    sent = []

    async def send(message):
        sent.append(message)

    task = asyncio.create_task(app({
        "type": "http", "method": "POST", "path": "/v1/voice",
        "client": PEER, "headers": [(b"authorization", b"Bearer " + TOKEN),
                                     (b"content-type", b"application/json")],
    }, events.get, send))
    await wait_until(lambda: studio.workers["voice"].loaded)
    events.put_nowait({"type": "http.disconnect"})
    await task
    assert sent[0]["status"] == 499
    assert not studio.pending
    assert not studio.workers["voice"].loaded
    assert not studio.lane.locked()


STILL = b"\x89PNG\r\n\x1a\n" + b"still" * 100


@pytest.mark.parametrize("special", [False, True])
async def test_video_note_from_a_fresh_still(studio, special):
    payload = {"text": "hello", "special": special, "still": base64.b64encode(STILL).decode()}
    async with client(studio) as http:
        response = await http.post("/v1/video_note", json=payload)
        assert response.status_code == 200 and response.content == b"fake"


@pytest.mark.parametrize("still", [
    "not base64!", base64.b64encode(b"GIF89a").decode(), base64.b64encode(b"\x89PNG\r\n\x1a\n" + bytes(3 * 1024**2)).decode(),
])
async def test_a_bad_still_is_refused(studio, still):
    async with client(studio) as http:
        assert (await http.post("/v1/video_note", json={"text": "hello", "still": still})).status_code == 422


async def test_only_a_video_note_takes_a_big_body(studio):
    big = {"content": "x" * (64 * 1024), "headers": {"content-type": "application/json"}}
    async with client(studio) as http:
        assert (await http.post("/v1/image", **big)).status_code == 413
        assert (await http.post("/v1/video_note", **big)).status_code == 422  # read in full, then not valid JSON


async def test_stt_endpoint_returns_503_when_unconfigured(studio):
    cfg = studio.config.model_copy(update={"workers": studio.config.workers.model_copy(update={"stt": None})})
    no_stt = Studio(cfg, studio.sample)
    try:
        async with client(no_stt) as http:
            health = await http.get("/v1/health")
            assert health.status_code == 200 and health.json()["stt"] is False
            response = await http.post("/v1/audio/transcriptions", files={"file": ("voice.ogg", b"ogg", "audio/ogg")})
            assert response.status_code == 503 and response.json()["error"] == "stt-not-configured"
    finally:
        await no_stt.close()


async def test_stt_endpoint_transcribes_and_validates(studio):
    async with client(studio) as http:
        health = await http.get("/v1/health")
        assert health.status_code == 200 and health.json()["stt"] is True
        assert (await http.post("/v1/audio/transcriptions", json={"text": "nope"})).status_code == 415
        assert (await http.post("/v1/audio/transcriptions", files={"file": ("empty.ogg", b"", "audio/ogg")})).status_code == 422
        res = await http.post(
            "/v1/audio/transcriptions",
            data={"model": "whisper-1", "language": "en"},
            files={"file": ("voice.ogg", b"ogg-bytes", "audio/ogg")},
        )
        assert res.status_code == 200 and res.json() == {"text": "heard (en)"}
        res_auto = await http.post(
            "/v1/audio/transcriptions",
            files={"file": ("clip.m4a", b"m4a-bytes", "audio/mp4")},
        )
        assert res_auto.status_code == 200 and res_auto.json() == {"text": "heard (auto)"}


def note(marker):
    """A video note whose still tells the fake worker how to fail."""
    still = b"\x89PNG\r\n\x1a\n" + marker.encode()
    return {"text": "hello", "still": base64.b64encode(still).decode()}


async def problems(http):
    return (await http.get("/v1/health")).json()["problems"]


async def test_health_holds_a_kinds_last_failure_until_it_next_works(studio, caplog):
    caplog.set_level("INFO", logger="studio")
    async with client(studio) as http:
        assert await problems(http) == {}
        response = await http.post("/v1/video_note", json=note("no-face"))
        assert (response.status_code, response.json()) == (503, {"error": "worker-failed"})
        assert await problems(http) == {"video": "no-face-in-clip"}
        assert "outcome=worker-failed reason=no-face-in-clip where=Failure at flash_worker.py:12" in caplog.text
        # Refused during the restart backoff: nothing new failed, so the reason stays.
        assert (await http.post("/v1/video_note", json={"text": "hello"})).status_code == 503
        assert await problems(http) == {"video": "no-face-in-clip"}
        assert (await http.post("/v1/voice", json={"text": "hello"})).status_code == 200
        assert await problems(http) == {"video": "no-face-in-clip"}
        studio.workers["video"].retry_at = 0
        assert (await http.post("/v1/video_note", json={"text": "hello"})).status_code == 200
        assert await problems(http) == {}


@pytest.mark.parametrize("payload", [note("bad-code"), {"text": "crash"}])
async def test_only_fixed_codes_reach_health(studio, payload, caplog):
    caplog.set_level("INFO", logger="studio")
    async with client(studio) as http:
        assert (await http.post("/v1/video_note", json=payload)).status_code == 503
        # A crash in the voice worker is the voice kind's failure, whichever job asked for it.
        kind = "voice" if payload["text"] == "crash" else "video"
        assert await problems(http) == {kind: "worker-failed"}
        assert "where=None" in caplog.text and "the words spoken" not in caplog.text


async def test_one_bad_render_is_forgotten_after_a_day_but_a_worker_that_cannot_start_is_not(studio, monkeypatch):
    async with client(studio) as http:
        await http.post("/v1/video_note", json=note("no-face"))
        later = time.monotonic() + 24 * 3600 + 1
        studio.workers["image"].report("face-check-failed", lasting=True)
        assert set(await problems(http)) == {"video", "image"}
        monkeypatch.setattr("studio_service.process.time.monotonic", lambda: later)
        assert await problems(http) == {"image": "face-check-failed"}


async def test_a_second_bad_clip_in_a_row_is_more_than_one_bad_clip(studio):
    async with client(studio) as http:
        for expected in ("no-face-in-clip", "no-face-in-any-clip", "no-face-in-any-clip"):
            studio.workers["video"].retry_at = 0
            await http.post("/v1/video_note", json=note("no-face"))
            assert await problems(http) == {"video": expected}


async def test_a_worker_that_cannot_start_stays_reported_until_it_starts(studio):
    worker = studio.workers["video"]
    worker.report("face-check-failed", lasting=True)
    worker.report("worker-failed")  # an encode failed meanwhile: not the thing to fix
    assert worker.current_problem == "face-check-failed"
    await worker.start()
    assert worker.current_problem is None


def worker_script(folder, body):
    """A small worker beside its own copy of the protocol, as the real ones are."""
    (folder / "protocol.py").write_text((Path(__file__).parents[1] / "workers" / "protocol.py").read_text())
    script = folder / "worker.py"
    script.write_text(f"from protocol import output_channel, serve\noutput = output_channel()\n{body}\n")
    return script


@pytest.mark.parametrize("body, place", [
    ("import a_library_that_moved", r"ModuleNotFoundError at worker\.py:\d+"),
    ("serve(output, lambda request: [].index(request['text']))", r"ValueError at worker\.py:\d+"),
])
def test_a_worker_says_where_it_failed_and_never_what_was_said(tmp_path, body, place):
    script = worker_script(tmp_path, body)
    ran = subprocess.run([sys.executable, str(script)], input='{"text": "a secret"}\n', capture_output=True, text=True)
    last = json.loads(ran.stdout.splitlines()[-1])
    assert ran.returncode and last["event"] == "error" and set(last) == {"event", "where"}
    assert re.fullmatch(place, last["where"]) and WHERE.fullmatch(last["where"])
    assert "a secret" not in ran.stdout


def test_a_failure_inside_a_library_names_the_workers_own_line(tmp_path):
    script = worker_script(tmp_path, "import subprocess; subprocess.run(['false'], check=True)")
    ran = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
    assert json.loads(ran.stdout)["where"] == "CalledProcessError at worker.py:3"


async def test_a_worker_that_fails_its_own_check_reports_it(config, caplog):
    video = config.workers.video
    broken = video.model_copy(update={"command": [*video.command[:-1], "broken-start"]})
    studio = Studio(config.model_copy(update={
        "workers": config.workers.model_copy(update={"video": broken})}), Memory())
    try:
        await studio.warm()
        assert "warm=video outcome=WorkerError where=Failure at flash_worker.py:12" in caplog.text
        async with client(studio) as http:
            assert await problems(http) == {"video": "face-check-failed"}
            assert (await http.post("/v1/video_note", json={"text": "hello"})).status_code == 503
            assert await problems(http) == {"video": "face-check-failed"}
    finally:
        await studio.close()


async def test_a_failed_encode_is_a_problem_of_that_kind(studio):
    Path(studio.config.ffmpeg).write_text("#!/bin/sh\nexit 1\n")
    async with client(studio) as http:
        assert (await http.post("/v1/voice", json={"text": "hello"})).status_code == 503
        assert await problems(http) == {"voice": "worker-failed"}


# Anyone whose voice note is transcribed can send a broken file, so it must not read as the studio breaking.
async def test_an_undecodable_upload_is_not_a_problem(studio):
    Path(studio.config.ffmpeg).write_text("#!/bin/sh\nexit 1\n")
    async with client(studio) as http:
        response = await http.post("/v1/audio/transcriptions", files={"file": ("voice.ogg", b"junk", "audio/ogg")})
        assert (response.status_code, response.json()) == (503, {"error": "worker-failed"})
        assert await problems(http) == {}


async def test_low_memory_a_busy_lane_and_eviction_are_not_problems(studio, monkeypatch):
    await studio.warm()
    monkeypatch.setitem(DEADLINES, "voice", 0.5)
    async with client(studio) as http:
        assert (await http.post("/v1/voice", json={"text": "slow"})).status_code == 504
        studio.sample.available = 40 * GIB
        assert (await http.post("/v1/video_note", json={"text": "hello", "special": True})).status_code == 503
        assert not studio.workers["video"].loaded
        assert await problems(http) == {}


# A weaker stand-in once took a flower print for a face, so a video note was a close-up of fabric. No worker may have one.
def test_no_worker_falls_back_to_another_face_detector():
    for source in (Path(__file__).parents[1] / "workers").glob("*.py"):
        text = source.read_text()
        for other in ("CPUFaceHandler", "CascadeClassifier", "haarcascade", "readNetFrom"):
            assert other not in text, f"{source.name} names {other}"
