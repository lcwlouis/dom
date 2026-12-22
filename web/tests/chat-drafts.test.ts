import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  DraftBook,
  composerKey,
  destinationLabel,
  draftKey,
  recordedOutcome,
  remainder,
  type Attachment,
  type Destination,
} from "../src/lib/components/chat/drafts.ts";

// Synthetic ids only: an owner, a group and a sample chat.
const OWNER = 1001;
const GROUP_A = -2002;
const SAMPLE_CHAT = 3003;

const dm: Destination = { owner: OWNER, chat: OWNER, purpose: "message" };
const groupNote: Destination = { owner: OWNER, chat: GROUP_A, purpose: "note" };
const side: Destination = { owner: OWNER, chat: OWNER, anchor: 71, purpose: "side" };
const photo: Attachment = { kind: "photo", name: "sample.png", data: "AAAA", mime: "image/png" };

describe("draftKey", () => {
  it("keeps every part of the destination apart", () => {
    const keys = new Set([
      draftKey(dm),
      draftKey(groupNote),
      draftKey(side),
      draftKey({ ...side, anchor: null, thread: 71 }),
      draftKey({ ...dm, owner: OWNER + 1 }),
      draftKey({ ...groupNote, purpose: "message" }),
      draftKey({ ...groupNote, topic: 5 }),
      draftKey({ owner: OWNER, chat: SAMPLE_CHAT, purpose: "note" }),
    ]);
    assert.equal(keys.size, 8);
  });

  it("is the same for the same destination", () => {
    assert.equal(draftKey({ ...dm }), draftKey({ ...dm, thread: null, anchor: undefined, topic: null }));
  });
});

describe("DraftBook", () => {
  it("keeps three independent drafts across two switches", () => {
    const book = new DraftBook();
    const [a, b, c] = [draftKey(dm), draftKey(groupNote), draftKey(side)];
    book.setText(a, "Owner draft in the DM");
    book.setText(b, "Context for Group A");
    book.setText(c, "Reply in the side thread");
    // switch away and back twice: each destination still reads its own
    for (let round = 0; round < 2; round++) {
      assert.equal(book.text(a), "Owner draft in the DM");
      assert.equal(book.text(b), "Context for Group A");
      assert.equal(book.text(c), "Reply in the side thread");
    }
  });

  it("locks the destination at submit and clears only that destination's sent text", () => {
    const book = new DraftBook();
    const [a, b] = [draftKey(dm), draftKey(groupNote)];
    book.setText(a, "hello");
    book.setText(b, "untouched note");
    const sent = book.submit(a, destinationLabel("message", "Sample chat"));
    assert.ok(sent);
    assert.equal(sent.key, a);
    assert.equal(sent.text, "hello");
    assert.throws(() => ((sent as { key: string }).key = b)); // frozen: nothing can retarget it
    // the owner keeps typing while it is out
    book.setText(a, "hello and more");
    book.acknowledge(sent);
    assert.equal(book.text(a), "and more");
    assert.equal(book.text(b), "untouched note");
    assert.equal(book.pending(a), null);
  });

  it("refuses a second send to a destination while one is out", () => {
    const book = new DraftBook();
    const a = draftKey(dm);
    book.setText(a, "once");
    assert.ok(book.submit(a, "your DM"));
    assert.equal(book.submit(a, "your DM"), null);
  });

  it("keeps the draft and names the destination when a send fails", () => {
    const book = new DraftBook();
    const b = draftKey(groupNote);
    book.setText(b, "Context for Group A");
    const sent = book.submit(b, destinationLabel("note", "Group A"))!;
    book.fail(sent, "Couldn't save the note. Try again.", false);
    assert.equal(book.text(b), "Context for Group A");
    assert.deepEqual(book.error(b), { message: "Couldn't save the note. Try again.", lost: false, to: "a private note for Dom in Group A" });
    assert.equal(book.pending(b), null);
  });

  it("marks a send whose answer was lost, and never sends it again by itself", () => {
    const book = new DraftBook();
    const a = draftKey(dm);
    book.setText(a, "maybe sent");
    const sent = book.submit(a, "your Telegram DM with Dom")!;
    book.fail(sent, "Couldn't reach Dom.", true);
    assert.equal(book.error(a)?.lost, true);
    assert.equal(book.text(a), "maybe sent");
    assert.equal(book.pending(a), null); // nothing queued to replay
  });

  it("keeps an attachment with its destination and clears it with the send that carried it", () => {
    const book = new DraftBook();
    const [a, c] = [draftKey(dm), draftKey(side)];
    book.setAttachment(a, photo);
    assert.equal(book.attachment(c), null);
    const sent = book.submit(a, "your DM")!;
    assert.equal(sent.attachment, photo);
    book.acknowledge(sent);
    assert.equal(book.attachment(a), null);
  });

  it("ignores an answer for a send it no longer holds", () => {
    const book = new DraftBook();
    const a = draftKey(dm);
    book.setText(a, "first");
    const first = book.submit(a, "your DM")!;
    book.fail(first, "nope", false);
    book.setText(a, "second");
    const second = book.submit(a, "your DM")!;
    book.acknowledge(first); // late, for the earlier attempt
    assert.equal(book.text(a), "second");
    assert.equal(book.pending(a), second);
  });

  it("tells listeners which destination settled, and drops everything on clear", () => {
    const book = new DraftBook();
    const heard: (string | null)[] = [];
    book.listen((key) => heard.push(key));
    const a = draftKey(dm);
    book.setText(a, "hi");
    book.acknowledge(book.submit(a, "your DM")!);
    book.setText(draftKey(groupNote), "kept until sign-out");
    book.clear();
    assert.deepEqual(heard, [a, null]);
    assert.equal(book.size, 0);
  });
});

describe("remainder", () => {
  it("keeps only what was typed after the sent text", () => {
    assert.equal(remainder("  hi  ", "hi"), "");
    assert.equal(remainder("hi there", "hi"), "there");
    assert.equal(remainder("something else", "hi"), "something else");
  });
});

describe("recordedOutcome", () => {
  it("says only what the trace recorded", () => {
    assert.equal(recordedOutcome("Replied"), "Replied");
    assert.equal(recordedOutcome(""), "No outcome recorded");
    assert.equal(recordedOutcome(null), "No outcome recorded");
  });
});

it("moves the unsent remainder and attachment off the anchor", () => {
  const book = new DraftBook();
  const from = draftKey(side), to = draftKey({ ...side, anchor: null, thread: -1 });
  book.setText(from, "first");
  const sent = book.submit(from, "side")!;
  book.setText(from, "first second");
  book.setAttachment(from, photo);
  book.acknowledge(sent);
  book.move(from, to);
  assert.equal(book.text(from), "");
  assert.equal(book.attachment(from), null);
  assert.equal(book.text(to), "second");
  assert.equal(book.attachment(to), photo);
});

it("prunes empty drafts after editing, dismissal and acknowledgement", () => {
  const book = new DraftBook();
  book.setText("a", "hello");
  book.setText("a", "");
  book.setAttachment("b", photo);
  book.setAttachment("b", null);
  book.submit("empty", "DM");
  book.setText("c", "hello");
  book.acknowledge(book.submit("c", "DM")!);
  book.setText("d", "hello");
  book.fail(book.submit("d", "DM")!, "failed", false);
  book.setText("d", "");
  book.dismiss("d");
  assert.equal(book.size, 0);
});

it("bounds retained attachment bytes, protecting in-flight files and preserving text", () => {
  const book = new DraftBook(8);
  book.setAttachment("pending", photo);
  const sent = book.submit("pending", "DM")!;
  book.setAttachment("older", photo);
  book.setText("old", "keep");
  book.setAttachment("old", photo);
  book.setAttachment("new", photo);
  assert.equal(book.attachment("older"), null);
  assert.equal(book.attachment("old"), photo);
  assert.equal(book.text("old"), "keep");
  assert.equal(book.attachment("pending"), sent.attachment);
  assert.equal(book.attachment("new"), photo);
});

it("keeps a lost first reply's request id through dismissal and a manual retry", () => {
  const book = new DraftBook();
  const key = draftKey(side);
  book.setText(key, "first");
  const sent = book.submit(key, "side", true)!;
  assert.match(sent.requestId!, /^[0-9a-f]{32}$/);
  book.fail(sent, "lost", true);
  book.dismiss(key);
  book.setText(key, "first");
  const retry = book.submit(key, "side", true)!;
  assert.equal(retry.requestId, sent.requestId);
  book.acknowledge(retry);
  book.setText(key, "first");
  assert.notEqual(book.submit(key, "side", true)!.requestId, sent.requestId);
});

const card = { id: "a".repeat(32), version: 1, title: "Sample plan" };

it("keys a composer by destination in both looks", () => {
  assert.equal(composerKey(OWNER, null, null, "message"), draftKey(dm));
  assert.equal(composerKey(OWNER, null, { thread: null, from: 71 }, "side"), draftKey(side));
  assert.equal(composerKey(undefined, null, null, "message"), "dm:message");
  assert.equal(composerKey(undefined, null, { thread: null, from: 71 }, "side"), "dm:sidefrom71:message");
});

it("keeps the pinned version with its destination until deselect, matching ack or clear", () => {
  const book = new DraftBook();
  const key = draftKey(dm);
  book.setRevision(key, card);
  assert.deepEqual(book.revision(key), card);
  assert.equal(book.revision(draftKey(side)), null);
  assert.equal(book.submit(key, "DM"), null); // a pin alone sends nothing
  book.setText(key, "change day two");
  const failed = book.submit(key, "DM")!;
  assert.deepEqual(failed.revision, card);
  book.fail(failed, "nope", false);
  assert.deepEqual(book.revision(key), card);
  book.acknowledge(book.submit(key, "DM")!);
  assert.equal(book.revision(key), null);
  assert.equal(book.size, 0);
  book.setRevision(key, card);
  book.setRevision(key, null);
  assert.equal(book.size, 0);
  book.setRevision(key, card);
  book.clear();
  assert.equal(book.revision(key), null);
});

it("keeps a version picked while an earlier send was out", () => {
  const book = new DraftBook();
  const key = draftKey(dm);
  book.setRevision(key, card);
  book.setText(key, "first");
  const sent = book.submit(key, "DM")!;
  book.setRevision(key, { ...card, version: 2 });
  book.acknowledge(sent);
  assert.equal(book.revision(key)?.version, 2);
});

it("reuses a lost first reply's request id only for the same pinned version", () => {
  const book = new DraftBook();
  const key = draftKey(side);
  book.setRevision(key, card);
  book.setText(key, "first");
  const sent = book.submit(key, "side", true)!;
  book.fail(sent, "lost", true);
  book.setRevision(key, { ...card });
  const retry = book.submit(key, "side", true)!;
  assert.equal(retry.requestId, sent.requestId);
  book.fail(retry, "lost", true);
  book.setRevision(key, { ...card, version: 2 });
  assert.notEqual(book.submit(key, "side", true)!.requestId, sent.requestId);
});
