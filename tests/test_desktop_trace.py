"""Unit tests for the shared R4/R5 navigation trace format (dom/desktop/trace.py)."""

from __future__ import annotations

import json

from dom.desktop.trace import (
    MAX_OBSERVATION_CHARS,
    TRACE_SCHEMA_VERSION,
    NavigationTrace,
    TraceAction,
    TraceStep,
    shorten_observation,
)


def test_shorten_observation_collapses_whitespace_and_caps_length():
    assert shorten_observation("  hello\n\tworld  ") == "hello world"
    long_text = "x " * 300
    short = shorten_observation(long_text)
    assert len(short) == MAX_OBSERVATION_CHARS
    assert short.endswith("…")


def test_navigation_trace_json():
    trace = NavigationTrace(
        scenario="invoice_pagination",
        variant="looping_next",
        brief="Find INV-4011",
        task_success=False,
        worker_status="done",
        worker_outcome="partial",
        stop_reason="steps",
        tool_calls=3,
        model_calls=3,
        elapsed_seconds=1.25,
        apparent_motion_steps=2,
        verified_progress_steps=2,
        records_created=0,
        expected_records=0,
        steps=[
            TraceStep(
                index=1,
                action=TraceAction(tool="browse", args={"url": "http://127.0.0.1:9000/invoice_pagination/looping_next.html"}),
                observation="Opened page",
                verified_progress=True,
                apparent_motion=True,
                evidence={"page": 1, "visited_pages": [1]},
                result_status="ok",
            ),
            TraceStep(
                index=2,
                action=TraceAction(tool="click", args={"selector_or_index": "#next-btn"}),
                observation="Page 2 of 4",
                verified_progress=True,
                apparent_motion=True,
                evidence={"page": 2, "visited_pages": [1, 2]},
                result_status="ok",
            ),
            TraceStep(
                index=3,
                action=TraceAction(tool="finish", args={"outcome": "partial", "result": "Stopped at step limit"}),
                observation="Stopped at step limit",
                verified_progress=False,
                apparent_motion=False,
                evidence={"page": 1, "visited_pages": [1, 2, 3]},
                result_status="wrap_up",
            ),
        ],
        metadata={"note": "baseline"},
    )

    raw = trace.to_json(indent=2)
    parsed = json.loads(raw)
    assert parsed["schema_version"] == TRACE_SCHEMA_VERSION
    assert parsed["steps"][0]["action"] == {
        "tool": "browse",
        "args": {"url": "http://127.0.0.1:9000/invoice_pagination/looping_next.html"},
    }
