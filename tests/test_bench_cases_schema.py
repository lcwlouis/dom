"""The bench case schema: what the loader accepts, what it refuses (naming the case), and the case identity."""

import shutil
from pathlib import Path

import pytest

from dom import reminders
from dom.bench import cases, checks, drivers
from dom.bench.cases import load_cases, load_cast, case_hash, resolve, selection_manifest

FIXTURES = Path(__file__).parent / "fixtures" / "bench"

GOOD = '''
synthetic = true

[[case]]
id = "tools.remind-weekday"
section = "tools"
tier = "quick"
driver = "turn"
chat = "owner"
at = "2026-03-04T09:12:00+08:00"
level = "light"
max_calls = 4
budget = { output_tokens = 1000, seconds_20 = 55, seconds_60 = 21 }
prompt_has = ["the cactus is looking sad again"]
history = [{ who = "owner", text = "the cactus is looking sad again", ago = "2h" }]
message = { who = "owner", text = "remind me to water the cactus on friday at 10am" }

[[case.check]]
id = "within-limit"
kind = "bench_test_kind"
max_s = "dom.reminders.MODEL_TIMEOUT"
hard = true
owner = "dom"
hint = "dom.reminders.MODEL_TIMEOUT (20 s) is short"

[case.scripted]
replies = [
  { tool_calls = [{ name = "remind", arguments = { action = "create", text = "Water the cactus" } }] },
  { content = "done", stream = true, delays_ms = [10, 20] },
]

[case.scripted_bad]
replies = [{ content = "set for friday 10am" }]
'''

REMINDER = '''
synthetic = true

[[case]]
id = "background.reminder-in-character"
section = "background"
tier = "full"
driver = "reminder"
chat = "owner"
at = "2026-03-06T10:00:00+08:00"
seed.reminder = { text = "Pay Juniper back 42 for the ferry tickets", due = "2026-03-06T10:00" }

[[case.check]]
id = "styled"
kind = "bench_test_kind"
'''


@pytest.fixture(autouse=True)
def registered(monkeypatch):
    """A check kind and the drivers the test cases name, registered for the test only."""
    monkeypatch.setitem(checks.CHECKS, "bench_test_kind", lambda *args: None)
    for name in ("turn", "reminder"):
        monkeypatch.setitem(drivers.DRIVERS, name, lambda *args: None)


def case_set(tmp_path, **files):
    """A case folder in tmp_path: the real cast plus the given section files."""
    folder = tmp_path / "bench"
    folder.mkdir()
    shutil.copy(FIXTURES / "cast.toml", folder / "cast.toml")
    for name, text in files.items():
        (folder / f"{name}.toml").write_text(text)
    return folder


def refused(folder, tier="full"):
    with pytest.raises(ValueError) as error:
        load_cases(tier, folder=folder)
    return str(error.value)


def test_a_case_loads_with_its_checks_and_replies(tmp_path):
    [case] = load_cases("quick", folder=case_set(tmp_path, tools=GOOD))
    assert case.id == "tools.remind-weekday" and case.level == "light" and case.max_calls == 4
    assert case.budget.seconds_20 == 55
    [check] = case.checks
    assert check.hard and check.owner == "dom" and check.args == {"max_s": "dom.reminders.MODEL_TIMEOUT"}
    first, second = case.scripted.replies
    assert first.tool_calls[0]["name"] == "remind" and first.tool_calls[0]["arguments"]["action"] == "create"
    assert second.stream and second.delays_ms == [10, 20]
    assert case.scripted_bad.replies[0].content == "set for friday 10am"


def test_tier_and_ids_select(tmp_path):
    folder = case_set(tmp_path, tools=GOOD, background=REMINDER)
    assert [case.id for case in load_cases("quick", folder=folder)] == ["tools.remind-weekday"]
    assert [case.id for case in load_cases("full", folder=folder)] == ["tools.remind-weekday",
                                                                       "background.reminder-in-character"]
    assert [case.id for case in load_cases("full", ["background.reminder-in-character"], folder=folder)] == [
        "background.reminder-in-character"]
    with pytest.raises(ValueError, match="tools.nothing"):
        load_cases("full", ["tools.nothing"], folder=folder)


def test_level_on_a_reminder_case_is_refused(tmp_path):
    text = REMINDER.replace('driver = "reminder"', 'driver = "reminder"\nlevel = "light"')
    assert "background.reminder-in-character: " in (reason := refused(case_set(tmp_path, background=text)))
    assert "takes no level" in reason


def test_a_turn_case_needs_a_level(tmp_path):
    reason = refused(case_set(tmp_path, tools=GOOD.replace('level = "light"\n', "")))
    assert "tools.remind-weekday" in reason and "needs a level" in reason


def test_duplicate_id_is_refused(tmp_path):
    folder = case_set(tmp_path, tools=GOOD, chat=GOOD.replace("synthetic = true", "synthetic = true\n"))
    assert "tools.remind-weekday: the id is used twice" in refused(folder)


def test_id_prefix_must_be_the_section(tmp_path):
    text = GOOD.replace('section = "tools"', 'section = "chat"')
    assert "tools.remind-weekday" in (reason := refused(case_set(tmp_path, tools=text))) and "chat.<name>" in reason


def test_unknown_chat_key_is_refused(tmp_path):
    text = GOOD.replace('chat = "owner"', 'chat = "friend.nobody"')
    assert "tools.remind-weekday" in (reason := refused(case_set(tmp_path, tools=text))) and "cast key" in reason


def test_unregistered_check_kind_is_refused(tmp_path):
    text = GOOD.replace('kind = "bench_test_kind"', 'kind = "no_such_kind"')
    assert "tools.remind-weekday" in (reason := refused(case_set(tmp_path, tools=text))) and "not registered" in reason


def test_unresolvable_constant_is_refused(tmp_path):
    text = GOOD.replace('max_s = "dom.reminders.MODEL_TIMEOUT"', 'max_s = "dom.reminders.NO_SUCH_LIMIT"')
    reason = refused(case_set(tmp_path, tools=text))
    assert "tools.remind-weekday" in reason and "dom.reminders.NO_SUCH_LIMIT does not resolve" in reason


@pytest.mark.parametrize("field", ["budget", "max_calls"])
def test_a_quick_case_needs_a_budget_and_a_call_cap(tmp_path, field):
    lines = [line for line in GOOD.splitlines() if not line.startswith(f"{field} =")]
    reason = refused(case_set(tmp_path, tools="\n".join(lines)))
    assert "tools.remind-weekday" in reason and "budget and max_calls" in reason


@pytest.mark.parametrize("planted", [
    "@" + "trailmate_kai",          # a Telegram-style handle
    "55512" + "34567",              # a 10-digit number
    "kai" + "@" + "mail.invalid",   # an email outside example.com
    ".".join(("10", "1", "2", "3")),  # an IP address
])
def test_private_looking_text_is_refused_without_echoing_it(tmp_path, planted):
    text = GOOD.replace("remind me to water the cactus", f"remind me to water the cactus {planted}")
    reason = refused(case_set(tmp_path, tools=text))
    assert "tools.remind-weekday: the case text holds" in reason and planted not in reason


def test_an_example_com_email_is_fine(tmp_path):
    text = GOOD.replace("remind me to water", "mail kai" + "@" + "example.com and remind me to water")
    assert load_cases("quick", folder=case_set(tmp_path, tools=text))


def test_a_section_file_must_be_marked_synthetic(tmp_path):
    assert "tools.toml" in refused(case_set(tmp_path, tools=GOOD.replace("synthetic = true", "")))


def test_unknown_case_field_is_refused(tmp_path):
    text = GOOD.replace('tier = "quick"', 'tier = "quick"\nmax_call = 4')
    assert "tools.remind-weekday" in refused(case_set(tmp_path, tools=text))


def test_selection_manifest_is_stable_and_follows_checks_and_constants(tmp_path, monkeypatch):
    folder = case_set(tmp_path, tools=GOOD, background=REMINDER)
    first = selection_manifest(load_cases("full", folder=folder))
    assert first == selection_manifest(load_cases("full", folder=folder))
    assert [case_id for case_id, _ in first] == sorted(case_id for case_id, _ in first)

    (folder / "tools.toml").write_text(GOOD.replace("hard = true", "hard = false"))
    changed = selection_manifest(load_cases("full", folder=folder))
    assert dict(changed)["tools.remind-weekday"] != dict(first)["tools.remind-weekday"]
    assert dict(changed)["background.reminder-in-character"] == dict(first)["background.reminder-in-character"]

    (folder / "tools.toml").write_text(GOOD)
    monkeypatch.setattr(reminders, "MODEL_TIMEOUT", reminders.MODEL_TIMEOUT + 5)
    [case] = load_cases("quick", folder=folder)
    assert case_hash(case) != dict(first)["tools.remind-weekday"]


def test_resolve_reads_dom_constants():
    assert resolve("dom.reminders.MODEL_TIMEOUT") == reminders.MODEL_TIMEOUT
    for bad in ("dom.reminders.NO_SUCH", "dom.no_such_module.X", "os.sep"):
        with pytest.raises(ValueError):
            resolve(bad)


def test_bench_root_outside_a_checkout_says_so(tmp_path, monkeypatch):
    monkeypatch.setattr(cases, "CHECKOUT", tmp_path)
    with pytest.raises(RuntimeError, match="checkout"):
        cases.bench_root()


def test_the_cast_loads_with_small_ids_and_a_real_profile():
    cast = load_cast()
    assert cast.owner.id < 1000 and all(abs(group.id) < 10_000 for group in cast.groups.values())
    assert {"owner", "friend.sora", "friend.juniper", "group.hikers"} <= cast.chat_keys()
    assert cast.profile.config["memory"]["layered"] is True


def test_a_misspelt_profile_switch_is_refused(tmp_path):
    folder = case_set(tmp_path)
    cast = (folder / "cast.toml").read_text()
    (folder / "cast.toml").write_text(cast.replace("memory_self_edit =", "memory_self_edits ="))
    with pytest.raises(ValueError, match="memory_self_edits"):
        load_cast(folder)


def test_private_looking_cast_text_is_refused(tmp_path):
    folder = case_set(tmp_path)
    cast = (folder / "cast.toml").read_text()
    (folder / "cast.toml").write_text(cast.replace("id = 111", "id = " + "1234" + "5678"))
    with pytest.raises(ValueError, match="cast"):
        load_cast(folder)


def test_the_checked_in_cases_load():
    load_cases("full")


@pytest.mark.parametrize("package", [drivers, checks])
def test_registries_import_exactly_their_modules(package):
    folder = Path(package.__file__).parent
    files = {path.stem for path in folder.glob("*.py") if path.stem != "__init__"}
    assert set(package.MODULES) == files
    registry = package.DRIVERS if package is drivers else package.CHECKS
    names = {f"{package.__name__}.{module}" for module in package.MODULES}
    assert all(entry.__module__ in names for entry in registry.values() if entry.__module__ != __name__)


def test_a_name_registers_once():
    with pytest.raises(ValueError):
        drivers.register_driver("turn")(lambda: None)
    with pytest.raises(ValueError):
        checks.register_check("bench_test_kind")(lambda: None)
