import re
import subprocess
import sys
import tomllib
from pathlib import Path

from dom.config import AcpAgent, ActiveContextConfig, AskFirstConfig, BetweenChatsConfig, Config, DesktopConfig, DesktopHost, GuestDesktopConfig, JobsConfig, ModelEndpoint, PluginsConfig, KnowledgeConfig, MemoryConfig, OpenersConfig, PresenceConfig, ProviderSetup, SelfWorkConfig, SttConfig, StudioConfig, StudioTier, StudioTimeouts, T3Config, TracerConfig, UpdateConfig, WebConfig, WorkspaceConfig, WorldConfig

ROOT = Path(__file__).resolve().parents[1]


def test_configuration_reference_matches_generator():
    generated = subprocess.check_output(
        [sys.executable, "scripts/config_reference.py"], cwd=ROOT, text=True,
    )
    assert generated == (ROOT / "docs/reference/configuration.md").read_text()


def test_configuration_reference_has_every_toml_key():
    doc = (ROOT / "docs/reference/configuration.md").read_text()
    root = Config.model_fields.keys() - {"home", "models", "provider_setups", "desktop_mode", "desktop", "openers", "ask_first", "assistant", "jobs", "plugins", "dispatch", "presence", "self_work", "selftest", "stt", "video_links", "workspace", "studio", "knowledge", "memory", "world", "web", "tracer", "t3", "acp", "update", "active_context", "between_chats"}
    for name in root:
        assert f"| `{name}` |" in doc
    for section, model in (
        ("desktop", DesktopConfig), ("models.<name>", ModelEndpoint), ("providers.<name>", ProviderSetup),
        ("desktop.guest", GuestDesktopConfig), ("web", WebConfig), ("openers", OpenersConfig), ("ask_first", AskFirstConfig), ("presence", PresenceConfig), ("self_work", SelfWorkConfig), ("stt", SttConfig), ("t3", T3Config), ("update", UpdateConfig), ("knowledge", KnowledgeConfig), ("memory", MemoryConfig), ("world", WorldConfig), ("tracer", TracerConfig), ("workspace", WorkspaceConfig),
        ("active_context", ActiveContextConfig), ("jobs", JobsConfig), ("plugins", PluginsConfig), ("between_chats", BetweenChatsConfig),
    ):
        for name in model.model_fields:
            assert f"| `{section}.{name}` |" in doc
    for name in AcpAgent.model_fields:
        assert f"| `acp.<name>.{name}` |" in doc
    for name in StudioConfig.model_fields.keys() - {"limits", "timeouts"}:
        assert f"| `studio.{name}` |" in doc
    for scope in ("owner_dm", "friend_dm", "group"):
        for name in StudioTier.model_fields:
            assert f"| `studio.limits.{scope}.{name}` |" in doc
    for name in StudioTimeouts.model_fields:
        assert f"| `studio.timeouts.{name}` |" in doc
    for name in DesktopHost.model_fields:
        assert f"| `desktop.hosts[].{name}` |" in doc
    assert "| `desktop.mode` | `\"off\"` |" in doc
    assert "| `owner_id` | Unset |" in doc
    assert "| `models.chat_fallback` | Optional" in doc


def test_readme_links_to_the_release_guides():
    readme = (ROOT / "README.md").read_text()
    for guide in ("getting-started/quick-start.md", "reference/configuration.md", "concepts/privacy.md"):
        assert f"docs/{guide}" in readme
        assert (ROOT / "docs" / guide).is_file()


def test_docs_index_lists_every_public_page():
    docs = ROOT / "docs"
    index = (docs / "README.md").read_text()
    for page in sorted(docs.glob("*/*.md")):
        path = page.relative_to(docs)
        if path.parts[0] != "superpowers":
            assert f"]({path})" in index, path


def test_changelog_lists_releases_newest_first_and_pending_changes_live_in_fragments():
    headings = [line for line in (ROOT / "CHANGELOG.md").read_text().splitlines() if line.startswith("## ")]
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert re.fullmatch(rf"## \[{re.escape(version)}\] - \d{{4}}-\d{{2}}-\d{{2}}", headings[0])  # the newest release is the packaged one
    assert all(re.fullmatch(r"## \[\d+\.\d+\.\d+\] - \d{4}-\d{2}-\d{2}", h) for h in headings)
    assert (ROOT / "changelog.d/README.md").is_file()


def test_memory_guide_and_release_notes_describe_review_and_archiving():
    guide = (ROOT / "docs/concepts/memory.md").read_text()
    changelog = (ROOT / "CHANGELOG.md").read_text()
    release = changelog.split("## [0.9.5]", 1)[1].split("\n## ", 1)[0]
    for doc in (guide, release):
        text = " ".join(doc.split())
        assert "Almost-full warnings appear only in Memory health." in text
        assert re.search(r"Notices about imports[^.]+ open (?:the )?Review", text)
        assert "owner-DM memory pass writes only to `USER.md` and `NOTES.md`." in text


def test_contributing_explains_cutting_a_release_from_a_tag():
    guide = (ROOT / "CONTRIBUTING.md").read_text()
    for step in ("scripts/changelog.py release X.Y.Z", "scripts/release_bundle.py X.Y.Z", "git push origin vX.Y.Z",
                 "gh release create vX.Y.Z"):
        assert step in guide
    # main has no dashboard build, so new installs start from the newest release tag.
    for start in (ROOT / "README.md", ROOT / "docs/getting-started/quick-start.md"):
        text = start.read_text()
        assert "grep -oE 'v[0-9]+\\.[0-9]+\\.[0-9]+$' | head -n 1)\n" in text, start  # no trailing comment: zsh runs it when typed
        assert 'git clone --depth 1 --branch "$tag" https://github.com/lcwlouis/dom.git' in text, start
    assert "changelog.d/" in guide and "## [Unreleased]" not in guide
    assert "Deploy from tags" in guide
    pi = (ROOT / "docs/guides/raspberry-pi.md").read_text()
    assert 'git archive "$tag"' in pi
    assert 'git fetch --depth=1 --no-tags' in pi and ':(exclude)web/screens/baseline' in pi
    assert 'test -f dom/web/static/app/index.html' in pi
