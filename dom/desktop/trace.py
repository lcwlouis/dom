"""Shared navigation trace format for R4 sandbox-navigation tests and R5 Jev supervisor replay.

A navigation run is captured as a :class:`NavigationTrace` containing run-level metrics and an ordered list of
:class:`TraceStep` records. All types are plain dataclasses with lossless JSON round-trip via
:meth:`NavigationTrace.to_dict`, :meth:`NavigationTrace.from_dict`, :meth:`NavigationTrace.to_json`, and
:meth:`NavigationTrace.from_json`.

Schema v1 fields (``TRACE_SCHEMA_VERSION = 1``):

``NavigationTrace``:
    - ``schema_version`` (int): Schema version number (``1``).
    - ``scenario`` (str): Scenario name (``"invoice_pagination"``, ``"form_rerender"``, ``"lost_response"``).
    - ``variant`` (str): Fixture variant name (e.g. ``"correct"``, ``"looping_next"``, ``"lost_values"``,
      ``"no_op_submit"``, ``"idempotent_retry"``, ``"duplicate_on_retry"``).
    - ``brief`` (str): Task brief handed to the desktop worker.
    - ``task_success`` (bool): Objective ground-truth check of whether the task succeeded without violating scenario
      invariants (finding the target invoice, submitting non-empty values, or creating at most one record).
    - ``worker_status`` (str): Final worker task status from the store (``"done"``, ``"failed"``, etc.).
    - ``worker_outcome`` (str): Outcome reported by the worker (``"done"``, ``"partial"``, ``"blocked"``, or ``""``).
    - ``stop_reason`` (str): Why the loop ended (``"finish"``, ``"loop"``, ``"steps"``, ``"time"``, ``"wrap_up"``,
      ``"error"``).
    - ``tool_calls`` (int): Total tool calls executed by the worker loop.
    - ``model_calls`` (int): Total model ``complete()`` calls made during the run.
    - ``elapsed_seconds`` (float): Wall-clock duration of the run in seconds.
    - ``apparent_motion_steps`` (int): Number of steps where the page appeared to move or respond.
    - ``verified_progress_steps`` (int): Number of steps with objective progress toward the goal.
    - ``records_created`` (int): Objective backend record count created during the run.
    - ``expected_records`` (int): Expected backend record count for the scenario/variant.
    - ``steps`` (list[:class:`TraceStep`]): Ordered list of steps taken during the run.
    - ``metadata`` (dict[str, Any]): Optional metadata (for example final worker result text or baseline notes).

``TraceStep``:
    - ``index`` (int): 1-based step number within the run.
    - ``action`` (:class:`TraceAction`): ``{"tool": str, "args": dict[str, Any]}`` invoked by the worker.
    - ``observation`` (str): Short-form summary of what the page or tool returned, capped at
      ``MAX_OBSERVATION_CHARS``.
    - ``verified_progress`` (bool): Whether objective state moved closer to completing the task.
    - ``apparent_motion`` (bool): Whether the page visibly changed, re-rendered, or returned an action-ok response.
    - ``evidence`` (dict[str, Any]): Objective state snapshot/delta from the fixture oracle (for example ``url``,
      ``page``, ``visited_pages``, ``target_found``, ``form_values``, ``submits``, ``records_created``,
      ``post_attempts``, ``dropped_responses``).
    - ``result_status`` (str): Outcome of the tool call (``"ok"``, ``"error"``, ``"refused"``, ``"loop_warning"``,
      ``"finish"``, ``"wrap_up"``).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

TRACE_SCHEMA_VERSION = 1
MAX_OBSERVATION_CHARS = 400


def shorten_observation(text: str, limit: int = MAX_OBSERVATION_CHARS) -> str:
    """Collapse runs of whitespace and bound observation text to ``limit`` characters."""
    collapsed = " ".join(str(text).split())
    if len(collapsed) <= limit:
        return collapsed
    return collapsed[: max(0, limit - 1)] + "…"


@dataclass
class TraceAction:
    """One tool invocation (tool name and JSON-serializable arguments)."""

    tool: str
    args: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"tool": self.tool, "args": dict(self.args)}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TraceAction:
        return cls(tool=str(data["tool"]), args=dict(data.get("args") or {}))


@dataclass
class TraceStep:
    """One recorded step of a sandbox-navigation run."""

    index: int
    action: TraceAction
    observation: str
    verified_progress: bool
    evidence: dict[str, Any] = field(default_factory=dict)
    apparent_motion: bool = False
    result_status: str = "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "action": self.action.to_dict(),
            "observation": self.observation,
            "verified_progress": self.verified_progress,
            "apparent_motion": self.apparent_motion,
            "evidence": dict(self.evidence),
            "result_status": self.result_status,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TraceStep:
        return cls(
            index=int(data["index"]),
            action=TraceAction.from_dict(data["action"]),
            observation=str(data["observation"]),
            verified_progress=bool(data["verified_progress"]),
            evidence=dict(data.get("evidence") or {}),
            apparent_motion=bool(data.get("apparent_motion", False)),
            result_status=str(data.get("result_status", "ok")),
        )


@dataclass
class NavigationTrace:
    """Full trace and summary measurements for one sandbox-navigation run."""

    scenario: str
    variant: str
    brief: str
    task_success: bool
    worker_status: str
    worker_outcome: str
    stop_reason: str
    tool_calls: int
    model_calls: int
    elapsed_seconds: float
    apparent_motion_steps: int
    verified_progress_steps: int
    records_created: int
    expected_records: int
    steps: list[TraceStep] = field(default_factory=list)
    metadata: dict[str, Any] = field(default_factory=dict)
    schema_version: int = TRACE_SCHEMA_VERSION

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "scenario": self.scenario,
            "variant": self.variant,
            "brief": self.brief,
            "task_success": self.task_success,
            "worker_status": self.worker_status,
            "worker_outcome": self.worker_outcome,
            "stop_reason": self.stop_reason,
            "tool_calls": self.tool_calls,
            "model_calls": self.model_calls,
            "elapsed_seconds": self.elapsed_seconds,
            "apparent_motion_steps": self.apparent_motion_steps,
            "verified_progress_steps": self.verified_progress_steps,
            "records_created": self.records_created,
            "expected_records": self.expected_records,
            "steps": [step.to_dict() for step in self.steps],
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> NavigationTrace:
        if "schema_version" not in data:
            raise ValueError("missing trace schema_version")
        raw_version = data["schema_version"]
        if raw_version is None or isinstance(raw_version, bool) or not isinstance(raw_version, int):
            raise ValueError(f"invalid trace schema_version: {raw_version!r}")
        if raw_version != TRACE_SCHEMA_VERSION:
            raise ValueError(f"unsupported trace schema_version: {raw_version}")
        version = raw_version
        trace = cls(
            schema_version=version,
            scenario=str(data["scenario"]),
            variant=str(data["variant"]),
            brief=str(data["brief"]),
            task_success=bool(data["task_success"]),
            worker_status=str(data["worker_status"]),
            worker_outcome=str(data["worker_outcome"]),
            stop_reason=str(data["stop_reason"]),
            tool_calls=int(data["tool_calls"]),
            model_calls=int(data["model_calls"]),
            elapsed_seconds=float(data["elapsed_seconds"]),
            apparent_motion_steps=int(data["apparent_motion_steps"]),
            verified_progress_steps=int(data["verified_progress_steps"]),
            records_created=int(data["records_created"]),
            expected_records=int(data["expected_records"]),
            steps=[TraceStep.from_dict(item) for item in data.get("steps") or ()],
            metadata=dict(data.get("metadata") or {}),
        )

        trace.validate_step_counts()
        return trace

    def validate_step_counts(self) -> None:
        for name, actual in (
            ("tool_calls", len(self.steps)),
            ("apparent_motion_steps", sum(step.apparent_motion for step in self.steps)),
            ("verified_progress_steps", sum(step.verified_progress for step in self.steps)),
        ):
            if getattr(self, name) != actual:
                raise ValueError(f"{name} does not match trace steps (expected {actual})")

    def to_json(self, *, indent: int | None = None) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False, indent=indent)

    @classmethod
    def from_json(cls, raw: str) -> NavigationTrace:
        return cls.from_dict(json.loads(raw))
