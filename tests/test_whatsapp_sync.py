"""Reconciling the window with what the other end acknowledged: edits, deletions, loss, replay and rebuilt stores."""

import json
import time

import pytest

from dom.whatsapp import protocol, reader, settings, snapshot as snapshots, sync
from wa_fixtures import DIRECT, FakeWhatsApp, allow, copy, reader_paths


class Mac:
    def __init__(self, root):
        self.paths = reader_paths(root)
        self.app = FakeWhatsApp(self.paths.database)
        self.chat = self.app.chat(f"sam{DIRECT}", 0, "Sam")
        [self.allowed] = allow(self.paths, (f"sam{DIRECT}", "Sam", "direct"))
        self.key = settings.load_key(self.paths)
        self.manifest = sync.new_manifest()

    def run(self, now=None, days=14):
        now = now or time.time()
        with snapshots.snapshot(self.paths, copy) as taken:
            run, _ = reader._collect(taken, self.paths, days, now)
        batches, self.manifest = sync.plan(self.manifest, run, self.key, now - days * 86_400, now)
        return batches

    def ack(self, batch, **changes):
        ack = {"v": 1, "batch_id": batch["batch_id"], "seq": batch["seq"], "held": [],
               "approved": [self.allowed.id], "store_empty": False, **changes}
        self.manifest = sync.apply_ack(self.manifest, batch, ack, self.key)

    def sync(self, **changes):
        batches = self.run(**changes)
        for batch in batches:
            self.ack(batch)
        return ([r["text"] for b in batches for r in b["upserts"]], [d for b in batches for d in b["deletes"]])

    def start(self):
        """Announce the chat and have the other end approve it."""
        [batch] = self.run()
        assert batch["upserts"] == [] and [c["label"] for c in batch["chats"]] == ["Sam"]
        self.ack(batch)


@pytest.fixture
def mac(tmp_path):
    mac = Mac(tmp_path)
    yield mac
    mac.app.close()


def test_a_new_chat_is_announced_without_messages_until_approved(mac):
    mac.app.message(mac.chat, "hello")
    [batch] = mac.run()
    mac.ack(batch, approved=[])
    assert mac.sync()[0] == []  # that ack approves it
    assert mac.sync()[0] == ["hello"]


def test_insert_edit_and_delete(mac):
    mac.start()
    first = mac.app.message(mac.chat, "one")
    assert mac.sync() == (["one"], [])
    assert mac.sync() == ([], [])
    mac.app.db.execute("UPDATE ZWAMESSAGE SET ZTEXT = 'one, edited' WHERE Z_PK = ?", (first,))
    assert mac.sync() == (["one, edited"], [])
    mac.app.db.execute("DELETE FROM ZWAMESSAGE WHERE Z_PK = ?", (first,))
    upserts, deletes = mac.sync()
    assert upserts == [] and len(deletes) == 1
    assert mac.sync() == ([], [])


def test_deleted_for_everyone_is_a_deletion(mac):
    mac.start()
    row = mac.app.message(mac.chat, "oops")
    mac.sync()
    mac.app.db.execute("UPDATE ZWAMESSAGE SET ZMESSAGETYPE = 14, ZTEXT = NULL WHERE Z_PK = ?", (row,))
    assert len(mac.sync()[1]) == 1


def test_late_history_arrives_and_old_rows_age_out_quietly(mac):
    mac.start()
    mac.app.message(mac.chat, "recent", ago=60)
    mac.sync()
    mac.app.message(mac.chat, "synced late", ago=3 * 86_400)
    assert mac.sync() == (["synced late"], [])
    assert mac.sync(days=1) == ([], [])
    assert len(mac.manifest["chats"][mac.allowed.id]["messages"]) == 1


def test_a_lost_ack_resends_and_a_stale_one_changes_nothing(mac):
    mac.start()
    row = mac.app.message(mac.chat, "one")
    [first] = mac.run()
    [again] = mac.run()
    assert [r["text"] for r in again["upserts"]] == ["one"] and again["seq"] > first["seq"]
    before = json.dumps(mac.manifest)
    mac.ack(first, batch_id="0" * 32)
    assert json.dumps(mac.manifest) == before
    mac.app.db.execute("DELETE FROM ZWAMESSAGE WHERE Z_PK = ?", (row,))
    assert len(mac.sync()[1]) == 1  # never acknowledged, but it may have arrived


def test_a_held_chat_is_not_marked_delivered(mac):
    mac.start()
    mac.app.message(mac.chat, "one")
    [batch] = mac.run()
    mac.ack(batch, held=[mac.allowed.id])
    assert mac.sync()[0] == ["one"]


def test_an_empty_store_is_refilled(mac):
    mac.start()
    mac.app.message(mac.chat, "one")
    mac.sync()
    mac.app.message(mac.chat, "two")
    [batch] = mac.run()
    mac.ack(batch, store_empty=True)
    assert mac.sync()[0] == ["one"]


def test_duplicate_stanza_ids_stay_apart_and_row_numbers_do_not_matter(mac):
    mac.start()
    mac.app.message(mac.chat, "first", stanza="same", ago=100)
    mac.app.message(mac.chat, "second", stanza="same", ago=50)
    mac.app.message(mac.chat, "plain")
    assert sorted(mac.sync()[0]) == ["first", "plain", "second"]
    mac.app.db.execute("UPDATE ZWAMESSAGE SET Z_PK = Z_PK + 1000")
    assert mac.sync() == ([], [])


def test_a_rebuilt_store_holds_deletions_until_it_has_been_reported(mac):
    mac.start()
    mac.app.message(mac.chat, "kept")
    gone = mac.app.message(mac.chat, "not in the new store")
    mac.sync()
    mac.app.db.execute("UPDATE Z_METADATA SET Z_UUID = 'store-two'")
    mac.app.db.execute("DELETE FROM ZWAMESSAGE WHERE Z_PK = ?", (gone,))
    for _ in range(2):  # unacknowledged: still held
        [batch] = mac.run()
        assert batch["status"]["store_changed"] and batch["deletes"] == []
    mac.ack(batch)
    [batch] = mac.run()
    assert not batch["status"]["store_changed"] and len(batch["deletes"]) == 1


def test_a_missing_chat_is_not_emptied(mac):
    mac.start()
    mac.app.message(mac.chat, "one")
    mac.sync()
    mac.app.db.execute("DELETE FROM ZWACHATSESSION")
    [batch] = mac.run()
    assert batch["deletes"] == [] and batch["forget"] == [] and batch["status"]["missing_chats"] == [mac.allowed.id]


def test_a_failed_run_carries_no_content_and_deletes_nothing(mac):
    mac.start()
    mac.app.message(mac.chat, "one")
    mac.sync()
    failed = sync.Run("schema_changed", allowed=(mac.allowed,))
    [batch], manifest = sync.plan(mac.manifest, failed, mac.key, time.time() - 86_400 * 14, time.time())
    assert batch["upserts"] == batch["deletes"] == batch["forget"] == []
    assert manifest["chats"] == mac.manifest["chats"]


def test_a_removed_chat_is_forgotten_until_that_is_acknowledged(mac):
    mac.start()
    settings.save_allowlist(mac.paths, ())
    for _ in range(2):
        [batch] = mac.run()
        assert batch["forget"] == [mac.allowed.id]
    mac.ack(batch, approved=[])
    assert mac.run()[0]["forget"] == []


def test_the_manifest_holds_no_text(mac):
    mac.start()
    mac.app.message(mac.chat, "canary words")
    mac.sync()
    assert "canary" not in json.dumps(mac.manifest) and "Sam" not in json.dumps(mac.manifest)


def test_large_windows_split_into_capped_batches(mac):
    mac.start()
    mac.app.db.execute("BEGIN")
    for number in range(2100):
        mac.app.message(mac.chat, f"{number} " + "é" * 700, ago=number + 1)
    mac.app.db.execute("COMMIT")
    batches = mac.run()
    assert len(batches) > 1 and sum(len(b["upserts"]) for b in batches) == 2100
    assert all(len(protocol.encode(b)) <= protocol.MAX_BYTES and len(b["upserts"]) <= protocol.MAX_MESSAGES for b in batches)
    assert [b["seq"] for b in batches] == sorted({b["seq"] for b in batches})
