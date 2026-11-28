import pytest
from pydantic import ValidationError

from dom.config import Config, load_config, save_owner

MINIMAL = """\
[models.chat]
base_url = "https://example.test/v1"
model = "some/model"
api_key_env = "TEST_KEY"
"""


def write(home, text):
    (home / "config.toml").write_text(text)


def test_defaults_when_minimal_toml(tmp_path):
    write(tmp_path, MINIMAL)
    cfg = load_config(tmp_path)
    assert cfg.owner_id is None
    assert cfg.desktop_mode == "off"
    assert (cfg.window_budget_tokens, cfg.window_keep_tokens, cfg.window_size) == (32000, 20000, 500)
    assert cfg.presence.seen_reaction is True
    assert cfg.timezone == "UTC"
    assert cfg.models["chat"].model == "some/model"
    assert cfg.models["drafting"].model == "anthropic/claude-haiku-5.5"
    assert cfg.models["drafting"].reasoning_effort == "low"
    assert cfg.home == tmp_path


def test_drafting_can_use_a_compatible_endpoint_without_a_key_or_effort(tmp_path):
    write(tmp_path, MINIMAL + '\n[models.drafting]\nbase_url = "https://example.test/v1"\nmodel = "draft"\n')
    endpoint = load_config(tmp_path).models["drafting"]
    assert endpoint.model == "draft"
    assert endpoint.api_key_env is None
    assert endpoint.reasoning_effort is None


def test_seen_reaction_can_be_switched_off(tmp_path):
    write(tmp_path, MINIMAL + "\n[presence]\nseen_reaction = false\n")
    assert load_config(tmp_path).presence.seen_reaction is False


def test_secret_prefers_dotenv_over_environ(tmp_path, monkeypatch):
    write(tmp_path, MINIMAL)
    (tmp_path / ".env").write_text("# c\nTEST_KEY=from-file\nOTHER = spaced \n")
    monkeypatch.setenv("TEST_KEY", "from-env")
    monkeypatch.setenv("ONLY_ENV", "env-only")
    cfg = load_config(tmp_path)
    assert cfg.secret("TEST_KEY") == "from-file"
    assert cfg.secret("OTHER") == "spaced"
    assert cfg.secret("ONLY_ENV") == "env-only"
    assert cfg.secret("MISSING_KEY") is None


def test_save_owner_preserves_other_lines(tmp_path):
    text = "# my config\ntimezone = \"UTC\"\n\n" + MINIMAL + "# trailing\n"
    write(tmp_path, text)
    save_owner(tmp_path, 111)
    out = (tmp_path / "config.toml").read_text()
    assert "# my config" in out and "# trailing" in out
    assert out.count("[models.chat]") == 1
    assert load_config(tmp_path).owner_id == 111
    assert load_config(tmp_path).timezone == "UTC"
    # second save replaces rather than duplicates
    save_owner(tmp_path, 222)
    out = (tmp_path / "config.toml").read_text()
    assert out.count("owner_id") == 1
    assert load_config(tmp_path).owner_id == 222


def test_unknown_desktop_mode_rejected(tmp_path):
    write(tmp_path, MINIMAL + '\n[desktop]\nmode = "cloud"\n')
    with pytest.raises(ValidationError):
        load_config(tmp_path)


def test_save_owner_sets_root_key_not_a_nested_one(tmp_path):
    import tomllib
    (tmp_path / "config.toml").write_text('timezone = "UTC"\n\n[extra]\nowner_id = 5\n')
    save_owner(tmp_path, 111)
    raw = tomllib.loads((tmp_path / "config.toml").read_text())
    assert raw["owner_id"] == 111
    assert raw["extra"]["owner_id"] == 5
    assert load_config(tmp_path).owner_id == 111


def test_save_owner_replaces_only_root_line_and_leaves_no_temp_files(tmp_path):
    (tmp_path / "config.toml").write_text('owner_id = 1\n[extra]\nowner_id = 5\n')
    save_owner(tmp_path, 7)
    assert (tmp_path / "config.toml").read_text() == 'owner_id = 7\n[extra]\nowner_id = 5\n'
    assert sorted(p.name for p in tmp_path.iterdir()) == ["config.toml"]


def test_failed_save_keeps_claim_code_and_config(tmp_path):
    from dom.claim import try_claim, write_claim_code
    bad = "this is = not [valid toml"
    (tmp_path / "config.toml").write_text(bad)
    code = write_claim_code(tmp_path)
    config = Config(home=tmp_path)
    assert try_claim(tmp_path, config, 111, "private", code) is False
    assert (tmp_path / ".claim").exists()
    assert (tmp_path / "config.toml").read_text() == bad


def test_daily_spend_cap_default_and_override(tmp_path):
    write(tmp_path, MINIMAL)
    assert load_config(tmp_path).daily_spend_cap_usd == 1.0
    write(tmp_path, "daily_spend_cap_usd = 0\n" + MINIMAL)
    assert load_config(tmp_path).daily_spend_cap_usd == 0


def test_legacy_single_desktop_becomes_one_host(tmp_path):
    write(tmp_path, MINIMAL + '\n[desktop]\nmode = "local"\nlan_probes = ["192.0.2.1:443"]\n')
    (host,) = load_config(tmp_path).desktop_hosts
    assert (host.name, host.mode, host.max_containers, host.memory_floor_mb) == ("default", "local", 1, 512)

    write(tmp_path, MINIMAL + '\n[desktop]\nmode = "remote"\nurl = "https://sandbox.example.test"\n'
                              'remote_isolation_confirmed = true\n')
    (host,) = load_config(tmp_path).desktop_hosts
    assert (host.name, host.mode, host.url, host.remote_isolation_confirmed, host.memory_floor_mb) == (
        "default", "remote", "https://sandbox.example.test", True, 0,
    )

    write(tmp_path, MINIMAL)
    assert load_config(tmp_path).desktop_hosts == []


def test_desktop_hosts_table(tmp_path):
    write(tmp_path, MINIMAL + """
[desktop]
lan_probes = ["192.0.2.1:443"]

[[desktop.hosts]]
name = "pi"
mode = "local"
max_containers = 2
min_free_memory_mb = 900

[[desktop.hosts]]
name = "studio"
mode = "remote"
url = "https://studio.example.test"
min_free_memory_mb = 16384
""")
    config = load_config(tmp_path)
    assert config.desktop_mode == "local"  # hosts alone switch the desktop on
    assert [(h.name, h.mode, h.max_containers, h.memory_floor_mb) for h in config.desktop_hosts] == [
        ("pi", "local", 2, 900), ("studio", "remote", 1, 16384),
    ]


@pytest.mark.parametrize("hosts, message", [
    ('[[desktop.hosts]]\nname = "Pi"\nmode = "local"\n', "name"),
    ('[[desktop.hosts]]\nname = "a"\nmode = "local"\n[[desktop.hosts]]\nname = "a"\nmode = "local"\n', "unique"),
    ('[[desktop.hosts]]\nname = "a"\nmode = "local"\n[[desktop.hosts]]\nname = "b"\nmode = "local"\n', "one local"),
    ('[[desktop.hosts]]\nname = "a"\nmode = "remote"\nmax_containers = 2\n', "one container"),
    ('[[desktop.hosts]]\nname = "a"\nmode = "local"\nmax_containers = 0\n', "max_containers"),
    ('[[desktop.hosts]]\nname = "a"\nmode = "remote"\nurl = "https://a.example.org"\nguest = true\n', "remote_isolation_confirmed"),
    ('[[desktop.hosts]]\nname = "a"\nmode = "local"\nguest = true\n', "only for a dedicated remote"),
])
def test_invalid_desktop_hosts_rejected(tmp_path, hosts, message):
    write(tmp_path, MINIMAL + "\n[desktop]\n" + hosts)
    with pytest.raises(ValidationError, match=message):
        load_config(tmp_path)


def test_mode_off_disables_listed_hosts(tmp_path):
    write(tmp_path, MINIMAL + '\n[desktop]\nmode = "off"\n[[desktop.hosts]]\nname = "pi"\nmode = "local"\n')
    config = load_config(tmp_path)
    assert config.desktop_mode == "off" and config.desktop_hosts == []


def test_legacy_chat_fallback_is_read_as_chat_fallbacks_without_rewriting_the_file(tmp_path):
    text = MINIMAL + """
[models.chat_fallback]
base_url = "https://backup.example.test/v1"
model = "backup"
api_key_env = "BACKUP_KEY"
"""
    write(tmp_path, text)
    cfg = load_config(tmp_path)
    assert [endpoint.model for endpoint in cfg.providers("chat")] == ["some/model", "backup"]
    assert "chat_fallback" not in cfg.models and "fallback" not in cfg.models
    assert cfg.providers("drafting")[0].model == "anthropic/claude-haiku-5.5"
    assert cfg.models["triage"].model == "~typesafe/jev-latest"
    assert "BACKUP_KEY" in cfg.secret_names()
    assert (tmp_path / "config.toml").read_text() == text


def test_the_fallback_role_becomes_chat_last_fallbacks_in_the_same_order(tmp_path):
    """Chat always tried its own fallbacks, then the backup role's primary and fallbacks: the chain is unchanged."""
    write(tmp_path, MINIMAL + """
[[models.chat.fallbacks]]
base_url = "https://one.example.test/v1"
model = "chat-backup"

[models.fallback]
base_url = "https://two.example.test/v1"
model = "role-primary"
reasoning_effort = "low"
input = ["text", "image"]

[[models.fallback.fallbacks]]
base_url = "https://three.example.test/v1"
model = "role-backup"

[models.chat_fallback]
base_url = "https://ignored.example.test/v1"
model = "older-name"
""")
    cfg = load_config(tmp_path)
    chain = cfg.providers("chat")
    assert [endpoint.model for endpoint in chain] == ["some/model", "chat-backup", "role-primary", "role-backup"]
    assert chain[2].reasoning_effort == "low" and chain[2].input == ("text", "image")
    assert set(cfg.models) == {"chat", "triage", "media", "drafting"}


def test_a_fallback_role_without_chat_is_the_chat_chain():
    from dom.config import fold_legacy_fallback

    legacy = {"base_url": "https://two.example.test/v1", "model": "m", "fallbacks": [{"base_url": "https://x.test/v1", "model": "n"}]}
    original = {"fallback": legacy}
    assert fold_legacy_fallback(original) == {"chat": legacy}
    assert original == {"fallback": legacy}  # the caller's table is left alone
    assert fold_legacy_fallback({"chat": {"model": "a"}}) == {"chat": {"model": "a"}}
    from dom.config import ModelEndpoint

    built = fold_legacy_fallback({"chat": ModelEndpoint(base_url="https://a.test/v1", model="a"),
                                  "fallback": ModelEndpoint(base_url="https://b.test/v1", model="b")})
    assert [item["model"] for item in built["chat"]["fallbacks"]] == ["b"]  # an endpoint built in code folds too


@pytest.mark.parametrize(("extra", "message"), [
    ('[models]\nfallback = "some/model"\n', "models.fallback must be a table"),
    ('[models]\nchat_fallback = 3\n', "models.chat_fallback must be a table"),
    ('[models.fallback]\nbase_url = "https://b.test/v1"\nmodel = "b"\nfallbacks = "x"\n', "models.fallback.fallbacks must be a list"),
])
def test_a_legacy_fallback_that_is_not_a_table_fails_validation(tmp_path, extra, message):
    write(tmp_path, extra + MINIMAL)
    with pytest.raises(ValueError, match=message):
        load_config(tmp_path)


def test_a_malformed_chat_is_reported_rather_than_replaced_by_the_legacy_role():
    from dom.config import fold_legacy_fallback

    legacy = {"base_url": "https://b.test/v1", "model": "b"}
    assert fold_legacy_fallback({"chat": "oops", "fallback": legacy}) == {"chat": "oops", "fallback": legacy}


def test_triage_may_list_fallbacks_but_other_tables_may_not(tmp_path):
    write(tmp_path, MINIMAL + """
[models.triage]
base_url = "https://openrouter.ai/api/alpha"
model = "~typesafe/jev-latest"
api_key_env = "OPENROUTER_API_KEY"

[[models.triage.fallbacks]]
base_url = "https://decide.example.test/api/alpha"
model = "decider"
api_key_env = "DECIDE_KEY"
""")
    cfg = load_config(tmp_path)
    assert [endpoint.model for endpoint in cfg.providers("triage")] == ["~typesafe/jev-latest", "decider"]
    assert "DECIDE_KEY" in cfg.secret_names()
    assert ("triage.fallbacks[0]", cfg.models["triage"].fallbacks[0]) in list(cfg.model_endpoints())
    write(tmp_path, MINIMAL + """
[models.other]
base_url = "https://x.example.test/v1"
model = "x"

[[models.other.fallbacks]]
base_url = "https://y.example.test/v1"
model = "y"
""")
    with pytest.raises(ValueError, match="cannot have fallbacks"):
        load_config(tmp_path)


def test_nested_fallback_secrets_and_addresses_are_discovered(tmp_path):
    from dom.config import host_places, replace_host
    import tomllib

    text = MINIMAL + """
[[models.chat.fallbacks]]
base_url = "http://192.0.2.4:8000/v1"
model = "local-backup"
api_key_env = "BACKUP_KEY"
"""
    write(tmp_path, text)
    assert host_places(tomllib.loads(text))["192.0.2.4"] == ["models.chat.fallbacks[0].base_url"]
    assert "BACKUP_KEY" in load_config(tmp_path).secret_names()
    replace_host(tmp_path, "192.0.2.4", "192.0.2.5")
    assert load_config(tmp_path).providers("chat")[1].base_url == "http://192.0.2.5:8000/v1"
