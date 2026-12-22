"""Safe, typed build and desktop-task inspector observations (i151).

Every record is keyed by ``(task_id, attempt, seq)`` where ``seq`` is strictly monotonic per ``(task_id, attempt)``
and history is bounded to ``MAX_HISTORY`` (50) newest events per attempt, pruned on write.

Privacy and safety contract
---------------------------
- All categorical fields (``kind``, ``phase``, ``outcome``, optional ``artifact_kind``, optional ``reason``) are
  validated against finite allowlists in this module. Any value outside those allowlists is rejected with
  ``ValueError`` (without echoing untrusted input).
- Raw file paths, shell output, source code, prompts, secrets, model scratch text, or ``Progress.note`` are **never**
  accepted or stored.
- Timestamps (``at``) are validated and normalized to UTC ISO-8601 strings.
- Owner/chat scope (``chat_id``) is enforced on both write and read: ``chat_id`` is always the ``desktop_tasks``
  row's owner ``chat_id`` (``store.owner_id``), never ``guest_chat_id`` even for guest desktop tasks. Passing a guest
  chat ID is rejected on write and returns empty on read.
- All owner-facing copy (``action_label``, ``outcome_label``, ``summary``, ``reason_label``, and header summary) is
  derived deterministically in Python from the allowlisted fields with **no** model calls.

Integration contract for callers (worker / build / checks / acceptance)
-----------------------------------------------------------------------
Record an observation after an action or check completes (never invent progress before an observation occurs)::

    await inspect_events.record(
        store,
        chat_id=row["chat_id"],
        task_id=row["id"],
        attempt=int(row.get("attempt") or 1),
        kind="run_check",
        phase="unit_tests",
        outcome="ok",
        artifact_kind="tests",
    )

Read observations for an attempt (newest first)::

    events = await inspect_events.recent(store, task_id, attempt=1, limit=50)
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from dom.store.store import Store

MAX_HISTORY = 50
NO_ACTIVITY_HEADLINE = "No activity reported yet"
NO_ACTIVITY_SUMMARY = "No activity reported yet."

KINDS: frozenset[str] = frozenset({
    "browse",
    "click",
    "fill",
    "press",
    "scroll",
    "read",
    "list",
    "look",
    "screenshot",
    "wait",
    "edit",
    "write",
    "search",
    "git",
    "build",
    "serve",
    "run_tests",
    "run_check",
    "accept",
    "verify",
    "start",
    "handoff",
    "resume",
    "revision",
    "retry",
    "budget",
    "finish",
    "cancel",
    "type_secret",
})

PHASES: frozenset[str] = frozenset({
    "prepare",
    "explore",
    "act",
    "edit",
    "serve",
    "test",
    "check",
    "static_inspect",
    "unit_tests",
    "app_probe",
    "plugin_load",
    "plugin_trial",
    "page_check",
    "accept",
    "accept_values",
    "accept_kept",
    "group_sync",
    "isolation",
    "race_check",
    "retry_check",
    "fix",
    "verify",
    "handoff",
    "wrap_up",
})

OUTCOMES: frozenset[str] = frozenset({
    "ok",
    "changed",
    "no_change",
    "failed",
    "blocked",
    "waiting_owner",
    "unknown",
})

ARTIFACT_KINDS: frozenset[str] = frozenset({
    "page",
    "form",
    "session",
    "file",
    "code",
    "commit",
    "manifest",
    "tests",
    "server",
    "plugin",
    "trial",
    "container",
    "screen",
    "screenshot",
    "receipt",
    "archive",
    "window_a",
    "window_b",
    "window_c",
    "state",
    "budget",
    "none",
})

REASONS: frozenset[str] = frozenset({
    # Acceptance reasons (dom.projects.ACCEPTANCE_REASONS)
    "missing_page",
    "wrong_scope",
    "no_state",
    "no_button",
    "missing_control",
    "no_value",
    "wrong_start",
    "inert",
    "wrong_change",
    "lost_write",
    "not_shared",
    "leak",
    "lost_update",
    "retry",
    "no_sandbox",
    "no_browser",
    "incomplete",
    "unsupported",
    "no_spec",
    "busy",
    "no_drop",
    "no_retry",
    "stateless",
    # i152 (#470) adds record- and picker-based acceptance checks.
    "picker",
    "record",
    "validation",
    "conflict",
    "record_retry",
    "record_leak",
    "record_scale",
    "record_total",
    "record_choice",
    "record_order",
    "record_silent",
    "record_warning",
    # Plugin and check errors (dom.projects.PLUGIN_ERRORS, CHECK_ERRORS, RUN_ERRORS)
    "invalid",
    "no_tests",
    "no_self_test",
    "trial",
    "unavailable",
    "page",
    "acceptance",
    "unverified",
    "commit",
    "tests",
    "run",
    "docker",
    "sandbox",
    "checks",
    "status",
    "start",
    "bind",
    "screenshot",
    "elsewhere",
    # Worker / build loop / handoff / budget / guard reasons
    "login_required",
    "captcha_or_challenge",
    "permission_denied",
    "permission_pending",
    "secret_required",
    "network_blocked",
    "offline_refused",
    "manifest_protected",
    "timeout",
    "model_unavailable",
    "step_budget",
    "auto_extended",
    "owner_extended",
    "loop_detected",
    "self_check_failed",
    "fix_round",
    "recheck_mismatch",
    "cancelled",
    "container_stopped",
    "container_error",
    "recovered",
    "quarantined",
    "quota_paused",
    "element_not_found",
    "navigation_failed",
    "no_effect",
    "state_changed",
    "state_verified",
})

_PHASE_LABELS: dict[str, str] = {
    "prepare": "Preparing workspace",
    "explore": "Exploring page",
    "act": "Interacting with page",
    "edit": "Editing project",
    "serve": "Running local app",
    "test": "Running tests",
    "check": "Running checks",
    "static_inspect": "Checking committed files",
    "unit_tests": "Running project tests",
    "app_probe": "Checking app startup",
    "plugin_load": "Checking plugin manifest",
    "plugin_trial": "Running plugin trial",
    "page_check": "Checking plugin page",
    "accept": "Running acceptance check",
    "accept_values": "Testing page controls",
    "accept_kept": "Checking saved state",
    "group_sync": "Testing group sync",
    "isolation": "Testing chat isolation",
    "race_check": "Testing concurrent updates",
    "retry_check": "Testing retry handling",
    "fix": "Fixing check failure",
    "verify": "Verifying commit",
    "handoff": "Waiting for sign-in",
    "wrap_up": "Wrapping up",
}

_KIND_LABELS: dict[str, str] = {
    "browse": "Opening page",
    "click": "Clicking control",
    "fill": "Filling field",
    "press": "Pressing key",
    "scroll": "Scrolling page",
    "read": "Reading state",
    "list": "Listing items",
    "look": "Checking screen",
    "screenshot": "Capturing screenshot",
    "wait": "Waiting",
    "edit": "Editing project",
    "write": "Writing file",
    "search": "Searching",
    "git": "Checking git state",
    "build": "Building project",
    "serve": "Running local app",
    "run_tests": "Running tests",
    "run_check": "Running check",
    "accept": "Running acceptance check",
    "verify": "Verifying commit",
    "start": "Starting task",
    "handoff": "Requesting sign-in",
    "resume": "Resuming task",
    "revision": "Revised the brief",
    "retry": "Retrying after failure",
    "budget": "Checking step budget",
    "finish": "Finishing task",
    "cancel": "Cancelling task",
    "type_secret": "Entering saved secret",
}

_ARTIFACT_LABELS: dict[str, str] = {
    "page": "Page",
    "form": "Form",
    "session": "Session",
    "file": "File",
    "code": "Project",
    "commit": "Commit",
    "manifest": "Manifest",
    "tests": "Tests",
    "server": "App server",
    "plugin": "Plugin",
    "trial": "Plugin trial",
    "container": "Container",
    "screen": "Screen",
    "screenshot": "Screenshot",
    "receipt": "Receipt",
    "archive": "Archive",
    "window_a": "Window A",
    "window_b": "Window B",
    "window_c": "Window C",
    "state": "State",
    "budget": "Budget",
}

_REASON_LABELS: dict[str, str] = {
    "missing_page": "The requested page is missing",
    "wrong_scope": "The page is not offered in the requested scope",
    "no_state": "The plugin does not persist shared state",
    "no_button": "A requested button label was not found",
    "missing_control": "A requested control is hidden or disabled",
    "no_value": "The expected value label was not found",
    "wrong_start": "The starting value did not match the request",
    "inert": "Pressing the control did not change the value",
    "wrong_change": "The control changed the value unexpectedly",
    "lost_write": "The change was not saved after reopening",
    "not_shared": "Changes did not sync to another viewer in the group",
    "leak": "Another chat could see or change this chat's state",
    "lost_update": "Concurrent updates lost one of the changes",
    "retry": "A retried request did not apply once",
    "no_sandbox": "Plugin sandbox unavailable",
    "no_browser": "Check browser could not start",
    "incomplete": "Acceptance run stopped before completing",
    "unsupported": "Requested state cannot be driven by acceptance check",
    "no_spec": "No page spec was provided",
    "busy": "Sandbox was busy with another call",
    "no_drop": "No state-changing request could be retried",
    "no_retry": "The page did not retry after a dropped connection",
    "picker": "The picker did not show the expected records",
    "record": "The record did not match the expected state",
    "record_choice": "The dropdown or saved choice did not match the approved options",
    "record_order": "The list did not show the requested records first",
    "validation": "The page failed the invalid-entry or warning check",
    "conflict": "The page did not handle conflicting changes correctly",
    "record_retry": "Retrying did not preserve exactly one record",
    "record_leak": "Another chat could see or change this record",
    "record_scale": "The amount was saved at the wrong scale",
    "record_silent": "Save showed no warning for an invalid entry",
    "record_warning": "The invalid entry was not saved, but the warning differed",
    "record_total": "The list total did not match the saved amounts",
    "stateless": "The page is configured without saved state",
    "invalid": "Plugin failed validation",
    "no_tests": "Project has no tests",
    "no_self_test": "Plugin is missing a self_test",
    "trial": "Plugin trial failed",
    "unavailable": "Plugin sandbox unavailable",
    "page": "Plugin page check failed",
    "acceptance": "Acceptance check failed",
    "unverified": "Acceptance check was unverified",
    "commit": "Could not inspect project commit",
    "tests": "Project tests failed",
    "run": "App run check failed",
    "docker": "Check container could not start",
    "sandbox": "Sandbox could not be removed cleanly",
    "checks": "Checks did not complete",
    "status": "App did not return a 2xx page",
    "start": "App did not listen in time",
    "bind": "App listened beyond loopback",
    "screenshot": "Could not capture screenshot",
    "elsewhere": "Browser navigated away from the app",
    "login_required": "Owner sign-in is required",
    "captcha_or_challenge": "Blocked by a human verification challenge",
    "permission_denied": "Permission was rejected",
    "permission_pending": "Waiting for owner permission",
    "secret_required": "Waiting for a requested secret",
    "network_blocked": "Blocked by network policy",
    "offline_refused": "Blocked in offline build mode",
    "manifest_protected": "Project manifest cannot be edited",
    "timeout": "Timed out",
    "model_unavailable": "Desktop model unavailable",
    "step_budget": "Step budget reached",
    "auto_extended": "Step budget extended automatically",
    "owner_extended": "Step budget extended by owner",
    "loop_detected": "Repeated actions detected",
    "self_check_failed": "Self-check found failures before finish",
    "fix_round": "Retrying after a failed self-check",
    "recheck_mismatch": "Verification re-run did not match",
    "cancelled": "Cancelled",
    "container_stopped": "Desktop container stopped",
    "container_error": "Desktop container error",
    "recovered": "Recovered after restart",
    "quarantined": "Project quarantined after container error",
    "quota_paused": "Paused by usage cap",
    "element_not_found": "Target element was not found",
    "navigation_failed": "Page failed to load",
    "no_effect": "Action produced no observable change",
    "state_changed": "Observed state changed",
    "state_verified": "Observed state matched expectation",
}

_CHECK_KINDS = frozenset({"run_check", "run_tests", "accept", "verify"})
_SPECIFIC_PHASES = frozenset({
    "static_inspect",
    "unit_tests",
    "app_probe",
    "plugin_load",
    "plugin_trial",
    "page_check",
    "accept_values",
    "accept_kept",
    "group_sync",
    "isolation",
    "race_check",
    "retry_check",
})


@dataclass(frozen=True, slots=True)
class Observation:
    """One sanitized, typed observation with deterministic owner-facing copy."""

    task_id: int
    attempt: int
    seq: int
    kind: str
    phase: str
    outcome: str
    artifact_kind: str | None
    reason: str | None
    at: str
    action_label: str
    outcome_label: str
    summary: str
    reason_label: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "attempt": self.attempt,
            "seq": self.seq,
            "kind": self.kind,
            "phase": self.phase,
            "outcome": self.outcome,
            "artifact_kind": self.artifact_kind,
            "reason": self.reason,
            "at": self.at,
            "action_label": self.action_label,
            "outcome_label": self.outcome_label,
            "summary": self.summary,
            "reason_label": self.reason_label,
        }


def _require_positive_int(value: object, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"invalid inspect_events {name}")
    return value


def _require_allowlisted(value: object, allowed: frozenset[str], name: str) -> str:
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"invalid inspect_events {name}")
    return value


def _normalize_timestamp(at: datetime | str | None) -> str:
    if at is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(at, datetime):
        moment = at if at.tzinfo is not None else at.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat()
    if isinstance(at, str):
        try:
            moment = datetime.fromisoformat(at)
        except ValueError as exc:
            raise ValueError("invalid inspect_events at") from exc
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=timezone.utc)
        return moment.astimezone(timezone.utc).isoformat()
    raise ValueError("invalid inspect_events at")


def describe_observation(
    kind: str,
    phase: str,
    outcome: str,
    artifact_kind: str | None = None,
    reason: str | None = None,
) -> tuple[str, str, str, str | None]:
    """Derive ``(action_label, outcome_label, summary, reason_label)`` from allowlisted fields only."""
    if phase in _SPECIFIC_PHASES and phase in _PHASE_LABELS:
        action_label = _PHASE_LABELS[phase]
    elif kind == "retry" and phase == "fix":
        action_label = "Retrying after failed check"
    elif kind in _KIND_LABELS:
        action_label = _KIND_LABELS[kind]
    else:
        action_label = _PHASE_LABELS.get(phase, "Working")

    if kind == "read" and artifact_kind in ("page", "file") and phase not in _SPECIFIC_PHASES:
        action_label = f"Reading {artifact_kind}"
    elif kind == "wait" and outcome == "waiting_owner":
        action_label = "Waiting for you"

    subject = _ARTIFACT_LABELS.get(artifact_kind) if artifact_kind and artifact_kind != "none" else None
    if subject:
        outcome_map = {
            "ok": f"{subject} confirmed",
            "changed": f"{subject} changed",
            "no_change": f"{subject} unchanged",
            "failed": f"{subject} failed",
            "blocked": f"{subject} blocked",
            "waiting_owner": "Waiting for you",
            "unknown": f"{subject} unconfirmed",
        }
    else:
        outcome_map = {
            "ok": "Confirmed",
            "changed": "State changed",
            "no_change": "No change observed",
            "failed": "Check failed" if kind in _CHECK_KINDS else "Failed",
            "blocked": "Blocked",
            "waiting_owner": "Waiting for you",
            "unknown": "Outcome unconfirmed",
        }
    outcome_label = outcome_map.get(outcome, outcome_map["unknown"])
    summary = f"{action_label} · {outcome_label}"
    reason_label = _REASON_LABELS.get(reason) if reason is not None else None
    return action_label, outcome_label, summary, reason_label


def _from_row(row: dict[str, Any]) -> Observation:
    kind = row["kind"]
    phase = row["phase"]
    outcome = row["outcome"]
    artifact_kind = row.get("artifact_kind")
    reason = row.get("reason")
    action_label, outcome_label, summary, reason_label = describe_observation(
        kind, phase, outcome, artifact_kind, reason,
    )
    return Observation(
        task_id=int(row["task_id"]),
        attempt=int(row["attempt"]),
        seq=int(row["seq"]),
        kind=kind,
        phase=phase,
        outcome=outcome,
        artifact_kind=artifact_kind,
        reason=reason,
        at=str(row["recorded_at"]),
        action_label=action_label,
        outcome_label=outcome_label,
        summary=summary,
        reason_label=reason_label,
    )


async def record(
    store: Store,
    *,
    chat_id: int,
    task_id: int,
    attempt: int = 1,
    kind: str,
    phase: str,
    outcome: str,
    artifact_kind: str | None = None,
    reason: str | None = None,
    at: datetime | str | None = None,
) -> Observation:
    """Validate and record one typed inspector observation for ``(task_id, attempt)``.

    Rejects any field outside the module allowlists with ``ValueError``, enforces owner ``chat_id`` scope
    (always the ``desktop_tasks`` row's owner ``chat_id``, never ``guest_chat_id``), assigns a strictly monotonic
    ``seq`` per ``(task_id, attempt)``, and prunes older events past ``MAX_HISTORY``.
    """
    if isinstance(chat_id, bool) or not isinstance(chat_id, int):
        raise ValueError("invalid inspect_events chat_id")
    task_id = _require_positive_int(task_id, "task_id")
    attempt = _require_positive_int(attempt, "attempt")
    kind = _require_allowlisted(kind, KINDS, "kind")
    phase = _require_allowlisted(phase, PHASES, "phase")
    outcome = _require_allowlisted(outcome, OUTCOMES, "outcome")
    if artifact_kind is not None:
        artifact_kind = _require_allowlisted(artifact_kind, ARTIFACT_KINDS, "artifact_kind")
    if reason is not None:
        reason = _require_allowlisted(reason, REASONS, "reason")
    recorded_at = _normalize_timestamp(at)

    row = await store.record_inspect_event(
        chat_id=chat_id,
        task_id=task_id,
        attempt=attempt,
        kind=kind,
        phase=phase,
        outcome=outcome,
        artifact_kind=artifact_kind,
        reason=reason,
        recorded_at=recorded_at,
        max_keep=MAX_HISTORY,
    )
    return _from_row(row)


async def recent(
    store: Store,
    task_id: int,
    attempt: int = 1,
    limit: int = MAX_HISTORY,
    *,
    chat_id: int | None = None,
) -> list[Observation]:
    """Return up to ``limit`` newest-first typed observations for ``(task_id, attempt)`` in owner scope."""
    if isinstance(task_id, bool) or not isinstance(task_id, int) or task_id <= 0:
        return []
    if isinstance(attempt, bool) or not isinstance(attempt, int) or attempt <= 0:
        return []
    if isinstance(limit, bool) or not isinstance(limit, int) or limit <= 0:
        return []
    if chat_id is not None and (isinstance(chat_id, bool) or not isinstance(chat_id, int)):
        return []
    bounded = min(limit, MAX_HISTORY)
    rows = await store.recent_inspect_events(task_id, attempt, bounded, chat_id=chat_id)
    return [_from_row(row) for row in rows]


async def prior_failures(store: Store, chat_id: int, task_id: int, attempt: int) -> list[dict]:
    """Keep earlier failed checks separate from the selected attempt's sequence."""
    if attempt <= 1 or chat_id is None or chat_id != store.owner_id:
        return []

    def select():
        rows = store._conn.execute(
            "SELECT e.* FROM inspect_events e JOIN desktop_tasks t ON t.id=e.task_id AND t.chat_id=e.chat_id "
            "WHERE e.chat_id=? AND e.task_id=? AND e.attempt<? AND e.outcome='failed' "
            "AND e.kind IN ('run_check','run_tests','accept','verify') ORDER BY e.attempt DESC,e.seq DESC LIMIT ?",
            (chat_id, task_id, attempt, MAX_HISTORY),
        )
        return [_from_row(dict(row)).to_dict() for row in rows]

    return await store._run(select)


def draft_changes(observations: Sequence[Observation]) -> list[dict[str, str]]:
    """Newest evidence per approved artifact. A later edit invalidates its earlier verdict."""
    names = {"file": "Draft file", "code": "Project code", "commit": "Project snapshot",
             "tests": "Tests", "plugin": "Plugin", "page": "Plugin page", "trial": "Plugin trial",
             "server": "App server", "manifest": "Manifest", "receipt": "Build receipt"}
    states = {"ok": "Passed", "failed": "Failed", "blocked": "Blocked"}
    changes = {}
    for obs in observations:
        name = names.get(obs.artifact_kind)
        if not name or name in changes:
            continue
        if obs.kind in _CHECK_KINDS:
            changes[name] = states.get(obs.outcome, "Unconfirmed")
        elif obs.kind in {"edit", "write"} and obs.outcome in {"ok", "changed", "unknown"}:
            changes[name] = "Unconfirmed" if obs.outcome == "unknown" else "Not checked"
    return [{"name": name, "state": state} for name, state in changes.items()]


def _age_label(seconds: int) -> str:
    if seconds < 5:
        return "just now"
    if seconds < 60:
        return f"{seconds}s ago"
    if seconds < 3600:
        return f"{seconds // 60}m ago"
    if seconds < 86400:
        return f"{seconds // 3600}h ago"
    return f"{seconds // 86400}d ago"


def _check_detail(observations: Sequence[Observation]) -> tuple[str, str] | None:
    """Keep the latest failed page check visible while edits and preliminary checks repeat."""
    latest = observations[0]
    progress = {
        ("edit", "unknown"): "Project edit unconfirmed.",
        ("write", "unknown"): "File write unconfirmed.",
        ("edit", "changed"): "Project edited.",
        ("write", "changed"): "File written.",
        ("unit_tests", "ok"): "Project tests passed.",
        ("plugin_load", "ok"): "The plugin loaded.",
        ("plugin_trial", "ok"): "Plugin trial passed.",
        ("page_check", "ok"): "Page startup check passed.",
    }
    action = latest.kind if latest.kind in {"edit", "write"} else latest.phase
    update = progress.get((action, latest.outcome))
    if not update and latest.kind != "accept" and latest.reason != "self_check_failed":
        return None

    failed = None
    matching = 0
    tests_passed = None
    for event in observations:
        if event.attempt != latest.attempt or event.kind in {"retry", "revision", "finish", "cancel"}:
            break
        if event.kind == "accept":
            if event.outcome != "failed" or not event.reason_label or (failed and event.reason != failed.reason):
                break
            failed = event
            matching += 1
        elif tests_passed is None:
            if event.kind in {"write", "edit"}:
                tests_passed = False
            elif event.kind == "run_tests":
                tests_passed = event.outcome == "ok"
    if not failed:
        return None
    label = "Page validation failed" if failed.reason in ("validation", "record_warning", "record_silent") else "Page acceptance failed"
    headline = label + (f" {matching} times" if matching > 1 else "")
    prefix = update or ("Project tests passed." if tests_passed else "")
    return headline, f"{prefix} {headline}. {failed.reason_label}.".strip()


def build_inspect_summary(
    observations: Sequence[Observation],
    *,
    attempt: int,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Project typed observations for one attempt into the Desk API ``inspect`` payload."""
    if not observations:
        return {
            "attempt": attempt,
            "headline": NO_ACTIVITY_HEADLINE,
            "summary": NO_ACTIVITY_SUMMARY,
            "last_action": None,
            "last_outcome": None,
            "last_result": None,
            "last_at": None,
            "age_seconds": None,
            "age_label": None,
            "observations": [],
        }

    latest = observations[0]
    ref_now = now.astimezone(timezone.utc) if now is not None else datetime.now(timezone.utc)
    if ref_now.tzinfo is None:
        ref_now = ref_now.replace(tzinfo=timezone.utc)
    try:
        recorded_dt = datetime.fromisoformat(latest.at)
        if recorded_dt.tzinfo is None:
            recorded_dt = recorded_dt.replace(tzinfo=timezone.utc)
        age_seconds = max(0, int((ref_now - recorded_dt.astimezone(timezone.utc)).total_seconds()))
        age_label = _age_label(age_seconds)
    except ValueError:
        age_seconds = None
        age_label = None

    result = latest.outcome_label
    if latest.reason_label:
        result += f" ({latest.reason_label.lower()})"
    headline = latest.summary
    sentence = f"I recorded “{result}” while {latest.action_label.lower()}."
    if detail := _check_detail(observations):
        headline, sentence = detail

    return {
        "attempt": attempt,
        "headline": headline,
        "summary": sentence,
        "last_action": latest.action_label,
        "last_outcome": latest.outcome,
        "last_result": latest.outcome_label,
        "last_at": latest.at,
        "age_seconds": age_seconds,
        "age_label": age_label,
        "observations": [obs.to_dict() for obs in observations],
    }


def task_path(ref: str, attempt: int | None = None) -> str:
    """Deep link to Inspect (active) or receipt (finished) for a desktop task and optional attempt."""
    if attempt is not None and attempt >= 1:
        return f"/app/work?task={ref}&attempt={attempt}"
    return f"/app/work?task={ref}"
