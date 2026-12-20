"""The compatibility probes' outcome classes and result rows (spec §5).

The probes themselves run in `dom.bench.drivers.probes`; this module only reads what they recorded. Each probe result is
a row `{id, probe, state, outcome, pass, hard, owner, hint, detail}`. `pass` is True, False, or None for information
that neither passes nor fails (an indeterminate answer, a refusal that could not be forced); `hard` rows are the probes'
hard gates. `detail` holds statuses, token counts and timings, never what the model wrote.
"""

from __future__ import annotations

import json
import re
from typing import Any

from dom.adapters import KNOWN_EFFORTS, ListedModel, adapter_for
from dom.bench.transport import CallRecord
from dom.effort import LEVELS, MEASURE_TOKENS

FINGERPRINT = "compat.fingerprint"
SETTINGS_TEST = "compat.settings-test"
EFFORT_MEASURE = "compat.effort-measure"
EFFORT_STALE = "compat.effort-stale"
DOCTOR_ONLINE = "compat.doctor-online"
IMAGE_PROBE = "compat.image-probe"
SELFTEST_PICTURE = "compat.selftest-picture"
PROBES = (FINGERPRINT, SETTINGS_TEST, EFFORT_MEASURE, EFFORT_STALE, DOCTOR_ONLINE, IMAGE_PROBE, SELFTEST_PICTURE)

# The statuses `dom.modalities.probe_image` learns nothing from (D14): the key, the bill, the model's absence, a timeout.
MEDIA_INDETERMINATE = (401, 402, 403, 404, 408, 429)
_REFUSED_STEP = re.compile(r"effort \S+ refused")  # dom.llm.ChatClient._post's step for a refused level

_TEST_HINT = "dom.web.model_settings._probe: TEST_TIMEOUT (8 s) and PROBE_TOKENS / REASONING_PROBE_TOKENS bound the Test"
_SERVER_HINT = "the server's launch flags: the dashboard Test got an error status or no usable reply"
_REFUSAL_HINT = "dom/llm.py::_effort_refused: the 400 names no effort, thinking or reasoning field"
_CANARY_HINT = "dom.effort.measure keeps every level the server answers; this server takes a made-up level too"
_IMAGE_HINT = "dom.modalities.PROBE_TOKENS: the probe ran out of tokens while thinking"
_PICTURE_HINT = "dom.selftest.PICTURE_TOKENS: the picture check ran out of tokens while thinking"
_DOCTOR_HINT = "dom.doctor._model: the endpoint did not answer its one-token health request"

# (probe, outcome) -> (pass, hard, owner, hint)
OUTCOMES: dict[tuple[str, str], tuple[bool | None, bool, str, str]] = {
    (SETTINGS_TEST, "pass"): (True, True, "dom", _TEST_HINT),
    (SETTINGS_TEST, "cold-slow"): (True, True, "dom", _TEST_HINT),
    (SETTINGS_TEST, "timeout"): (False, True, "dom", _TEST_HINT),
    (SETTINGS_TEST, "error-status"): (False, True, "server", _SERVER_HINT),
    (SETTINGS_TEST, "error"): (False, True, "server", _SERVER_HINT),
    (SETTINGS_TEST, "not-forceable"): (None, False, "dom", _TEST_HINT),
    (EFFORT_MEASURE, "measured"): (None, False, "dom", "dom.effort.measure"),
    (EFFORT_MEASURE, "validated"): (True, False, "server", _CANARY_HINT),
    (EFFORT_MEASURE, "unvalidated"): (False, False, "server", _CANARY_HINT),
    (EFFORT_MEASURE, "indeterminate"): (None, False, "server", _CANARY_HINT),
    (EFFORT_STALE, "recognised-refusal"): (True, False, "dom", _REFUSAL_HINT),
    (EFFORT_STALE, "unrecognised-refusal"): (False, False, "dom", _REFUSAL_HINT),
    (EFFORT_STALE, "accepted"): (None, False, "dom", _REFUSAL_HINT),
    (EFFORT_STALE, "indeterminate"): (None, False, "dom", _REFUSAL_HINT),
    (EFFORT_STALE, "not-forceable"): (None, False, "dom", _REFUSAL_HINT),
    (DOCTOR_ONLINE, "ok"): (True, False, "server", _DOCTOR_HINT),
    (DOCTOR_ONLINE, "fail"): (False, False, "server", _DOCTOR_HINT),
    **{(probe, outcome): value for probe, hint in ((IMAGE_PROBE, _IMAGE_HINT), (SELFTEST_PICTURE, _PICTURE_HINT))
       for outcome, value in {
           "answered-yes": (True, False, "model", hint),
           "answered-no": (None, False, "model", hint),
           "exhausted": (False, False, "dom", hint),
           "unsupported": (None, False, "server", hint),
           "indeterminate": (None, False, "server", hint),
       }.items()},
}


def row(probe: str, outcome: str, *, state: str = "", detail: dict | None = None) -> dict:
    passed, hard, owner, hint = OUTCOMES[probe, outcome]
    return {
        "id": f"{probe}.{state}" if state else probe, "probe": probe, "state": state, "outcome": outcome,
        "pass": passed, "hard": hard, "owner": owner, "hint": hint, "detail": detail or {},
    }


def hard_failures(rows: list[dict]) -> list[dict]:
    """The rows that fail a probe's hard gate."""
    return [each for each in rows if each["hard"] and each["pass"] is False]


# ---- the fingerprint's isolation rule -----------------------------------------------------------------------------


def isolation(served: list[str], model: str, production_name: str) -> str | None:
    """Why a run may not start (D2), or None: a candidate under its own name needs the production name gone from the
    listing (so the real bots' requests get a 404 and go to their fallback) and its own name served."""
    if model == production_name:
        return None
    if production_name in served:
        return "the production name is still served"
    if model not in served:
        return "the candidate's name is not served"
    return None


# ---- the settings Test --------------------------------------------------------------------------------------------


def test_failure(error: str | None, records: list[CallRecord]) -> str:
    """The class of a failed dashboard Test: `timeout`, `error-status` (the server answered with an error), or `error`."""
    if error and "timed out" in error:
        return "timeout"
    if any(record.status not in (None, 200) for record in records):
        return "error-status"
    return "error"


def request_rows(records: list[CallRecord]) -> list[dict]:
    """Statuses and token caps of the requests a probe made, for its detail."""
    return [{"status": record.status, "max_tokens": _body(record).get("max_tokens"),
             "effort": _body(record).get("reasoning_effort")} for record in records]


# ---- measuring levels and the stale listing -------------------------------------------------------------------------


def level_rows(records: list[CallRecord], kept: tuple[str, ...]) -> list[dict]:
    """Per measured level: status, reasoning tokens, whether the reply hit `MEASURE_TOKENS`, latency, kept or not."""
    rows = []
    for record in records:
        level = _body(record).get("reasoning_effort")
        usage = (_payload(record) or {}).get("usage") or {}
        details = usage.get("completion_tokens_details") if isinstance(usage, dict) else None
        output = usage.get("completion_tokens") if isinstance(usage, dict) else None
        rows.append({
            "level": level, "status": record.status,
            "reasoning_tokens": details.get("reasoning_tokens") if isinstance(details, dict) else None,
            "capped": isinstance(output, int) and output >= MEASURE_TOKENS,
            "latency_ms": record.chunks[-1][0] if record.chunks else None, "kept": level in kept,
        })
    return rows


def level_map(base_url: str, model: str, kept: tuple[str, ...]) -> dict[str, str | None]:
    """What off, light and deep send once `kept` is stored, as `Adapter.turn_effort` maps them."""
    listed = ListedModel(model, model, any(level != "none" for level in kept), kept) if kept else None
    adapter = adapter_for(base_url)
    return {level: adapter.turn_effort(level, listed, model) if listed else None for level in LEVELS}


def controlled_listing(kept: tuple[str, ...]) -> tuple[str, ...] | None:
    """A stale listing built to force a refusal: `none` plus the lowest level above off the candidate did not keep
    (light maps to it, off to `none`). None when it kept every level: no refusal can be built."""
    missing = [level for level in KNOWN_EFFORTS if level != "none" and level not in kept]
    return ("none", missing[0]) if missing else None


def stale_outcome(records: list[CallRecord], steps: list[str], answered: bool) -> str:
    """One stale-listing call: a 400 Dom recognised and retried without effort, one it missed, the level accepted, or
    nothing learned (another error, a timeout, a failed retry)."""
    if not records:
        return "indeterminate"
    if records[0].status == 400:
        if any(_REFUSED_STEP.fullmatch(step) for step in steps):
            return "recognised-refusal" if answered else "indeterminate"
        return "unrecognised-refusal"
    return "accepted" if answered and records[0].status == 200 else "indeterminate"


# ---- the image probes ---------------------------------------------------------------------------------------------


def media_outcome(record: CallRecord | None) -> str:
    """The class of an image probe, from the recorded response of the call it made: `answered-yes` (it named red),
    `answered-no`, `exhausted` (no content, finish_reason `length`), `unsupported` (a 4xx refusing the image), or
    `indeterminate` (a timeout, a 5xx, or a status `probe_image` learns nothing from)."""
    if record is None or record.status is None:
        return "indeterminate"
    if record.status != 200:
        refused = 400 <= record.status < 500 and record.status not in MEDIA_INDETERMINATE
        return "unsupported" if refused else "indeterminate"
    payload = _payload(record)
    try:
        choice = payload["choices"][0]
        content = choice["message"].get("content")
    except (TypeError, KeyError, IndexError, AttributeError):
        return "indeterminate"
    text = content.strip() if isinstance(content, str) else ""
    if "red" in text.lower():
        return "answered-yes"
    if not text and choice.get("finish_reason") == "length":
        return "exhausted"
    return "answered-no"


def _body(record: CallRecord) -> dict:
    return record.body if isinstance(record.body, dict) else {}


def _payload(record: CallRecord) -> Any:
    """A plain JSON response body, or None (a stream, an error page, nothing)."""
    data = b"".join(piece for _, piece in record.chunks)
    try:
        return json.loads(data) if data else None
    except ValueError:
        return None
