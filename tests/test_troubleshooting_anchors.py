import ast
import re
from pathlib import Path

from dom import doctor
from dom.onboarding.modules import REGISTRY

ROOT = Path(__file__).resolve().parents[1]
DOC = (ROOT / "docs/guides/troubleshooting.md").read_text()
ANCHORS = set(re.findall(r'^<a id="([^"]+)"></a>$', DOC, re.MULTILINE))


def literal_check_ids() -> set[str]:
    """The id (third argument) of every `Check(...)` call in dom/doctor.py that writes it as a string literal."""
    tree = ast.parse((ROOT / "dom/doctor.py").read_text())
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and getattr(node.func, "id", None) == "Check" and len(node.args) >= 3:
            third = node.args[2]
            if isinstance(third, ast.Constant) and isinstance(third.value, str):
                ids.add(third.value)
    return ids


def test_every_documented_id_has_an_anchor_in_the_troubleshooting_guide():
    assert doctor.DOCUMENTED_IDS <= ANCHORS, sorted(doctor.DOCUMENTED_IDS - ANCHORS)
    assert ANCHORS <= doctor.DOCUMENTED_IDS, sorted(ANCHORS - doctor.DOCUMENTED_IDS)  # no anchor Dom never links to


def test_every_static_check_id_and_registry_anchor_resolves():
    ids = literal_check_ids()
    assert len(ids) > 20  # the walk found the checks
    for module in REGISTRY.values():
        ids.update(module.check_ids)
        if module.doc_anchor:
            ids.add(module.doc_anchor)
    missing = sorted(check_id for check_id in ids if doctor.anchor_for(check_id) is None)
    assert not missing, missing


def test_dynamic_families_have_anchors():
    for family in ("models", "openrouter.spend"):
        assert family in ANCHORS
    assert doctor.anchor_for("models.embedding") == "models"
    assert doctor.anchor_for("models.chat.fallbacks.1") == "models"
    assert doctor.anchor_for("openrouter.spend.openrouter_api_key") == "openrouter.spend"
    assert doctor.anchor_for("not.a.check") is None


def test_links_name_the_guide_and_a_real_anchor():
    check = doctor.Check("fail", "Telegram getMe", "telegram.token", "telegram", "Check TELEGRAM_BOT_TOKEN.")
    assert doctor.format_check(check).endswith(" → docs/guides/troubleshooting.md#telegram.token")
    assert doctor.format_check(doctor.Check("ok", "owner", "owner", "owner", "Claimed.")) == "ok owner: Claimed."
