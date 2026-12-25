"""Offline regression tests for scripts/pac_read_check.py (B062)."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from dom.active_context import canary, picker


def _load_module():
    path = Path(__file__).resolve().parents[1] / "scripts" / "pac_read_check.py"
    spec = importlib.util.spec_from_file_location("pac_read_check_mod", path)
    module = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(module)
    return module


def _fake_config():
    endpoint = SimpleNamespace(api_key_env="TRIAGE_KEY", base_url="https://example.invalid")
    return SimpleNamespace(
        providers=lambda role: [endpoint],
        secret=lambda name: "fake-key",
        active_context=SimpleNamespace(jev_model="fake/jev"),
    )


def _matching_answer(case: dict, question_key: str) -> dict:
    if (top := (case.get("expect_top") or {}).get(question_key)) is not None:
        return {"type": "choice", "choice": top, "confidence": 1.0}
    if (expect := (case.get("expect") or {}).get(question_key)) is not None:
        # Use picker's expected threshold/choice structure.
        if isinstance(expect, str):
            return {"type": "choice", "choice": expect, "confidence": 1.0}
        return {"type": "choice", "choice": next(iter(expect)), "confidence": 1.0}
    return {"type": "choice", "choice": "none", "confidence": 1.0}


def _one_case() -> dict:
    return {
        "kind": "read",
        "text": "heading to dinner",
        "expect_top": {"family": "out"},
    }


def _patch_env(monkeypatch, mod, client_cls, cases=None):
    monkeypatch.setattr(mod, "load_config", lambda home: _fake_config())
    monkeypatch.setattr(mod, "JevClient", client_cls)
    monkeypatch.setattr(canary, "load_cases", lambda: [_one_case()] if cases is None else cases)
    monkeypatch.setattr(
        mod.reading,
        "read_questions",
        lambda families, a, b: {"family": {"type": "choice", "choices": ["out", "home"]}},
    )


async def test_dead_jev_fails_and_prints_errors(monkeypatch, tmp_path, capsys):
    mod = _load_module()

    class DeadJev:
        def __init__(self, *args, **kwargs):
            pass

        async def decide(self, state, questions):
            raise RuntimeError("boom")

    _patch_env(monkeypatch, mod, DeadJev)
    code = await mod.main(tmp_path, runs=1)
    out = capsys.readouterr().out
    assert code != 0
    assert "PASS" not in out
    assert "error" in out.lower()


async def test_alone_call_errors_fail_and_print_count(monkeypatch, tmp_path, capsys):
    mod = _load_module()

    class AloneDeadJev:
        def __init__(self, *args, **kwargs):
            pass

        async def decide(self, state, questions):
            if len(questions) == 1:
                raise RuntimeError("alone failed")
            return {"family": {"type": "choice", "choice": "out", "confidence": 1.0}}

    # Use 2 questions so full call has len > 1 while alone call has len == 1.
    _patch_env(monkeypatch, mod, AloneDeadJev)
    monkeypatch.setattr(
        mod.reading,
        "read_questions",
        lambda families, a, b: {
            "family": {"type": "choice", "choices": ["out", "home"]},
            "other": {"type": "choice", "choices": ["a", "b"]},
        },
    )
    code = await mod.main(tmp_path, runs=1)
    out = capsys.readouterr().out
    assert code != 0
    assert "PASS" not in out
    assert "1 alone" in out or "alone" in out.lower() and "1" in out


async def test_no_read_cases_fails(monkeypatch, tmp_path, capsys):
    mod = _load_module()

    class HealthyJev:
        def __init__(self, *args, **kwargs):
            pass

        async def decide(self, state, questions):
            raise AssertionError("should not be called when there are no cases")

    _patch_env(monkeypatch, mod, HealthyJev, cases=[])
    code = await mod.main(tmp_path, runs=1)
    out = capsys.readouterr().out
    assert code != 0
    assert "PASS" not in out


async def test_healthy_jev_passes_control(monkeypatch, tmp_path, capsys):
    mod = _load_module()

    class HealthyJev:
        def __init__(self, *args, **kwargs):
            pass

        async def decide(self, state, questions):
            return {"family": {"type": "choice", "choice": "out", "confidence": 1.0}}

    _patch_env(monkeypatch, mod, HealthyJev)
    assert picker.choice({"type": "choice", "choice": "out", "confidence": 1.0}) == "out"
    code = await mod.main(tmp_path, runs=1)
    out = capsys.readouterr().out
    assert code == 0
    assert "PASS" in out


async def test_accuracy_gap_still_fails_control(monkeypatch, tmp_path, capsys):
    mod = _load_module()

    class GapJev:
        def __init__(self, *args, **kwargs):
            pass

        async def decide(self, state, questions):
            if len(questions) == 1:
                return {"family": {"type": "choice", "choice": "out", "confidence": 1.0}}
            return {"family": {"type": "choice", "choice": "home", "confidence": 1.0}}

    _patch_env(monkeypatch, mod, GapJev)
    monkeypatch.setattr(
        mod.reading,
        "read_questions",
        lambda families, a, b: {
            "family": {"type": "choice", "choices": ["out", "home"]},
            "other": {"type": "choice", "choices": ["a", "b"]},
        },
    )
    code = await mod.main(tmp_path, runs=1)
    out = capsys.readouterr().out
    assert code == 1
    assert "MISS" in out
