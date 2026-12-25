"""`dom setup`: where the studio runs (same machine, rented cloud GPU, or external APIs only)."""

import stat

import pytest

from dom import cli
from dom.config import load_config
from dom.home import init_home
from dom.onboarding import terminal
from dom.onboarding.notices import ZDR_RECOMMENDATION
from dom.onboarding.steps.studio import _apply_studio_path

TOKEN = "studio-token-value-0001"


@pytest.fixture
def home(tmp_path):
    root = tmp_path / "home"
    init_home(root)
    return root


def apply(home, path, **kwargs):
    return _apply_studio_path(home, path, **kwargs)[1]


def wizard(home, answers):
    """The live `dom setup <home> studio` flow; running out of answers ends it like Ctrl-D."""
    said, left = [], iter(answers)

    def ask(_):
        for answer in left:
            return answer
        raise EOFError

    code = terminal.run_setup(
        home, module="studio", offline=True, new_claim_code=False, studio_path=None, studio_url="",
        running_pid=lambda _: None, run_bot=None, ask=ask, ask_secret=ask, say=said.append, tty=True,
    )
    return code, "\n".join(said)


def test_local_path_points_at_this_machine_and_keeps_the_token_in_env(home):
    todo = apply(home, "local", token=TOKEN)
    studio = load_config(home).studio
    assert studio.enabled and studio.base_url == "http://127.0.0.1:8080" and todo == []
    assert (home / ".env").read_text().endswith(f"STUDIO_TOKEN={TOKEN}\n")
    assert TOKEN not in (home / "config.toml").read_text()
    assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600
    assert "# Dom instance config." in (home / "config.toml").read_text()  # comments survive
    assert (home / "config.toml.bak").is_file()


def test_local_path_without_a_token_says_where_to_put_it(home):
    todo = apply(home, "local", base_url="http://localhost:9000")
    assert load_config(home).studio.base_url == "http://localhost:9000"
    assert todo == ["Put the studio's token in .env as STUDIO_TOKEN, then restart Dom."]
    assert not (home / ".env").exists()


def test_cloud_path_needs_a_remote_address_and_a_token(home):
    before = (home / "config.toml").read_text()
    for kwargs in ({}, {"base_url": "http://gpu.example.test:8080"}, {"token": TOKEN}):
        with pytest.raises(ValueError, match="address and its token"):
            apply(home, "cloud", **kwargs)
    assert (home / "config.toml").read_text() == before
    apply(home, "cloud", base_url="http://gpu.example.test:8080", token=TOKEN)
    studio = load_config(home).studio
    assert studio.enabled and studio.base_url == "http://gpu.example.test:8080"
    assert stat.S_IMODE((home / ".env").stat().st_mode) == 0o600 and TOKEN in (home / ".env").read_text()


def test_apis_only_path_turns_the_studio_off_and_sets_cloud_backups(home):
    todo = apply(home, "apis")
    config = load_config(home)
    studio = config.studio
    assert not studio.enabled and studio.base_url == "" and studio.voice and studio.images
    assert [b.provider for b in studio.voice_fallbacks] == ["openrouter_tts"]
    assert [b.provider for b in studio.image_fallbacks] == ["openrouter_image"]
    assert studio.video_fallbacks == ()  # no video endpoint is zero-data-retention: a deliberate choice later
    assert {b.api_key_env for b in studio.fallbacks} == {"OPENROUTER_MEDIA_API_KEY"}
    assert any("OPENROUTER_MEDIA_API_KEY" in line for line in todo)


def test_apis_path_keeps_backups_the_owner_already_chose(home):
    (home / "config.toml").write_text(
        (home / "config.toml").read_text()
        + '\n[[studio.voice_fallbacks]]\nprovider = "openrouter_tts"\nmodel = "my/voice-model"\napi_key_env = "MY_MEDIA_KEY"\n'
    )
    apply(home, "apis")
    studio = load_config(home).studio
    assert [b.model for b in studio.voice_fallbacks] == ["my/voice-model"]
    assert [b.model for b in studio.image_fallbacks] == ["google/gemini-2.5-flash-image"]


def test_a_bad_address_changes_nothing(home):
    before = (home / "config.toml").read_text()
    with pytest.raises(ValueError):
        apply(home, "local", base_url="studio.example.test/v1", token=TOKEN)
    assert (home / "config.toml").read_text() == before and not (home / ".env").exists()
    with pytest.raises(ValueError):
        apply(home, "local", base_url="http://localhost:9000", token="two words")
    assert (home / "config.toml").read_text() == before and not (home / ".env").exists()


def test_the_cli_takes_flags_and_skips_the_questions(home, monkeypatch, capsys):
    monkeypatch.setattr("builtins.input", lambda _="": pytest.fail("asked"))
    monkeypatch.setattr("getpass.getpass", lambda _="": "")
    assert cli.main(["setup", str(home), "--studio", "apis"]) == 0
    assert not load_config(home).studio.enabled and load_config(home).studio.voice_fallbacks
    assert capsys.readouterr().out.count(ZDR_RECOMMENDATION) == 1
    assert cli.main(["setup", str(home), "--studio", "local", "--studio-url", "http://localhost:9000"]) == 0
    assert load_config(home).studio.base_url == "http://localhost:9000"


def test_the_wizard_asks_before_replacing_studio_settings_and_keeps_them_when_declined(home):
    # Review of #84: setup rewrote an existing studio configuration without asking.
    apply(home, "cloud", base_url="http://gpu.example.test:8080", token=TOKEN)
    before = (home / "config.toml").read_text()
    code, said = wizard(home, ["3", "", "n"])  # external APIs, no media key, don't apply
    assert code == 0 and TOKEN not in said
    assert (home / "config.toml").read_text() == before
    code, _ = wizard(home, ["3", "", "y"])
    assert code == 0 and load_config(home).studio.enabled is False


def test_the_wizard_refuses_a_bot_token_as_the_studio_token(home):
    bot_token = str(int("1234" + "5678")) + ":" + "AB" * 18
    code, said = wizard(home, ["2", "http://gpu.example.test:8080", bot_token])
    assert code != 0
    assert "bot token" in said
    assert bot_token not in said
    assert not (home / ".env").exists()
