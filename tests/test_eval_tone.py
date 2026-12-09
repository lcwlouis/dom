"""`dom eval tone` and `dom eval pairs`, and the Store reads the style gates use (synthetic chats only)."""

import hashlib
from datetime import datetime, timedelta, timezone

import pytest

from dom import eval_tone
from dom.cli import main
from dom.models import StoredMessage
from dom.store import Store

OWNER = 111
NOW = datetime.now(timezone.utc)


def msg(chat, n, text, *, dom=False, sender=222, bot=False, minutes=0, scope=None):
    return StoredMessage(
        chat_id=str(chat), msg_id=n, text=text, role="assistant" if dom else "user", is_bot=dom or bot,
        sender_user_id=None if dom else sender, visibility_scope=scope or f"chat:{chat}",
        created_at=(NOW - timedelta(hours=1) + timedelta(minutes=minutes)).isoformat(),
    )


async def fill(store):
    n = 0
    for i in range(20):
        n += 1
        await store.record_new_message(msg(-100, n, f"Secret words number {i}", minutes=2 * i))
        n += 1
        await store.record_new_message(msg(-100, n, f"hidden reply — {i} lol", dom=True, minutes=2 * i + 1))
    await store.record_new_message(msg(OWNER, 1, "Private owner talk here", sender=OWNER, scope="owner_private"))
    await store.record_new_message(
        msg(OWNER, 2, "private dom bubble words", dom=True, scope="owner_private", minutes=1))


async def test_recent_bubbles_and_room_lines_keep_the_owners_private_scopes_out_of_other_chats(tmp_path):
    store = Store(tmp_path, owner_id=OWNER)
    try:
        await fill(store)
        everywhere = await store.recent_dom_bubbles(100, private=True)
        public = await store.recent_dom_bubbles(100, private=False)
        assert "private dom bubble words" in everywhere and "private dom bubble words" not in public
        assert len(public) == 20 and public[0] == "hidden reply — 19 lol"  # newest first
        lines = await store.room_lines(None, private=False)
        assert all(line.chat == "-100" for line in lines)
        assert any(line.chat == str(OWNER) for line in await store.room_lines(None, private=True))
        chat = await store.room_lines(-100, private=False)
        assert [line.who for line in chat[:2]] == ["human", "dom"]  # oldest first
    finally:
        store.close()


async def test_eval_tone_reads_only_and_prints_only_numbers(tmp_path, capsys):
    store = Store(tmp_path, owner_id=OWNER)
    await fill(store)
    store.close()
    db = tmp_path / "state.db"
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    assert main(["eval", "tone", "--home", str(tmp_path), "--days", "1"]) == 0
    out = capsys.readouterr().out
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    for private in ("Secret", "hidden", "Private", "-100", str(OWNER), "222"):
        assert private not in out
    assert "chat 1 (group)" in out and "chat 2 (dm)" in out
    assert "em or en dash" in out and "100.0%" in out  # every one of Dom's group bubbles has a dash
    assert main(["eval", "tone", "--home", str(tmp_path), "--chat", "-100"]) == 0
    assert "2 chats" not in capsys.readouterr().out


def test_eval_tone_on_a_missing_home_fails_cleanly(tmp_path, capsys):
    assert main(["eval", "tone", "--home", str(tmp_path / "nowhere")]) == 1
    assert "no database" in capsys.readouterr().out


def test_eval_tone_reads_an_older_schema(tmp_path):
    """The baseline runs from this release against an install on the one before: it never asks for this schema."""
    store = Store(tmp_path, owner_id=OWNER)
    store._conn.execute("PRAGMA user_version = 45")
    store.close()
    assert "overall" in eval_tone.tone_report(tmp_path)


def test_eval_tone_reads_a_v090_database_without_pac_seen(tmp_path):
    """The real Dom ran v0.9.0 (no `pac_seen`, which came with v0.9.1) when the baseline was due."""
    import sqlite3

    conn = sqlite3.connect(tmp_path / "state.db")
    conn.execute("CREATE TABLE messages (id INTEGER PRIMARY KEY, chat_id TEXT, role TEXT, is_bot INTEGER, "
                 "sender_user_id INTEGER, text TEXT, created_at TEXT, is_deleted INTEGER DEFAULT 0, media_json TEXT, "
                 "visibility_scope TEXT)")
    at = datetime.now(timezone.utc) - timedelta(hours=1)
    rows = [("-100", "user", 0, 7, "you coming tonight", at), ("-100", "assistant", 0, None, "yeah, after work", at)]
    conn.executemany("INSERT INTO messages (chat_id, role, is_bot, sender_user_id, text, created_at, visibility_scope) "
                     "VALUES (?, ?, ?, ?, ?, ?, 'group')", [(*row[:5], (row[5] + timedelta(minutes=n)).isoformat())
                                                             for n, row in enumerate(rows)])
    conn.execute("PRAGMA user_version = 43")
    conn.commit()
    conn.close()
    report = eval_tone.tone_report(tmp_path)
    assert "overall" in report and "chat 1 (group)" in report


async def test_eval_pairs_writes_a_page_inside_the_home_only(tmp_path, capsys):
    store = Store(tmp_path, owner_id=OWNER)
    await fill(store)
    store.close()
    out = tmp_path / "eval" / "pairs.html"
    assert main(["eval", "pairs", "--home", str(tmp_path), "--out", str(out), "--count", "5"]) == 0
    page = out.read_text(encoding="utf-8")
    assert page.count('"who"') == 10 and "Which one is the person?" in page
    assert "<script>" in page and "</script" not in page.split("<script>")[1].split("</script>")[0]
    assert main(["eval", "pairs", "--home", str(tmp_path), "--out", str(tmp_path.parent / "x.html")]) == 1
    assert "only inside the home" in capsys.readouterr().out


def test_pairs_never_cross_chats():
    from dom.style import Line

    t = datetime(2026, 11, 20, tzinfo=timezone.utc)
    lines = [
        Line("human", 1, "a1", t, "A"), Line("dom", None, "a2", t + timedelta(minutes=1), "A"),
        Line("human", 2, "a3", t + timedelta(minutes=2), "A"),
        Line("human", 1, "b1", t, "B"), Line("human", 3, "b2", t + timedelta(minutes=1), "B"),
    ]
    import random

    pairs = eval_tone.pick_pairs(lines, 10, random.Random(1))
    assert len(pairs) == 1  # chat B has no reply from Dom
    texts = {side["said"] for side in pairs[0]["sides"]}
    assert texts == {"a2", "a3"}


@pytest.mark.parametrize("payload", ["</script><script>alert(1)</script>", "a & b <i>"])
def test_the_page_cannot_be_broken_out_of(payload):
    page = eval_tone.pairs_page([{"sides": [{"who": "dom", "asked": payload, "said": payload}]}])
    data = page.split("const PAIRS = ")[1].split(";\n")[0]
    assert "<" not in data and ">" not in data and "&" not in data
    assert page.count("</script>") == 1


async def test_the_pairs_page_is_a_private_file_and_no_temp_file_is_left(tmp_path, capsys, monkeypatch):
    """N4: a directory is refused, the page is readable by its owner only, and a failed write leaves nothing behind."""
    store = Store(tmp_path, owner_id=OWNER)
    await fill(store)
    store.close()
    folder = tmp_path / "eval"
    folder.mkdir()
    assert main(["eval", "pairs", "--home", str(tmp_path), "--out", str(folder)]) == 1
    assert "is a directory" in capsys.readouterr().out
    out = folder / "pairs.html"
    assert eval_tone.write_pairs(tmp_path, out, count=3) == 3
    assert out.stat().st_mode & 0o777 == 0o600
    assert sorted(p.name for p in folder.iterdir()) == ["pairs.html"]

    def broken(*_args, **_kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(eval_tone.os, "replace", broken)
    with pytest.raises(OSError):
        eval_tone.write_pairs(tmp_path, folder / "again.html", count=3)
    assert sorted(p.name for p in folder.iterdir()) == ["pairs.html"]


async def test_the_repeat_gate_never_reads_a_reply_composed_under_an_activity_status(tmp_path):
    """Gate (Sol): PAC §6.5 keeps such a reply in the chat that heard it."""
    store = Store(tmp_path, owner_id=OWNER)
    try:
        await fill(store)
        store._conn.execute("UPDATE messages SET pac_seen = 1 WHERE text = 'hidden reply — 19 lol'")
        assert "hidden reply — 19 lol" not in await store.recent_dom_bubbles(100, private=True)
    finally:
        store.close()


def test_local_reference_terms_all_come_from_the_singapore_pack_and_match_whole_words():
    """v0.9.3 A4: the term list is the pack's own, and a plain English word is no local reference."""
    from dom import packs, style

    pack = packs.pack_text("SG").lower()
    assert all(term in pack for term in style.LOCAL_TERMS)
    for text in ("took the MRT home", "got char  kway teow for lunch", "cpf is annoying", "a Void Deck cat", "kopi?"):
        assert style.local_reference(text), text
    for text in ("grab a coffee", "the orchard was nice", "a mrtx stop", "christmas dinner", "ok"):
        assert not style.local_reference(text), text


def test_the_tone_report_counts_the_share_of_replies_with_a_local_reference(tmp_path):
    from dom import style
    from dom.style import Line

    def line(who, text, n):
        return Line(who=who, sender=222 if who == "human" else None, text=text, at=NOW + timedelta(minutes=n), chat="-1")

    said = ["took the mrt", "ok", "nice", "cool", "yeah"]
    lines = []
    for n, text in enumerate(said):
        lines += [line("human", f"hi {n}", 2 * n), line("dom", text, 2 * n + 1)]
    assert style.tells(lines)["local_reference_rate"] == pytest.approx(1 / 5)
    assert style.tells([])["local_reference_rate"] is None
    row = [r for r in eval_tone.ROWS if r[1] == "local_reference_rate"]
    assert len(row) == 1 and row[0][4] == "5% to 10% (W7)"


async def test_eval_tone_prints_the_room_style_rows(tmp_path, capsys):
    store = Store(tmp_path, owner_id=OWNER)
    await fill(store)
    await store.record_new_message(StoredMessage(
        chat_id="-100", msg_id=999, text="[sticker]", role="user", sender_user_id=222, visibility_scope="chat:-100",
        media_json='{"kind": "sticker"}', created_at=(NOW - timedelta(minutes=10)).isoformat(),
    ))
    store.close()
    assert main(["eval", "tone", "--home", str(tmp_path), "--days", "1"]) == 0
    out = capsys.readouterr().out
    for row in ("messages with an emoji", "slang: shorthand", "stickers (of all messages)", "energy now",
                "Dom's share of the last hour", "Dom's turns answered within 10 minutes", "most used emoji"):
        assert row in out
    assert "[sticker]" not in out and "Secret" not in out
    overall, group, _dm = (line for line in out.splitlines() if "stickers (of all messages)" in line)
    assert "4.8%" in group  # one sticker among the group's 21 messages
    assert "4.5%" in overall  # and among 22 overall, the owner's DM message included
