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
    assert replay.parse_verdict('{"fit": {"1": 4, "2": 2}, "best": "3"}', 2) is None
    assert replay.parse_verdict("no json", 2) is None


STRUCTURED = '{"fit": {"1": 4, "2": 2, "3": 5}, "out_of_place": {"1": false, "2": true, "3": false}, "best": "3"}'
REALISTIC = {
    "structured": STRUCTURED,
    "fenced": f"```json\n{STRUCTURED}\n```",
    "prose around": f"Here is my verdict: {STRUCTURED} Reply 3 fits {{best}}.",
    "list fit": '{"fit": [4, 2, 5], "out_of_place": [false, true, false], "best": 3}',
    "string numbers": '{"fit": {"1": "4", "2": "2", "3": "5"}, "out_of_place": {"1": "false", "2": "true"}, "best": 3}',
}
GARBAGE = ["", "Reply 3 fits best.", '{"fit": {"1": 4, "2": 2}, "best": "1"}', '{"fit": [4, 2, 9], "best": "1"}',
           '{"fit": {"1": "four", "2": 2, "3": 5}, "best": "1"}', '{"fit": {"1": 4, "2": 2, "3": 5}', "[1, 2, 3]"]


@pytest.mark.parametrize("text", REALISTIC.values(), ids=REALISTIC.keys())
def test_the_judge_reads_every_realistic_format(text):
    verdict = replay.parse_verdict(text, 3)
    assert verdict["fit"] == {1: 4, 2: 2, 3: 5} and verdict["best"] == 3
    assert verdict["out_of_place"][2] is True and verdict["out_of_place"].get(1) is False


@pytest.mark.parametrize("text", GARBAGE)
def test_garbage_is_unusable(text):
    assert replay.parse_verdict(text, 3) is None


def test_the_schema_has_no_integer_bounds_and_pins_every_key():
    schema = replay.verdict_schema(3)
    assert "minimum" not in json.dumps(schema) and "maximum" not in json.dumps(schema)
    assert schema["properties"]["fit"]["required"] == ["1", "2", "3"]
    assert schema["properties"]["best"]["enum"] == ["1", "2", "3"]
    assert schema["additionalProperties"] is False and schema["properties"]["fit"]["additionalProperties"] is False


def judge_answering(answers):
    """A judge whose answers cycle through `answers`, each written for however many replies the prompt lists."""
    turn = iter(range(10**6))
    schemas = []

    def ask(model, system, text, schema):
        schemas.append(schema)
        count = text.count("\nMessage ")
        answer = answers[next(turn) % len(answers)]
        if answer is None:
            fit = {str(n): 3 for n in range(1, count + 1)}
            return json.dumps({"fit": fit, "out_of_place": {k: False for k in fit}, "best": "1"})
        return answer

    return ask, schemas


def test_unusable_answers_are_counted_per_model_and_kept_out_of_the_pairs(tmp_path):
    ask, schemas = judge_answering([None, None, None, None, "Reply 1 fits best."])
    results = run(tmp_path, ask=ask)
    judge = results["judge"]
    assert len(schemas) > 5 and all(s["properties"]["best"]["enum"][0] == "1" for s in schemas)
    asked = judge["pairs"] + judge["unusable"][replay.HAIKU] + judge["sonnet_audits"] + judge["unusable"][replay.SONNET]
    assert asked == len(schemas)
    assert judge["unusable"][replay.HAIKU] > 0
    assert judge["unusable_share"] == judge["unusable"][replay.HAIKU] / (judge["pairs"] + judge["unusable"][replay.HAIKU])


def test_a_round_with_unreadable_haiku_answers_is_void():
    usable = {"model": replay.HAIKU, "fit": {"A": 3, "B": 4}, "winner": "B", "out_of_place": {}}
    unusable = {"model": replay.HAIKU, "unusable": True}
    audit_unusable = {"model": replay.SONNET, "unusable": True}
    fine = replay.judge_summary([usable] * 4 + [unusable] + [audit_unusable] * 3)
    assert fine["unusable"] == {replay.HAIKU: 1, replay.SONNET: 3} and fine["unusable_share"] == 0.2
    assert fine["pairs"] == 4 and not fine["void"]  # 20% exactly holds; Sonnet's misses don't count toward it
    live = replay.judge_summary([usable] * 2 + [unusable] * 14)  # the 9 Dec run's shape
    assert live["void"] and live["pairs"] == 2 and live["b_win_rate"] == 1
    assert replay.judge_summary([])["unusable_share"] is None and not replay.judge_summary([])["void"]


class FakeJev:
    def __init__(self):
        self.states = []

    async def decide(self, state, questions):
        self.states.append(state)
        return {"action": {"type": "choice", "choice": "reply", "confidence": 0.6},
                "emoji": {"type": "choice", "choice": "👍"}, "done": None}


def fake_judge(real_fit=5):
    calls = []

    def ask(model, system, text, schema):
        calls.append((model, text))
        count = text.count("\nMessage ")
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

    def ask(model, system, text, schema):
        asked.append(model)
        if len(asked) > 2:
            raise SpendCapReached("cap")
        return json.dumps({"fit": {str(n): 3 for n in range(1, text.count("\nMessage ") + 1)}, "best": "1"})

    results = run(tmp_path, ask=ask)
    assert results["judge_stopped"] == "the spend cap" and results["judge"]["pairs"] <= 2


@pytest.mark.parametrize("text", ["see example.sg tonight", "call 9123.4567", "site: shop.example.com"])
def test_masking_catches_bare_domains_and_dotted_numbers(text):
    masked = replay.mask(text)
    assert "example" not in masked and "9123" not in masked


def test_a_round_with_dom_s_interests_measures_running_jokes_and_interest_mentions(tmp_path):
    """Inner life slice 3's replay hook: both arms carry the "into lately" line, and each arm reports how often a
    reply recycles one of Dom's bits (the running-joke measure) and how often it names an interest."""
    from dom import interests

    folder = write_set(tmp_path / "set")
    header, *rows = (folder / "raw.jsonl").read_text(encoding="utf-8").splitlines()
    bits = [json.dumps({"group": "g1", "n": 900 + k, "role": "dom", "who": "dom", "text": "that plot twist was diabolical",
                        "at": (T0 - timedelta(hours=k + 1)).isoformat()}) for k in range(3)]  # a bit Dom keeps using
    (folder / "raw.jsonl").write_text("\n".join([header, *bits, *rows]) + "\n", encoding="utf-8")
    groups = replay.load_set(folder)
    sheet = interests.parse("## Into lately\n- tide tables (since 2026-11-20, last 2026-12-01, chat:group)\n")
    prompts = []

    async def complete(messages):
        prompts.append(messages[1]["content"])
        return "that plot twist was diabolical\ntide tables though"

    results = asyncio.run(replay.replay(groups, soul="# Dom", complete=complete, per_group=12, seed=3,
                                        interests_sheet=sheet))
    assert prompts and all("into lately" in text and "tide tables" in text for text in prompts)
    code = results["groups"]["g1"]["code"]
    for arm in ("A", "B"):
        assert code[arm]["interest_rate"] == 1
        assert code[arm]["recycled_rate"] == 1
    plain = run(tmp_path / "again")["groups"]["g1"]["code"]
    assert "interest_rate" not in plain["A"] and plain["A"]["recycled_rate"] is not None


def test_the_judge_is_not_told_who_wrote_the_candidates():
    # a real member's next line is often not an answer to the newest message: labelled as Dom's reply, it scored low
    prompt = replay.judge_prompt("p1: dinner fri?", ["im in", "lol"])
    assert "from Dom" not in prompt and "need not answer" in prompt
