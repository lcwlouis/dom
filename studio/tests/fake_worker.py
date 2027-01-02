import json
from pathlib import Path
import sys
import time

kind = sys.argv[1]


def fail(code, where="Failure at flash_worker.py:12"):
    print(json.dumps({"event": "error", "code": code, "where": where}), flush=True)
    sys.exit(1)


if kind == "broken-start":  # a worker whose own check fails before it is ready
    fail("face-check-failed")
print('{"event":"ready"}', flush=True)
for line in sys.stdin:
    request = json.loads(line)
    text = request.get("text")
    if text == "slow":
        time.sleep(60)
    if text == "crash":
        sys.exit(1)
    if kind == "image":
        assert request["size"] == 768
        assert request["portrait"].endswith("portrait.png")
        assert request["turnaround"].endswith("turnaround.png")
        assert "Keep the same outfit" in request["prompt"]
    if kind in ("video", "special"):
        if request["portrait"].endswith("still.png"):
            still = Path(request["portrait"]).read_bytes()
            assert still.startswith(b"\x89PNG")
        else:
            assert request["portrait"].endswith("portrait.png")
        assert Path(request["audio"]).read_bytes() == b"fake"
        if request["portrait"].endswith("still.png"):  # the outfit's portrait comes along, for a still with no face
            assert request["fallback"].endswith("portrait.png")
        else:
            assert "fallback" not in request
        if request["portrait"].endswith("still.png"):
            if b"no-face" in still:
                fail("no-face-in-clip")
            if b"bad-code" in still:  # not one of the fixed codes
                fail("/private/path: the words spoken", "ValueError: the words spoken")
    if kind == "stt":
        assert Path(request["audio"]).read_bytes() == b"fake"
        lang = request.get("language") or "auto"
        Path(request["output"]).write_text(f"heard ({lang})", encoding="utf-8")
        print('{"event":"done"}', flush=True)
        continue
    Path(request["output"]).write_bytes(b"fake")
    print('{"event":"done"}', flush=True)
