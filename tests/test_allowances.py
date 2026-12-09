"""Allowances (stage 5 safety spec §4.3, PR S3): one table, one module, one list on Access."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timezone

import httpx
import pytest

from dom import allowances
from dom.config import WebConfig, set_dotenv
from dom.web.app import create_app
from dom.web.auth import Auth

TOKEN = "dev-token-" + "a" * 32
ORIGIN = "http://127.0.0.1:8080"
HEADERS = {"Authorization": f"Bearer {TOKEN}", "Origin": ORIGIN}
AT = datetime(2026, 12, 9, 10, 0, tzinfo=timezone.utc)


def web_client(app):
    set_dotenv(app.home.root, "DEV_DASH_TOKEN", TOKEN)
    app.config = app.config.model_copy(update={
        "web": WebConfig(enabled=True, bind="127.0.0.1", port=8080, dev_token_env="DEV_DASH_TOKEN"),
    })
    web = create_app(app, Auth(app.config))
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=web), base_url=ORIGIN)


async def test_add_list_check_and_remove(make_app):
    store = make_app().store
    invite = await store.pac_tx(allowances.add, "calendar_invite", "", "  Sam@Example.ORG ", via="card", now=AT)
    again = await store.pac_tx(allowances.add, "calendar_invite", "", "sam@example.org", via="dashboard", now=AT)
    assert again == invite  # one row per (kind, subject, target); the first one's origin stays
    await store.pac_tx(allowances.add, "plugin_secret", "bus-api-key", "bus-times", via="approval", now=AT)

    rows = await store.pac_read(allowances.list_all)
    assert [(r["kind"], r["subject"], r["target"]) for r in rows] == [
        ("plugin_secret", "bus-api-key", "bus-times"), ("calendar_invite", "", "sam@example.org"),
    ]
    assert rows[1]["made_via"] == "card" and rows[1]["created_at"] == AT.isoformat()
    assert rows[1]["label"] == "Calendar invites"

    assert await store.pac_read(allowances.allowed, "calendar_invite", "", "SAM@example.org")
    assert not await store.pac_read(allowances.allowed, "calendar_invite", "", "sam@example.org.example.net")
    assert not await store.pac_read(allowances.allowed, "plugin_secret", "bus-api-key", "other-plugin")
    assert not await store.pac_read(allowances.allowed, "plugin_secret", "", "bus-times")

    assert await store.pac_tx(allowances.remove, invite)
    assert not await store.pac_read(allowances.allowed, "calendar_invite", "", "sam@example.org")  # the next check fails
    assert not await store.pac_tx(allowances.remove, invite)


@pytest.mark.parametrize(("kind", "subject", "target"), [
    ("calendar_invite", "", "not an address"),
    ("calendar_invite", "", "no-at-sign.example.org"),
    ("calendar_invite", "", "sam@"),
    ("calendar_invite", "x", "sam@example.org"),
    ("plugin_secret", "", "bus-times"),
    ("site_secret", "key", ""),
    ("everything", "", "sam@example.org"),
    ("plugin_secret", "k" * 400, "bus-times"),
    ("calendar_invite", "", "\u212aim@example.org"),  # the Kelvin sign lower-cases to an ASCII k
    ("calendar_invite", "", "\u0130sam@example.org"),  # dotted capital I lower-cases to two characters
    ("calendar_invite", "", "sam@team@example.org"),
    ("calendar_invite", "", "@" + "example.org"),  # no local part
])
async def test_malformed_allowances_are_refused_and_never_match(make_app, kind, subject, target):
    store = make_app().store
    with pytest.raises(ValueError):
        await store.pac_tx(allowances.add, kind, subject, target, via="card")
    assert not await store.pac_read(allowances.allowed, kind, subject, target)
    with pytest.raises(ValueError):
        await store.pac_tx(allowances.add, "calendar_invite", "", "sam@example.org", via="a tool")


async def test_deleting_a_secret_removes_its_allowances(make_app):
    app = make_app()
    async with web_client(app) as client:
        req = await app.secret_requests.create(label="Bus key", reason="For bus times", target="secret", key="bus-api-key")
        await app.secret_requests.submit(token=None, request_id=req["request_id"], value="made-up-value")
        await app.store.pac_tx(allowances.add, "plugin_secret", "bus-api-key", "bus-times", via="approval")
        await app.store.pac_tx(allowances.add, "site_secret", "bus-api-key", "bus.example.org", via="card")
        await app.store.pac_tx(allowances.add, "plugin_secret", "weather-key", "weather", via="approval")
        await app.store.pac_tx(allowances.add, "calendar_invite", "", "sam@example.org", via="card")

        done = await client.post("/api/access/secrets/delete", headers=HEADERS, json={"key": "bus-api-key"})
        assert done.status_code == 200
    left = await app.store.pac_read(allowances.list_all)
    assert sorted(r["subject"] or r["target"] for r in left) == ["sam@example.org", "weather-key"]


async def test_deleting_a_secret_without_its_row_still_removes_its_allowances(make_app):
    """The metadata row can be gone (an earlier half-finished delete): the allowances must not outlive it."""
    app = make_app()
    async with web_client(app) as client:
        await app.store.pac_tx(allowances.add, "plugin_secret", "ghost-key", "bus-times", via="approval")
        await app.store.pac_tx(allowances.add, "plugin_secret", "weather-key", "weather", via="approval")
        done = await client.post("/api/access/secrets/delete", headers=HEADERS, json={"key": "ghost-key"})
        assert done.status_code == 404
    assert [r["subject"] for r in await app.store.pac_read(allowances.list_all)] == ["weather-key"]


async def test_disconnecting_google_removes_the_invite_allowances(make_app):
    app = make_app()
    await app.store.pac_tx(allowances.add, "calendar_invite", "", "sam@example.org", via="card")
    await app.store.pac_tx(allowances.add, "plugin_secret", "bus-api-key", "bus-times", via="approval")
    await app.google.disconnect()
    assert [r["kind"] for r in await app.store.pac_read(allowances.list_all)] == ["plugin_secret"]


async def test_the_routes_list_and_remove_behind_owner_auth_and_same_origin(make_app):
    app = make_app()
    made = await app.store.pac_tx(allowances.add, "calendar_invite", "", "sam@example.org", via="card", now=AT)
    async with web_client(app) as client:
        path = "/api/access/allowances"
        assert (await client.get(path)).status_code == 403  # no owner
        bearer = {"Authorization": f"Bearer {TOKEN}"}
        for site in ("cross-site", "same-site", "none"):
            assert (await client.get(path, headers={**bearer, "Sec-Fetch-Site": site})).status_code == 403
        listed = await client.get(path, headers={**bearer, "Sec-Fetch-Site": "same-origin"})
        assert listed.status_code == 200
        assert listed.json()["allowances"] == [{
            "id": made, "kind": "calendar_invite", "label": "Calendar invites", "subject": "", "target": "sam@example.org",
            "made_via": "card", "created_at": AT.isoformat(),
        }]

        remove = f"{path}/remove"
        assert (await client.post(remove, json={"id": made})).status_code == 403  # no owner
        cross = {"Authorization": f"Bearer {TOKEN}", "Origin": "https://evil.example.net"}
        assert (await client.post(remove, headers=cross, json={"id": made})).status_code == 403
        assert (await client.post(remove, headers=bearer, json={"id": made})).status_code == 403  # no Origin
        assert (await client.post(remove, headers=HEADERS, json={"id": made, "extra": 1})).status_code == 422
        assert await app.store.pac_read(allowances.allowed, "calendar_invite", "", "sam@example.org")

        gone = await client.post(remove, headers=HEADERS, json={"id": made})
        assert gone.status_code == 200 and gone.json()["allowances"] == []
        assert not await app.store.pac_read(allowances.allowed, "calendar_invite", "", "sam@example.org")
        assert (await client.post(remove, headers=HEADERS, json={"id": made})).status_code == 404


def _database_at(path, version: int) -> None:
    from dom.store.store import MIGRATIONS, MIGRATIONS_DIR

    conn = sqlite3.connect(path, isolation_level=None)
    for v, name in MIGRATIONS:
        if v > version:
            break
        conn.executescript((MIGRATIONS_DIR / name).read_text())
    assert conn.execute("PRAGMA user_version").fetchone()[0] == version
    conn.close()


def test_a_database_at_69_takes_the_allowances_migration(tmp_path):
    from dom.store.store import MIGRATIONS, TARGET_VERSION, migrate_database

    db = tmp_path / "dom.db"
    _database_at(db, 69)
    assert [(v, n) for v, n in MIGRATIONS if v > 69][0] == (70, "0069_allowances.sql")
    assert migrate_database(db) == TARGET_VERSION
    conn = sqlite3.connect(db, isolation_level=None)
    columns = [row[1] for row in conn.execute("PRAGMA table_info(allowances)")]
    assert columns == ["id", "kind", "subject", "target", "made_via", "created_at"]
    conn.execute(
        "INSERT INTO allowances (kind, subject, target, made_via, created_at) VALUES ('calendar_invite', '', 'a@b.c', 'card', 'x')"
    )
    with pytest.raises(sqlite3.IntegrityError):  # one row per (kind, subject, target)
        conn.execute(
            "INSERT INTO allowances (kind, subject, target, made_via, created_at) VALUES ('calendar_invite', '', 'a@b.c', 'dashboard', 'y')"
        )
    for bad in (
        "('everything', '', 'a@b.c', 'card', 'x')",
        "('calendar_invite', '', '', 'card', 'x')",
        "('calendar_invite', '', 'd@e.f', 'tool', 'x')",
    ):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(f"INSERT INTO allowances (kind, subject, target, made_via, created_at) VALUES {bad}")
    conn.close()
    assert migrate_database(db) == TARGET_VERSION  # running again changes nothing


def test_the_previous_schema_keeps_its_rows(tmp_path):
    """0069 only adds a table: a database at 69 with an owner secret keeps it."""
    from dom.store.store import migrate_database

    db = tmp_path / "dom.db"
    _database_at(db, 69)
    conn = sqlite3.connect(db, isolation_level=None)
    conn.execute("INSERT INTO owner_secrets (key, label, created_at, updated_at) VALUES ('k', 'K', 'x', 'x')")
    conn.close()
    migrate_database(db)
    conn = sqlite3.connect(db, isolation_level=None)
    assert conn.execute("SELECT key FROM owner_secrets").fetchall() == [("k",)]
    assert conn.execute("SELECT COUNT(*) FROM allowances").fetchone()[0] == 0
    conn.close()
