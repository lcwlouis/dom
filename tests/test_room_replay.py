"""scripts/room_replay.py with a fake home model, a fake Jev and a fake judge: synthetic sets only, no network."""

import asyncio
import importlib.util
import json
import random
import stat
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("room_replay", ROOT / "scripts" / "room_replay.py")
replay = importlib.util.module_from_spec(spec)
sys.modules["room_replay"] = replay  # dataclasses look their module up
spec.loader.exec_module(replay)

T0 = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)


def write_set(folder: Path) -> Path:
    """One group over several days: answered, member, quiet and addressed moments, all synthetic."""
    rows, n = [], 0

    def add(minutes, role, who, text, to_dom=False, reply_to=None):
        nonlocal n
        n += 1
        rows.append({"group": "g1", "n": n, "role": role, "who": who, "at": (T0 + timedelta(minutes=minutes)).isoformat(),
                     "reply_to": reply_to, "to_dom": to_dom, "text": text, "media": None})
        return n

    for day in range(6):
        base = day * 24 * 60
        add(base, "human", "p1", "ngl that movie was so good 😂")
        add(base + 1, "dom", "dom", "haha which part")
        add(base + 2, "human", "p2", "the ending lah")
        add(base + 3, "human", "p1", "ya the ending")
        mine = add(base + 4, "dom", "dom", "the twist got me")
        add(base + 5, "human", "p3", "lol same", reply_to=mine, to_dom=True)
        add(base + 6, "human", "p2", "anyone free tmr? mail me at someone@example.com or https://example.com/x")
        add(base + 40, "human", "p1", "ok gn all")
    folder.mkdir(parents=True)
    raw = json.dumps({"schema": 1, "exported_at": T0.isoformat()}) + "\n" + "\n".join(json.dumps(r) for r in rows) + "\n"
    (folder / "raw.jsonl").write_text(raw, encoding="utf-8")
    return folder


def test_moments_are_classified_and_picked_with_a_fixed_seed(tmp_path):
    groups = replay.load_set(write_set(tmp_path / "set"))
    rows = groups["g1"]
    kinds = {replay.classify(rows, i) for i in range(len(rows))}
    assert kinds == {None, "answered", "member", "quiet", "addressed"}
    first = replay.pick_moments("g1", rows, 8, random.Random(7))
    again = replay.pick_moments("g1", rows, 8, random.Random(7))
    assert first == again and len(first) == 8
    assert {m.kind for m in first} == set(replay.KINDS)  # every kind is in
    assert len(replay.pick_moments("g1", rows, 500, random.Random(7))) < 500  # never more than there are


def test_masking_keeps_names_but_not_links_contacts_or_handles():
    text = "ask Alice at alice@example.com or +65 9123 4567, see https://x.example/a and www.example.com, cc @sam_example"
    masked = replay.mask(text)
    assert "Alice" in masked
    for gone in ("alice@example.com", "9123", "https://", "www.example.com", "@sam_example"):
        assert gone not in masked
    assert "[email]" in masked and "[phone]" in masked and "[link]" in masked and "[handle]" in masked


def test_the_two_arms_differ_only_in_the_room_line(tmp_path):
    rows = replay.load_set(write_set(tmp_path / "set"))["g1"]
    i = len(rows) - 3
    notes = replay.arm_notes(rows, i)
    assert notes["A"].startswith("this room:") and notes["B"].startswith("this room:")
    a, b = (replay.prompt("I am Dom.", rows, i, notes[arm]) for arm in ("A", "B"))
    assert a[0] == b[0]
    assert a[1]["content"].replace(notes["A"], "") == b[1]["content"].replace(notes["B"], "")
    assert 'from="p2"' in a[1]["content"]


def test_the_judge_parses_strictly():
    assert replay.parse_verdict('x {"fit": {"1": 4, "2": 2}, "best": "1"} y', 2)["fit"] == {1: 4, 2: 2}
    assert replay.parse_verdict('{"fit": {"1": 9, "2": 2}, "best": "1"}', 2) is None
    assert replay.parse_verdict('{"fit": {"1": 4}, "best": "1"}', 2) is None
    assert replay.parse_verdict("no json", 2) is None


class FakeJev:
    def __init__(self):
        self.states = []

    async def decide(self, state, questions):
        self.states.append(state)
        return {"action": {"type": "choice", "choice": "reply", "confidence": 0.6},
                "emoji": {"type": "choice", "choice": "👍"}, "done": None}


def fake_judge(real_fit=5):
    calls = []

    def ask(model, system, text):
        calls.append((model, text))
        count = text.count("\nReply ")
        fit = {str(n): 3 for n in range(1, count + 1)}
        fit["1"] = 4
        return json.dumps({"fit": fit, "best": "1", "out_of_place": {}})

    return ask, calls


def run(tmp_path, **kwargs):
    groups = replay.load_set(write_set(tmp_path / "set"))

    async def complete(messages):
        return "haha same\nso good" if "says ngl" in messages[1]["content"] else "That is a great point."

    return asyncio.run(replay.replay(groups, soul="# Dom\n\n## Who\nA friend.", complete=complete, per_group=12,
                                     seed=3, **kwargs))


def test_a_round_gives_numbers_only(tmp_path):
    jev = FakeJev()
    ask, calls = fake_judge()
    results = run(tmp_path, jev=jev, jev_cap=40, ask=ask)
    dump = json.dumps(results, ensure_ascii=False)
    for text in ("movie", "ending", "example.com", "twist", "gn all"):
        assert text not in dump
    group = results["groups"]["g1"]
    assert sum(group["moments"].values()) == 12
    assert group["code"]["A"]["replies"] > 0 and group["code"]["B"]["length_ratio"] is not None
    assert group["code"]["A"]["full_stop"] == 1  # "That is a great point."
    assert group["code"]["B"]["full_stop"] < 1  # B's line says "ngl" once the group has enough history
    assert results["jev_calls"] <= 40 and results["jev_calls"] % 2 == 0
    assert any("This group: Dom sent" in state for state in jev.states)  # B's state line
    assert any("This group:" not in state for state in jev.states)  # A as today
    assert results["judge"]["pairs"] > 0 and all(model in (replay.HAIKU, replay.SONNET) for model, _ in calls)
    for _, text in calls:
        assert "example.com" not in text and "@" not in text  # masked before it leaves


def test_the_jev_cap_holds(tmp_path):
    results = run(tmp_path, jev=FakeJev(), jev_cap=3)
    assert results["jev_calls"] <= 3


def test_a_judge_that_underrates_real_replies_voids_the_round():
    summary = replay.judge_summary([
        {"model": replay.HAIKU, "fit": {"A": 3, "B": 4, "real": 2}, "winner": "B", "out_of_place": {}},
        {"model": replay.HAIKU, "fit": {"A": 3, "B": 4, "real": 5}, "winner": "B", "out_of_place": {}},
    ])
    assert summary["real_below_4"] == 0.5 and summary["void"]
    assert summary["b_win_rate"] == 1


def test_results_are_private_files(tmp_path):
    path = replay.write_results(tmp_path, {"seed": 1}, T0)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_env_value_is_read_without_writing_anything(tmp_path):
    env = tmp_path / ".env"
    env.write_text("OTHER=1\nexport MODEL_API_KEY='abc'\n")
    assert replay.read_env_value(env, "MODEL_API_KEY") == "abc"
    with pytest.raises(KeyError):
        replay.read_env_value(env, "MISSING")


def test_the_judge_stops_cleanly_at_its_cap(tmp_path):
    from dom.judge_client import SpendCapReached

    asked = []

    def ask(model, system, text):
        asked.append(model)
        if len(asked) > 2:
            raise SpendCapReached("cap")
        return json.dumps({"fit": {str(n): 3 for n in range(1, text.count("\nReply ") + 1)}, "best": "1"})

    results = run(tmp_path, ask=ask)
    assert results["judge_stopped"] == "the spend cap" and results["judge"]["pairs"] <= 2


@pytest.mark.parametrize("text", ["see example.sg tonight", "call 9123.4567", "site: shop.example.com"])
def test_masking_catches_bare_domains_and_dotted_numbers(text):
    masked = replay.mask(text)
    assert "example" not in masked and "9123" not in masked
