"""The real face detector and the video worker that crops with it, at the OpenCV version the flash lock installs.

The studio's own environment has no OpenCV, so these are skipped there unless it is added. CI adds it and must run
them: see the studio step in .github/workflows/ci.yml.
"""

import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

if os.environ.get("CI"):  # a skip here would let a broken detector through
    import cv2
    import numpy as np
    from PIL import Image
else:
    cv2 = pytest.importorskip("cv2")
    np = pytest.importorskip("numpy")
    Image = pytest.importorskip("PIL.Image")

STUDIO = Path(__file__).parents[1]
WORKERS = STUDIO / "workers"
sys.path.append(str(WORKERS))
import face  # noqa: E402  (the workers are scripts beside each other, not a package)


def picture():
    return np.array(Image.open(face.TEST_PICTURE).convert("RGB"))


def flowers():
    return picture()[384:]  # below the painting: the print alone


def portrait_of(count):
    """The painting's head `count` times in a row, each the same size."""
    head = picture()[90:330, 300:530]
    return np.concatenate([head] * count, axis=1)


def test_this_is_the_version_the_flash_lock_installs():
    locked = re.search(r"^opencv-python-headless==(\S+)", (STUDIO / "locks/flash.txt").read_text(), re.MULTILINE)[1]
    if os.environ.get("CI"):
        assert locked.startswith(cv2.__version__)


def test_the_model_is_the_pinned_one():
    assert hashlib.sha256(face.MODEL.read_bytes()).hexdigest() == (
        "8f2383e4dd3cfbb4553ea8718107fc0423210dc964f9f4280604804ed2552fa4")


def test_the_one_face_is_found_among_the_flowers():
    face.self_check()
    assert len(face.faces(picture())) == 1
    assert face.faces(flowers()) == []


def test_a_face_that_fills_a_large_picture_is_found():
    close = Image.fromarray(picture()[115:315, 300:500]).resize((1200, 1200))
    (x1, _, x2, _), = face.faces(np.array(close))
    assert x2 - x1 > 400


def test_a_detector_that_cannot_load_raises(monkeypatch):
    def gone(*args, **kwargs):
        raise cv2.error("no such function")

    monkeypatch.setattr(cv2.FaceDetectorYN, "create", gone)
    with pytest.raises(cv2.error):
        face.self_check()


@pytest.mark.parametrize("wrong", [flowers(), portrait_of(2), np.fliplr(picture())])
def test_the_self_check_refuses_anything_but_the_one_face_in_its_place(monkeypatch, tmp_path, wrong):
    Image.fromarray(np.ascontiguousarray(wrong)).save(tmp_path / "wrong.png")
    monkeypatch.setattr(face, "TEST_PICTURE", tmp_path / "wrong.png")
    with pytest.raises(RuntimeError):
        face.self_check()


def test_bystanders_far_behind_do_not_count():
    assert face.main_faces([(0, 0, 100, 130), (200, 0, 230, 40)]) == [(0, 0, 100, 130)]
    assert len(face.main_faces([(0, 0, 100, 130), (200, 0, 270, 90)])) == 2
    assert face.main_faces([]) == []


def test_a_clip_is_faceless_when_most_sampled_frames_are():
    with_face, without = picture(), np.zeros((512, 512, 3), np.uint8)
    assert not face.mostly_faceless([with_face] * 3 + [without] * 2)
    assert face.mostly_faceless([with_face] * 2 + [without] * 3)
    assert face.spread(75, 5) == [7, 22, 37, 52, 67]
    assert face.spread(2, 5) == [0, 1]


# The worker itself, with everything but the detector stubbed: a stand-in for the FlashHead port whose "animation" repeats
# the picture it was given, and turns to noise-free black from the window named in the "lose" file.
STUBS = {
    "mps_adapter.py": "",
    "librosa.py": "def resample(signal, **_):\n    return signal\n",
    "soundfile.py": "import numpy as np\ndef read(path, dtype):\n    return np.zeros(3 * 16000, dtype), 16000\n",
    "torch.py": """
from contextlib import nullcontext
from types import SimpleNamespace
uint8 = None
backends = SimpleNamespace(mps=SimpleNamespace(is_available=lambda: True))
mps = SimpleNamespace(synchronize=lambda: None, empty_cache=lambda: None)
def inference_mode():
    return lambda function: function
""",
    "flash_head/__init__.py": "",
    "flash_head/utils/__init__.py": "",
    "flash_head/src/__init__.py": "",
    "flash_head/utils/facecrop.py": """
def get_scaled_bbox(box, width, height, ratio, image):
    half = (box[2] - box[0]) * ratio / 2
    x, y = (box[0] + box[2]) / 2, (box[1] + box[3]) / 2
    return image.crop((int(max(0, x - half)), int(max(0, y - half)), int(min(width, x + half)), int(min(height, y + half))))
""",
    "flash_head/inference.py": """
from pathlib import Path
import numpy as np
from PIL import Image
ROOT = Path(__file__).parents[1]
state = {"window": 0}

class Frames:
    def __init__(self, array):
        self.array = array
    def __getitem__(self, key):
        return Frames(self.array[key])
    def to(self, _):
        return self
    def cpu(self):
        return self
    def numpy(self):
        return self.array

class Embedding:
    shape = (1, 10000)
    def __getitem__(self, _):
        return self
    def contiguous(self):
        return self

def get_pipeline(**_):
    return object()

def get_infer_params():
    return {"width": 512, "height": 512, "sample_rate": 16000, "tgt_fps": 25, "frame_num": 33, "motion_frames_num": 5}

def get_base_data(pipeline, cond_image_path_or_dir, base_seed, use_face_crop):
    assert not use_face_crop  # the worker has already cropped; the port swallows a failed crop
    image = Image.open(cond_image_path_or_dir).convert("RGB")
    image.save(ROOT / "animated.png")
    state.update(window=0, frame=np.array(image.resize((512, 512))))

def get_audio_embedding(pipeline, signal):
    return Embedding()

def run_pipeline(pipeline, condition):
    lose = ROOT / "lose"
    lost = lose.exists() and state["window"] >= int(lose.read_text())
    state["window"] += 1
    (ROOT / "windows").write_text(str(state["window"]))
    frame = np.zeros_like(state["frame"]) if lost else state["frame"]
    return Frames(np.stack([frame] * 33))
""",
}


@pytest.fixture
def source(tmp_path):
    root = tmp_path / "source"
    for name, text in STUBS.items():
        target = root / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    encoder = tmp_path / "ffmpeg"
    encoder.write_text(f"#!{sys.executable}\nimport sys\nwith open(sys.argv[-1], 'wb') as out:\n"
                       "    out.write(b'clip')\n    while sys.stdin.buffer.read(65536):\n        pass\n")
    encoder.chmod(0o700)
    return root


def render(tmp_path, source, still, fallback=None, workers=WORKERS):
    """Run the worker on one request; the events it answered with and the clip's path."""
    request = {"seed": 1, "audio": str(tmp_path / "voice.wav"), "output": str(tmp_path / "render.mp4")}
    for key, array in (("portrait", still), ("fallback", fallback)):
        if array is not None:
            Image.fromarray(np.ascontiguousarray(array)).save(tmp_path / f"{key}.png")
            request[key] = str(tmp_path / f"{key}.png")
    done = subprocess.run(
        [sys.executable, str(workers / "flash_worker.py"), str(source), "model", "audio-model",
         str(tmp_path / "ffmpeg")], input=json.dumps(request) + "\n", capture_output=True, text=True, timeout=60)
    events = [json.loads(line) for line in done.stdout.splitlines()]
    for event in events:
        if event["event"] == "error":  # the line it came from moves with every edit: only its shape is checked
            assert re.fullmatch(r"\w+ at [\w.]+:\d+", event.pop("where"))
    return events, tmp_path / "render.mp4"


def animated(source):
    return np.array(Image.open(source / "animated.png"))


def test_one_face_is_cropped_to(tmp_path, source):
    events, clip = render(tmp_path, source, picture())
    assert events == [{"event": "ready"}, {"event": "done"}] and clip.exists()
    assert animated(source).shape == (512, 512, 3)
    (x1, _, x2, _), = face.faces(animated(source))
    assert x2 - x1 > 150  # a talking head, not a small face in a field of flowers


def test_a_still_with_no_face_gives_way_to_the_outfits_portrait(tmp_path, source):
    events, _ = render(tmp_path, source, flowers(), fallback=picture())
    assert events[-1] == {"event": "done"}
    assert len(face.faces(animated(source))) == 1


def test_a_still_with_several_faces_is_animated_whole(tmp_path, source):
    events, _ = render(tmp_path, source, portrait_of(2), fallback=picture())
    assert events[-1] == {"event": "done"}
    assert np.array_equal(animated(source), portrait_of(2))


@pytest.mark.parametrize(("lose", "windows"), [(0, 1), (1, 3)])
def test_a_clip_that_lost_the_face_fails_and_leaves_nothing(tmp_path, source, lose, windows):
    (source / "lose").write_text(str(lose))  # from the first window, or after it
    events, clip = render(tmp_path, source, picture())
    assert events == [{"event": "ready"}, {"event": "error", "code": "no-face-in-clip"}]
    assert not clip.exists()
    assert (source / "windows").read_text() == str(windows)  # a bad first window is not rendered on


def test_a_picture_that_never_had_a_face_is_not_checked(tmp_path, source):
    (source / "lose").write_text("0")
    events, clip = render(tmp_path, source, flowers())
    assert events[-1] == {"event": "done"} and clip.exists()


def test_the_worker_does_not_start_when_the_detector_fails_its_check(tmp_path, source):
    workers = tmp_path / "workers"
    shutil.copytree(WORKERS, workers, ignore=shutil.ignore_patterns("__pycache__"))
    Image.fromarray(flowers()).save(workers / face.TEST_PICTURE.name)
    events, _ = render(tmp_path, source, picture(), workers=workers)
    assert events == [{"event": "error", "code": "face-check-failed"}]
