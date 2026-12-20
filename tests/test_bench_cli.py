"""`dom bench` end to end, offline (plan task B3, spec §11): a run's order, folder and manifest, the isolation refusal
and the swap-back reminder, the key and out-root refusals, `score` from the captured files, and `compare`'s identity
rule over hand-made runs. The home lab is an in-test `httpx.MockTransport`; each case's sample is answered by the
scripted transport from its own scripted replies."""

from __future__ import annotations

import json
import stat
from collections import deque
from pathlib import Path

import httpx
import pytest

from dom import fsutil
from dom.bench import cli, rundir
from dom.bench.cases import CHECKOUT, load_cases
from dom.bench.transport import BenchTransport
from dom.cli import main as dom_main
from dom.usage import provider_address

URL = "http://home-model:8080/v1"
KEY_ENV = "BENCH_TEST_KEY"
KEY = "bench-test-key-value"
KEPT = ("low", "high")
ONE = "chat.owner-banter-off"


@pytest.fixture(autouse=True)
def environment(monkeypatch):
    monkeypatch.setenv(KEY_ENV, KEY)
    monkeypatch.delenv("DOM_BENCH_NO_KEY", raising=False)
    monkeypatch.setattr(fsutil, "exclude_from_backups", lambda root: None)


class Lab:
    """The home lab, as the CLI's `http_factory`. Its first transport (the probes') and any after the cases is the lab
    itself: a `/models` listing, a refusal for a level outside `KEPT`, "Red." for a picture and "OK" otherwise. Every
    transport in between is one case sample's, in run order: the scripted transport holding that case's own replies."""

    def __init__(self, served=("default",), cases=(), *, repeats=1):
        self.served = served
        self.samples = deque(case for _ in range(repeats) for case in cases)
        self.requests: list[tuple[str, dict]] = []
        self.made = 0

    def __call__(self) -> httpx.AsyncBaseTransport:
        self.made += 1
        if self.made > 1 and self.samples:
            case = self.samples.popleft()
            return BenchTransport.scripted({provider_address(httpx.URL(URL))}, case.scripted.replies)
        return httpx.MockTransport(self.answer)

    def answer(self, request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else {}
        self.requests.append((request.method, body))
        if request.method == "GET":
            return httpx.Response(200, json={"object": "list", "data": [
                {"id": name, "root": f"/srv/weights/{name}-fp8", "max_model_len": 32768, "owned_by": "vllm"}
                for name in self.served]})
        effort = body.get("reasoning_effort")
        if effort is not None and effort not in KEPT:
            return httpx.Response(400, json={"error": {"message": "unsupported reasoning_effort"}})
        picture = any(isinstance(m.get("content"), list) for m in body.get("messages", []))
        return httpx.Response(200, json={
            "model": body.get("model"), "choices": [{"index": 0, "finish_reason": "stop", "message": {
                "role": "assistant", "content": "Red." if picture else "OK"}}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 1}})

    def gets(self) -> int:
        return sum(method == "GET" for method, _ in self.requests)


@pytest.fixture
def scripted_http():
    return Lab(cases=load_cases("quick"))


def quick(tmp_path, *extra, model="default", label="a", http_factory=None, cases=None):
    argv = ["bench", "quick", "--base-url", URL, "--model", model, "--key-env", KEY_ENV, "--label", label,
            "--out-root", str(tmp_path), *(["--cases", *cases] if cases else []), *extra]
    return cli.main(argv, http_factory=http_factory)


def only_run(root: Path) -> Path:
    runs = [path for path in root.iterdir() if (path / "manifest.json").is_file()]
    assert len(runs) == 1, runs
    return runs[0]


def manifest_of(run: Path) -> dict:
    return json.loads((run / "manifest.json").read_text())


# ---- runs -----------------------------------------------------------------------------------------------------------


def test_quick_end_to_end_offline(tmp_path, scripted_http, capsys):
    code = cli.main(["bench", "quick", "--base-url", URL, "--model", "default", "--key-env", KEY_ENV, "--label", "a",
                     "--out-root", str(tmp_path)], http_factory=scripted_http)
    run = only_run(tmp_path)
    manifest = manifest_of(run)
    assert manifest["status"] == "complete" and manifest["reason"] is None
    assert stat.S_IMODE(run.stat().st_mode) == 0o700
    assert stat.S_IMODE((run / "manifest.json").stat().st_mode) == 0o600
    scores = json.loads((run / "scores.json").read_text())
    selected = [case.id for case in load_cases("quick")]
    assert list(scores["cases"]) == selected and [case_id for _, case_id in manifest["done"]] == selected
    failed = [check["id"] for entry in scores["cases"].values() for each in entry["repeats"]
              for sample in each["samples"] for check in sample["checks"] if not check["pass"]]
    assert not failed  # every case answered from its own scripted replies, as its sync test runs it
    assert scores["cases"][ONE]["result"] == "PASS"
    assert code == 0
    assert manifest["efforts"] == list(KEPT) and manifest["inputs"] == ["text", "image"]
    start, end = manifest["fingerprint"]["start"], manifest["fingerprint"]["end"]
    assert start == end and start["entry"]["root_name"] == "default-fp8" and "/srv" not in json.dumps(manifest)
    assert scripted_http.gets() == 3  # the listing at the start, Dom's own list of it for the worlds, and at the end
    assert [(entry["id"], entry["reasoning"]) for entry in manifest["listing"]] == [("default", None)]
    assert (run / "calls" / "compat.probes" / "probes.jsonl").is_file()
    assert (run / "calls" / "compat.fingerprint" / "end.jsonl").is_file()
    report = (run / "report.md").read_text()
    assert "## Speed" in report and "## Failing checks by owner" in report and ONE in report
    out = capsys.readouterr().out
    assert "cases: " in out and "Swap back" not in out  # the baseline runs under the production name
    assert KEY not in out and URL not in out
    assert KEY not in "".join(path.read_text() for path in run.rglob("*") if path.is_file())


def test_candidate_refused_while_production_name_is_served(tmp_path, capsys):
    lab = Lab(served=("default", "bench-candidate"))
    code = quick(tmp_path, model="bench-candidate", http_factory=lab)
    assert code == 3
    manifest = manifest_of(only_run(tmp_path))
    assert (manifest["status"], manifest["reason"]) == ("incomplete", "isolation")
    assert [method for method, _ in lab.requests] == ["GET"]  # no generation
    out = capsys.readouterr().out
    assert "production name is still served" in out and "Swap back" in out and "'default'" in out


def test_repeat_two_records_both_passes(tmp_path, capsys):
    for model, served, label in (("default", ("default",), "base"), ("bench-candidate", ("bench-candidate",), "cand")):
        lab = Lab(served=served, cases=load_cases("quick", [ONE]), repeats=2)
        root = tmp_path / label
        assert quick(root, "--repeat", "2", model=model, label=label, http_factory=lab, cases=[ONE]) == 0
        run = only_run(root)
        manifest = manifest_of(run)
        assert manifest["repeats"] == 2 and manifest["done"] == [[0, ONE], [1, ONE]]
        assert sorted(path.name for path in (run / "outcomes" / ONE).iterdir()) == ["0-0.json", "1-0.json"]
        scores = json.loads((run / "scores.json").read_text())
        assert [each["result"] for each in scores["cases"][ONE]["repeats"]] == ["PASS", "PASS"]
        fingerprints = [body for method, body in lab.requests if body.get("max_tokens") == 16]
        assert len(fingerprints) == 2 and lab.gets() == 3  # the probes' two listings once, then the end fingerprint
    assert capsys.readouterr().out.count("Swap back") == 1  # the candidate's run only


def test_manifest_records_components_and_sample_policy(tmp_path):
    lab = Lab(cases=load_cases("quick", [ONE]))
    assert quick(tmp_path, http_factory=lab, cases=[ONE]) == 0
    manifest = manifest_of(only_run(tmp_path))
    assert manifest["components"] == {"probes": True, "cases": True, "nav": False, "sim": False}
    assert manifest["sample_policy"] == {"samples": None, "reruns": 4}
    assert manifest["tier"] == "quick" and manifest["selection"][0][0] == ONE and len(manifest["git"]["sha"]) == 40
    assert manifest["budget"]["predicted_minutes"] > 0 and manifest["budget"]["overall_cap_s"] > 0
    # a quick comparison has no nav, sim or judge, and is still GO
    base, cand = hand_made(tmp_path / "pair", components=manifest["components"])
    assert compare(base, cand) == 0


def test_full_records_its_flags_and_the_components_that_ran(tmp_path):
    lab = Lab(cases=load_cases("full", [ONE]))
    argv = ["bench", "full", "--base-url", URL, "--model", "default", "--key-env", KEY_ENV, "--label", "f",
            "--out-root", str(tmp_path), "--cases", ONE, "--samples", "3", "--no-sim"]

    async def nav(settings):  # the course itself is tests/test_bench_nav.py's; the simulator is skipped
        return {"pairs": [], "successes": 4, "false_done": []}

    assert cli.main(argv, http_factory=lab, nav_runner=nav, sim_runner=None) == 0
    manifest = manifest_of(only_run(tmp_path))
    assert manifest["tier"] == "full" and manifest["sample_policy"]["samples"] is None  # ONE takes no samples
    assert manifest["requested"] == {"nav": True, "sim": False}
    assert (manifest["components"]["nav"], manifest["components"]["sim"]) == (True, False)


def test_probe_runs_the_pilot_and_predicts_quick(tmp_path, capsys):
    lab = Lab()
    argv = ["bench", "probe", "--base-url", URL, "--model", "default", "--key-env", KEY_ENV,
            "--out-root", str(tmp_path)]
    assert cli.main(argv, http_factory=lab) == 0
    manifest = manifest_of(only_run(tmp_path))
    assert manifest["status"] == "complete" and manifest["tier"] == "probe" and manifest["selection"] == []
    pilot = manifest["pilot"]
    assert pilot["quick_minutes"] > 0 and pilot["error"] == ""
    asked = [body for method, body in lab.requests if cli.PILOT_ASK in json.dumps(body)]
    assert len(asked) == 1 and len(json.dumps(asked[0])) > cli.PILOT_PROMPT_TOKENS * 3
    assert "quick predicted" in capsys.readouterr().out


def test_a_probe_warns_when_the_fingerprint_equals_the_baselines(tmp_path, capsys):
    base, _ = hand_made(tmp_path / "pair")  # a baseline of another model: no warning
    argv = ["bench", "probe", "--base-url", URL, "--model", "default", "--key-env", KEY_ENV, "--out-root",
            str(tmp_path / "first"), "--baseline", str(base)]
    assert cli.main(argv, http_factory=Lab()) == 0
    assert "swap did not happen" not in capsys.readouterr().out
    rundir.update_manifest(base, fingerprint=manifest_of(only_run(tmp_path / "first"))["fingerprint"])
    argv[argv.index(str(tmp_path / "first"))] = str(tmp_path / "second")
    assert cli.main(argv, http_factory=Lab()) == 0
    assert "swap did not happen" in capsys.readouterr().out


def test_score_reproduces_scores(tmp_path):
    lab = Lab(cases=load_cases("quick", [ONE]))
    assert quick(tmp_path, http_factory=lab, cases=[ONE]) == 0
    run = only_run(tmp_path)
    before = (run / "scores.json").read_bytes()
    (run / "scores.json").unlink()
    requests = len(lab.requests)
    assert cli.main(["bench", "score", str(run)]) == 0
    assert (run / "scores.json").read_bytes() == before
    assert len(lab.requests) == requests  # no network
    assert stat.S_IMODE((run / "scores.json").stat().st_mode) == 0o600


def test_errors_print_no_url(tmp_path, capsys):
    def broken() -> httpx.AsyncBaseTransport:
        raise RuntimeError(f"could not reach {URL} with {KEY}")

    code = quick(tmp_path, http_factory=broken, cases=[ONE])
    assert code == 3
    out = capsys.readouterr().out
    run = only_run(tmp_path)
    assert "RuntimeError" in out and "compat.probes" in out and str(run) in out
    assert URL not in out and "home-model" not in out and KEY not in out
    manifest = manifest_of(run)
    assert (manifest["status"], manifest["reason"]) == ("incomplete", "bench-bug")
    error = run / "error.txt"
    assert stat.S_IMODE(error.stat().st_mode) == 0o600
    assert "RuntimeError" in error.read_text() and KEY not in error.read_text()


# ---- refusals -------------------------------------------------------------------------------------------------------


def test_out_root_inside_the_repo_is_refused(capsys):
    inside = CHECKOUT / "bench-runs-refused"
    code = cli.main(["bench", "quick", "--base-url", URL, "--model", "default", "--key-env", KEY_ENV, "--label", "a",
                     "--out-root", str(inside)], http_factory=Lab())
    assert code == 3 and not inside.exists()
    assert "--out-root" in capsys.readouterr().out


def test_full_samples_below_one_is_refused(tmp_path, capsys):
    lab = Lab()
    code = cli.main(["bench", "full", "--base-url", URL, "--model", "default", "--key-env", KEY_ENV, "--label", "a",
                     "--out-root", str(tmp_path), "--cases", ONE, "--samples", "0", "--no-nav", "--no-sim"],
                    http_factory=lab)
    assert code == 3 and lab.made == 0 and not list(tmp_path.iterdir())
    assert "--samples is at least 1" in capsys.readouterr().out


def test_an_empty_key_or_a_set_no_key_variable_is_refused(tmp_path, monkeypatch, capsys):
    monkeypatch.setenv(KEY_ENV, "")
    lab = Lab()
    assert quick(tmp_path, http_factory=lab) == 3
    monkeypatch.setenv(KEY_ENV, KEY)
    monkeypatch.setenv("DOM_BENCH_NO_KEY", "x")
    assert quick(tmp_path, http_factory=lab) == 3
    assert lab.made == 0 and not list(tmp_path.iterdir())
    out = capsys.readouterr().out
    assert f"{KEY_ENV} is empty" in out and "DOM_BENCH_NO_KEY is set" in out


def test_dom_cli_routes_bench(capsys):
    assert dom_main(["bench", "cases"]) == 0
    listed = capsys.readouterr().out.splitlines()
    assert any(line.startswith(ONE + " ") for line in listed)


# ---- compare over hand-made runs ------------------------------------------------------------------------------------


SHA = "a" * 40


def fingerprint(root_hash: str) -> dict:
    return {"ids": ["m"], "entry": {"id": "m", "root_hash": root_hash, "root_name": "w", "max_model_len": 32768,
                                    "owned_by": "vllm"}, "prompt_tokens": 12, "response_model": "m"}


def made_run(root: Path, name: str, *, repeats: int, root_hash: str, status="complete", sha=SHA, clean=True,
             tier="quick", selection=None, components=None) -> Path:
    run = fsutil.private_tree(fsutil.prepare(root), name)
    ids = [f"chat.case-{i}" for i in range(6)]
    manifest = {
        "label": name, "tier": tier, "repeats": repeats, "git": {"sha": sha, "clean": clean}, "bench_version": 1,
        "selection": selection if selection is not None else [[case_id, "h"] for case_id in ids],
        "components": components or {"probes": True, "cases": True, "nav": False, "sim": False},
        "sample_policy": {"samples": None, "reruns": 4}, "status": status, "reason": None,
        "fingerprint": {"start": fingerprint(root_hash), "end": fingerprint(root_hash)},
        "probes": [], "probe_checks": [],
    }
    fsutil.write_private_json(run / "manifest.json", manifest)
    sample = {"sample": "0-0", "label": "first", "checks": [
        {"id": "ok", "case": "", "sample": "0-0", "pass": True, "reason": "ok", "hard": False, "owner": "model",
         "hint": ""}]}
    entry = {"section": "chat", "driver": "turn", "result": "PASS",
             "repeats": [{"result": "PASS", "samples": [sample]} for _ in range(repeats)]}
    scores = {"tier": tier, "repeats": repeats, "status": status, "reason": None, "probes": [], "probe_checks": [],
              "speed_checks": [], "speed": {"turn_wall": [10.0] * 6, "wall_p50": 10.0, "wall_p90": 10.0},
              "components": manifest["components"], "cases": {case_id: entry for case_id in ids}}
    fsutil.write_private_json(run / "scores.json", scores)
    return run


def hand_made(root: Path, *, base: dict | None = None, cand: dict | None = None, components=None) -> tuple[Path, Path]:
    return (made_run(root, "base", **{"repeats": 2, "root_hash": "qwen", "components": components, **(base or {})}),
            made_run(root, "cand", **{"repeats": 1, "root_hash": "glimmer", "components": components, **(cand or {})}))


def compare(base: Path, cand: Path, *extra: str) -> int:
    return cli.main(["bench", "compare", str(base), str(cand), *extra])


def test_compare_gives_a_verdict_and_writes_it(tmp_path, capsys):
    base, cand = hand_made(tmp_path)
    assert compare(base, cand) == 0
    folder = tmp_path / "compare-base-vs-cand"
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert "**GO**" in (folder / "verdict.md").read_text()
    assert json.loads((folder / "verdict.json").read_text())["outcome"] == "GO"
    assert capsys.readouterr().out.startswith("GO (exit 0)")


@pytest.mark.parametrize("change, reason", [
    ({"sha": "b" * 40}, "different commits"),
    ({"selection": [[f"chat.case-{i}", "h"] for i in range(5)]}, "case selections differ"),
    ({"selection": [[f"chat.case-{i}", "h" if i else "other"] for i in range(6)]}, "changed: chat.case-0"),
    ({"tier": "full"}, "different tiers"),
], ids=["sha", "narrowed", "case-hash", "tier"])
def test_compare_requires_equal_sha_and_selection(tmp_path, capsys, change, reason):
    base, cand = hand_made(tmp_path, cand=change)
    assert compare(base, cand) == 3
    out = capsys.readouterr().out
    assert out.startswith("DIAGNOSTIC (exit 3)") and reason in out
    assert "| chat.case-0 | PASS |" in (tmp_path / "compare-base-vs-cand" / "verdict.md").read_text()


def test_compare_refuses_incomplete_dirty_and_same_model(tmp_path, capsys):
    for name, kwargs, reason in (
        ("incomplete", {"cand": {"status": "incomplete"}}, "candidate run is incomplete"),
        ("dirty", {"base": {"clean": False}}, "baseline ran on a checkout with changes"),
        ("same", {"cand": {"root_hash": "qwen"}}, "same model"),
    ):
        base, cand = hand_made(tmp_path / name, **kwargs)
        assert compare(base, cand) == 3, name
        assert reason in capsys.readouterr().out, name
    base, cand = hand_made(tmp_path / "noise", cand={"root_hash": "qwen"})
    assert compare(base, cand, "--same-model") == 0  # a noise check


def test_baseline_with_one_repeat_gives_no_verdict(tmp_path, capsys):
    base, cand = hand_made(tmp_path, base={"repeats": 1})
    assert compare(base, cand) == 3
    out = capsys.readouterr().out
    assert out.startswith("DIAGNOSTIC") and "the baseline has 1 repeat" in out


def test_levels_from_the_baseline_reach_the_stale_probe(tmp_path):
    base, _ = hand_made(tmp_path / "pair")
    rundir.update_manifest(base, efforts=["minimal", "low", "medium", "high"])
    lab = Lab()
    argv = ["bench", "probe", "--base-url", URL, "--model", "default", "--key-env", KEY_ENV, "--out-root",
            str(tmp_path / "runs"), "--baseline", str(base)]
    assert cli.main(argv, http_factory=lab) == 0
    rows = {row["id"]: row for row in manifest_of(only_run(tmp_path / "runs"))["probes"]}
    assert rows["compat.effort-stale.baseline.light"]["outcome"] == "recognised-refusal"


def test_cases_check_runs_a_case_on_its_scripted_replies_offline(capsys):
    assert cli.main(["bench", "cases", "--check", ONE]) == 0
    assert capsys.readouterr().out.strip() == f"{ONE}: PASS"
    assert cli.main(["bench", "cases", "--check", "chat.no-such-case"]) == 3
