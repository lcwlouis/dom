"""scripts/room_set_export.py and scripts/room_set_pull.py on synthetic databases and folders only."""

import hashlib
import importlib.util
import json
import os
import stat
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from dom.store import Store

ROOT = Path(__file__).resolve().parents[1]


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / "scripts" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


export = load("room_set_export")
pull = load("room_set_pull")
NOW = datetime(2026, 12, 9, 12, 0, tzinfo=timezone.utc)
BIG, SMALL, PENDING, EXCLUDED = "-1001", "-1002", "-1003", "-1004"


def make_db(home: Path) -> Path:
    Store(home, owner_id=111).close()
    conn = __import__("sqlite3").connect(home / "state.db")
    for chat, status in ((BIG, "approved"), (SMALL, "approved"), (PENDING, "pending_approval"), (EXCLUDED, "approved")):
        conn.execute("INSERT INTO chats (chat_id, chat_type, visibility_scope, updated_at, authorization_status) "
                     "VALUES (?, 'supergroup', 'group', ?, ?)", (chat, NOW.isoformat(), status))
    conn.execute("INSERT INTO chats (chat_id, chat_type, visibility_scope, updated_at, authorization_status) "
                 "VALUES ('555', 'private', 'friend_dm', ?, 'approved')", (NOW.isoformat(),))
    n = 0

    def add(chat, text, *, role="user", sender=7001, minutes=0, scope="group", reply=None, media=None, **extra):
        nonlocal n
        n += 1
        cols = {"chat_id": chat, "msg_id": n, "reply_to_msg_id": reply, "sender_handle": "@sam_example",
                "sender_name": "Real Name", "is_bot": 1 if role == "assistant" else extra.pop("is_bot", 0), "role": role,
                "visibility_scope": scope, "text": text, "media_json": media, "sender_user_id": sender,
                "created_at": (NOW - timedelta(hours=1) + timedelta(minutes=minutes)).isoformat(), **extra}
        conn.execute(f"INSERT INTO messages ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})", list(cols.values()))
        return n

    for i in range(6):
        add(BIG, f"hello {i}", sender=7001 + i % 2, minutes=i)
    dom_msg = add(BIG, "hey there", role="assistant", sender=None, minutes=7)
    add(BIG, "replying to dom", sender=7003, reply=dom_msg, minutes=8)
    add(BIG, "yo @DomBot you there", sender=7001, minutes=9)
    add(BIG, "[sticker]", sender=7002, media='{"kind": "sticker"}', minutes=10)
    add(BIG, "DELETED", is_deleted=1, minutes=11)
    add(BIG, "WITHDRAWN", role="assistant", sender=None, pac_seen=2, minutes=12)
    add(BIG, "/COMMAND", is_command=1, minutes=13)
    add(BIG, "PRIVATE", scope="owner_private", minutes=14)
    add(BIG, "OTHERBOT", is_bot=1, sender=9999, minutes=15)
    add(BIG, "OLD", minutes=-60 * 24 * 40)
    for i in range(2):
        add(SMALL, f"SMALLGROUP {i}", minutes=i)
    for i in range(6):
        add(PENDING, f"PENDINGGROUP {i}", minutes=i)
        add(EXCLUDED, f"EXCLUDEDGROUP {i}", minutes=i)
        add("555", f"DMTEXT {i}", minutes=i, scope="friend_dm")
    conn.commit()
    conn.close()
    return home / "state.db"


def test_export_takes_only_approved_busy_groups_with_ordinals_and_writes_nothing(tmp_path):
    db = make_db(tmp_path)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    conn = export.connect(tmp_path)
    rows = export.export(conn, days=30, min_human=5, exclude=(EXCLUDED,), bot_username="DomBot", now=NOW)
    with pytest.raises(Exception):
        conn.execute("CREATE TABLE x (y)")  # read-only
    conn.close()
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    dump = json.dumps(rows)
    for absent in ("DELETED", "WITHDRAWN", "/COMMAND", "PRIVATE", "OTHERBOT", "OLD", "SMALLGROUP", "PENDINGGROUP",
                   "EXCLUDEDGROUP", "DMTEXT", "Real Name", "@sam_example", "7001", "7002", BIG, "[sticker]"):
        assert absent not in dump
    assert {row["group"] for row in rows} == {"g1"}
    assert {row["who"] for row in rows} == {"p1", "p2", "p3", "dom"}
    assert set(rows[0]) == {"group", "n", "role", "who", "at", "reply_to", "to_dom", "text", "media"}
    reply = next(row for row in rows if row["text"] == "replying to dom")
    dom_row = next(row for row in rows if row["role"] == "dom")
    assert reply["reply_to"] == dom_row["n"] and reply["to_dom"]
    assert next(row for row in rows if "you there" in row["text"])["to_dom"]
    assert not any(row["to_dom"] for row in rows if row["text"].startswith("hello"))
    sticker = next(row for row in rows if row["media"] == "sticker")
    assert sticker["text"] == "" and sticker["role"] == "human"


def test_export_runs_from_stdin_with_a_plain_python(tmp_path):
    make_db(tmp_path)
    with (ROOT / "scripts" / "room_set_export.py").open("rb") as script:
        done = subprocess.run([sys.executable, "-I", "-", "--home", str(tmp_path), "--min-human", "5"], stdin=script,
                              capture_output=True, cwd=tmp_path, timeout=60)
    assert done.returncode == 0, done.stderr
    lines = done.stdout.decode().splitlines()
    assert json.loads(lines[0])["schema"] == export.SCHEMA
    assert len(lines) > 5


def test_the_min_human_rule_counts_people_only(tmp_path):
    make_db(tmp_path)
    conn = export.connect(tmp_path)
    assert export.export(conn, min_human=200, now=NOW) == []
    conn.close()


# ---- the pull's target checks ------------------------------------------------------------------------------------

def test_pull_refuses_a_git_work_tree(tmp_path):
    (tmp_path / "repo" / ".git").mkdir(parents=True)
    with pytest.raises(pull.UnsafeTarget, match="git"):
        pull.check_target(tmp_path / "repo" / "sets")


def test_pull_refuses_icloud_drive(tmp_path):
    with pytest.raises(pull.UnsafeTarget, match="iCloud"):
        pull.check_target(tmp_path / "Library" / "Mobile Documents" / "com~apple~CloudDocs" / "sets")


def test_pull_refuses_a_folder_others_can_read(tmp_path):
    root = tmp_path / "sets"
    root.mkdir()
    os.chmod(root, 0o755)
    with pytest.raises(pull.UnsafeTarget, match="readable"):
        pull.check_target(root)
    os.chmod(root, 0o700)
    pull.check_target(root)


def test_save_writes_private_files_and_a_counts_only_manifest(tmp_path):
    root = pull.prepare(tmp_path / "sets")
    assert stat.S_IMODE(root.stat().st_mode) == 0o700
    raw = (json.dumps({"schema": 1, "exported_at": NOW.isoformat(), "days": 30}) + "\n"
           + json.dumps({"group": "g1", "role": "human", "text": "SECRETTEXT"}) + "\n"
           + json.dumps({"group": "g1", "role": "dom", "text": "x"}) + "\n").encode()
    folder, manifest = pull.save(root, raw, NOW)
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    for name in ("raw.jsonl", "manifest.json"):
        assert stat.S_IMODE((folder / name).stat().st_mode) == 0o600
    assert manifest["rows"] == 2 and manifest["per_group"] == {"g1": {"rows": 2, "human": 1, "dom": 1}}
    assert "SECRETTEXT" not in (folder / "manifest.json").read_text()
    assert manifest["sha256"] == hashlib.sha256(raw).hexdigest()


def test_sets_older_than_30_days_are_deleted(tmp_path):
    root = pull.prepare(tmp_path / "sets")
    for age in (31, 5):
        at = NOW - timedelta(days=age)
        header = json.dumps({"schema": 1, "exported_at": at.isoformat()}) + "\n"
        pull.save(root, header.encode(), at)
    assert pull.expire(root, NOW) == 1
    assert len(list(root.iterdir())) == 1


def test_pull_end_to_end_with_a_fake_ssh(tmp_path, capsys, monkeypatch):
    excluded = []
    monkeypatch.setattr(pull, "exclude_from_backups", excluded.append)  # never touch the real Time Machine list
    make_db(tmp_path / "home")
    fake = tmp_path / "fakessh"
    fake.write_text(f"#!/bin/sh\n# the last argument is the remote command; run it here instead\nshift\neval \"$@\"\n")
    fake.chmod(0o700)
    code = pull.main(["--ssh", f"{fake} host", "--remote", f"{sys.executable} -I", "--home", str(tmp_path / "home"),
                      "--root", str(tmp_path / "sets")])
    out = capsys.readouterr().out
    assert code == 0
    assert "rows in 0 groups" in out  # the synthetic groups are far below 200 human messages
    assert "hello" not in out
    assert excluded == [(tmp_path / "sets").resolve()]
