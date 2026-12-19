"""What a run is: the code that ran and the model that answered (spec §11.1).

The code identity is the checkout's git SHA, whether `dom` and `tests` are clean (untracked files count), the bench
version and the case-selection manifest. The model fingerprint is what `compat.fingerprint` read from the endpoint
(`dom.bench.drivers.probes.served_models` and `reply_ok`): the served ids, the entry of the run's model with its `root`
kept only as a hash and a basename, and the prompt token count of the fixed "Reply with OK.". `identity_problems` says
why two runs may not be compared; `compare` prints DIAGNOSTIC for anything it finds.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from dom.bench import cases

BENCH_VERSION = 1  # bumped when a change to the bench makes old runs incomparable
CLEAN_PATHS = ("dom", "tests")


def code_identity(root: Path | None = None) -> dict:
    """`{sha, clean}` of the checkout the bench runs from. Outside a checkout: RuntimeError naming it."""
    root = root or cases.bench_root()
    sha = _git(root, "rev-parse", "HEAD").strip()
    status = _git(root, "status", "--porcelain", "--untracked-files=all", "--", *CLEAN_PATHS)
    return {"sha": sha, "clean": not status.strip()}


def _git(root: Path, *args: str) -> str:
    try:
        done = subprocess.run(["git", "-C", str(root), *args], capture_output=True, text=True, check=True)
    except (OSError, subprocess.CalledProcessError):
        raise RuntimeError("dom bench runs from a git checkout of Dom: git could not read this one") from None
    return done.stdout


def model_fingerprint(served: dict, reply: dict, model: str) -> dict:
    """The model a run talked to: the listing's ids, the run model's entry (root hashed) and the fingerprint call's
    prompt token count and response model."""
    entry = next((each for each in served.get("models", ()) if each.get("id") == model), None)
    return {"ids": list(served.get("ids", ())), "entry": entry, "prompt_tokens": reply.get("prompt_tokens"),
            "response_model": reply.get("model")}


def same_model(a: dict | None, b: dict | None) -> bool:
    """Whether two fingerprints name the same model, whatever name it was served under: the same weights (root hash
    and basename), context length, owner and prompt token count."""
    if not a or not b:
        return False

    def key(fingerprint: dict) -> tuple:
        entry = fingerprint.get("entry") or {}
        return (entry.get("root_hash"), entry.get("root_name"), entry.get("max_model_len"), entry.get("owned_by"),
                fingerprint.get("prompt_tokens"))

    return key(a) == key(b)


def identity_problems(base: dict, cand: dict, *, same_model_ok: bool = False) -> list[str]:
    """Why two run manifests may not be compared (spec §11.1), or nothing. Status, repeats and hard gates are the
    verdict's (`dom.bench.verdict.compare`)."""
    problems = []
    if base.get("git", {}).get("sha") != cand.get("git", {}).get("sha"):
        problems.append("the runs are from different commits")
    for side, manifest in (("baseline", base), ("candidate", cand)):
        if not manifest.get("git", {}).get("clean"):
            problems.append(f"the {side} ran on a checkout with changes in dom or tests")
    for key, what in (("tier", "tiers"), ("bench_version", "bench versions"), ("sample_policy", "sample policies")):
        if base.get(key) != cand.get(key):
            problems.append(f"the runs have different {what}")
    theirs = {case_id: digest for case_id, digest in base.get("selection", ())}
    mine = {case_id: digest for case_id, digest in cand.get("selection", ())}
    if theirs != mine:
        only_base = sorted(theirs.keys() - mine.keys())
        only_cand = sorted(mine.keys() - theirs.keys())
        changed = sorted(case_id for case_id in theirs.keys() & mine.keys() if theirs[case_id] != mine[case_id])
        parts = [f"{label}: {', '.join(ids)}" for label, ids in (
            ("only in the baseline", only_base), ("only in the candidate", only_cand), ("changed", changed)) if ids]
        problems.append("the case selections differ (" + "; ".join(parts) + ")")
    if not same_model_ok and same_model(start_fingerprint(base), start_fingerprint(cand)):
        problems.append("both runs talked to the same model (--same-model for a noise check)")
    return problems


def start_fingerprint(manifest: dict) -> dict | None:
    return (manifest.get("fingerprint") or {}).get("start")
