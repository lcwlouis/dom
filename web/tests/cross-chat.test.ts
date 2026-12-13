import assert from "node:assert/strict";
import { describe, it } from "node:test";
import {
  crossChatDecideOutcome,
  crossChatInspectEffect,
  crossChatInspectOrigin,
  crossChatRiskWarning,
  crossChatRowContext,
  destinationChat,
  holdReasonLines,
  messageKindLabel,
  previewText,
  settledOutcomeLabel,
  settledStatusOf,
} from "../src/lib/components/waiting/cross-chat.ts";
import { parseId, waitingTargetHref } from "../src/lib/deep-link.ts";

describe("waitingTargetHref", () => {
  it("routes proposal targets to their exact ?proposal= deep link", () => {
    assert.equal(
      waitingTargetHref({ type: "proposal", publicId: "p00000000000000e" }),
      "/app/waiting?proposal=p00000000000000e",
    );
  });

  it("routes pendingSend targets with proposalId to their exact ?proposal= deep link", () => {
    assert.equal(
      waitingTargetHref({ type: "pendingSend", id: 7, proposalId: "p000000000000047" }),
      "/app/waiting?proposal=p000000000000047",
    );
  });

  it("falls back to queue href or /app/waiting when no proposal id is present", () => {
    assert.equal(waitingTargetHref({ type: "queue", href: "/app/waiting" }), "/app/waiting");
    assert.equal(waitingTargetHref({ type: "pendingSend", id: 7 }), "/app/waiting");
    assert.equal(waitingTargetHref(undefined), "/app/waiting");
  });

  it("validates public and numeric deep link IDs", () => {
    assert.equal(parseId("p00000000000000e"), "p00000000000000e");
    assert.equal(parseId("42"), "42");
    assert.equal(parseId("0"), "");
    assert.equal(parseId("12abc"), "");
  });
});

describe("cross-chat held message helpers", () => {
  it("extracts destination chat and kind from standard cross_chat titles", () => {
    assert.equal(destinationChat({ title: 'Send a message to "Book club"' }), "Book club");
    assert.equal(destinationChat({ title: 'Send a voice note to "Alex"' }), "Alex");
    assert.equal(destinationChat({ title: 'Start a conversation in "Weekend crew"' }), "Weekend crew");
    assert.equal(destinationChat({ title: "Tell the crew about Saturday" }), null);

    assert.equal(messageKindLabel({ title: 'Send a voice note to "Alex"', opener: undefined }), "Voice note");
    assert.equal(messageKindLabel({ title: 'Send a video note to "Alex"', opener: undefined }), "Video note");
    assert.equal(messageKindLabel({ title: 'Start a conversation in "Book club"', opener: { leak: "Checked by Jev" } }), "Opener");
    assert.equal(messageKindLabel({ title: 'Send a message to "Book club"', opener: undefined }), "Message");
  });

  it("formats preview snippet, hold reasons, origin, and effect", () => {
    const card = {
      title: 'Send a message to "Book club"',
      label: "Message to another chat, drafted after Dom read outside content",
      text: "Book club   tonight at 19:30.\nBring chapter 7!",
      reason: "Alex asked in your DM to let Book club know.",
      leak_score: 0,
      opener: undefined,
    };

    assert.equal(previewText(card.text, 24), "Book club tonight at 19…");
    assert.equal(
      crossChatRowContext(card),
      "“Book club tonight at 19:30. Bring chapter 7!” · Outside content",
    );
    assert.equal(
      crossChatInspectOrigin(card),
      "Alex asked in your DM to let Book club know. · Drafted after Dom read outside content",
    );
    assert.deepEqual(holdReasonLines(card), [
      "Drafted after Dom read outside content, so it waits for your OK.",
      "Leak score 0/3",
    ]);
    assert.equal(crossChatRiskWarning(card), null);
    assert.equal(
      crossChatInspectEffect(card),
      'Approving queues this exact text to send to “Book club”. Refusing sends nothing.',
    );
  });

  it("handles opener, risk warnings, and unavailable leak-check hold reasons without fake expiry", () => {
    const openerCard = {
      title: 'Start a conversation in "Book club"',
      label: "Message to another chat",
      text: "Anyone reading chapter 8 this week?",
      reason: "Dom wants to start a conversation there",
      leak_score: null,
      opener: { leak: "Leak check passed", leak_status: "scored" as const },
    };
    assert.equal(
      crossChatInspectOrigin(openerCard),
      "Dom wants to start a conversation there · Held under Ask first",
    );
    assert.deepEqual(holdReasonLines(openerCard), [
      "Leak check passed. Goes out only if nobody writes there first.",
      "Held under Ask first",
    ]);
    assert.equal(crossChatRiskWarning(openerCard), null);
    assert.equal(
      crossChatInspectEffect(openerCard),
      'Approving sends this opener to “Book club” only if nobody writes there first. Refusing drops it.',
    );

    assert.equal(
      crossChatRiskWarning({ leak_score: null, opener: undefined }),
      "Leak check unavailable — review before approving.",
    );
    assert.equal(
      crossChatRiskWarning({ leak_score: 2, opener: undefined }),
      "Leak score 2/3 — review for private details.",
    );
    for (const [leak, leak_status] of [
      ["Only the local leak check ran", "local"],
      ["Leak check off", "off"],
      ["Leak check not run", "unchecked"],
    ] as const) {
      assert.equal(
        crossChatRiskWarning({ leak_score: null, opener: { leak, leak_status } }),
        `${leak} — review before approving.`,
      );
    }
    assert.equal(
      crossChatRiskWarning({ leak_score: null, opener: { leak: "Leak check not run" } }),
      "Leak check not run — review before approving.",
    );
    assert.equal(
      crossChatRiskWarning({
        leak_score: null,
        opener: { leak: "Leak check not run", leak_status: "unexpected" as unknown as "unchecked" },
      }),
      "Leak check not run — review before approving.",
    );
  });

  it("maps decide outcomes, delivery states, and settled status glyphs", () => {
    const queued = crossChatDecideOutcome({ ok: true, message: "Approved", approval: "approved", delivery: "queued" });
    assert.deepEqual(queued, {
      kind: "settled",
      result: { tone: "ok", text: "Approved and queued to send." },
      deliveryNote: "Queued to send",
      announcement: "Approved and queued to send.",
    });

    const failedDelivery = crossChatDecideOutcome({ ok: true, message: "Approved, but...", approval: "approved", delivery: "failed" });
    assert.deepEqual(failedDelivery, {
      kind: "settled",
      result: { tone: "refused", text: "Approved, but the message will not be sent." },
      deliveryNote: "Not sent",
      announcement: "Approved, but the message will not be sent.",
    });

    const refused = crossChatDecideOutcome({ ok: true, message: "Rejected", approval: "rejected", delivery: null });
    assert.deepEqual(refused, {
      kind: "settled",
      result: { tone: "refused", text: "Refused. Nothing will be sent." },
      announcement: "Refused. Nothing will be sent.",
    });

    const changed = crossChatDecideOutcome({ ok: false, message: "Changed", approval: "changed", delivery: null });
    assert.equal(changed.kind, "changed");

    const pendingApproval = crossChatDecideOutcome({ ok: false, message: "Hold on, check again.", approval: "pending", delivery: null });
    assert.deepEqual(pendingApproval, {
      kind: "problem",
      message: "Hold on, check again.",
      announcement: "Hold on, check again.",
    });

    const refusal4xx = crossChatDecideOutcome(null, { refusal: "Invalid request.", stillPending: true });
    assert.deepEqual(refusal4xx, {
      kind: "problem",
      message: "Invalid request.",
      announcement: "Invalid request.",
    });

    const lostStillPending = crossChatDecideOutcome(null, { stillPending: true, reconcileFailed: false });
    assert.deepEqual(lostStillPending, {
      kind: "problem",
      message: "No answer came back, and Dom's records show this message is still waiting. Decide again.",
      announcement: "No answer came back, and Dom's records show this message is still waiting. Decide again.",
    });

    const bothFailed = crossChatDecideOutcome(null, { stillPending: true, reconcileFailed: true });
    assert.deepEqual(bothFailed, {
      kind: "settled",
      result: { tone: "unknown", text: "Couldn't confirm what happened. Reload to check." },
      announcement: "Couldn't confirm what happened. Reload to check.",
    });

    const lostSettled = crossChatDecideOutcome(null, {
      settledRow: { status: "rejected", outcome: "rejected", title: "Send to Book club" },
    });
    assert.deepEqual(lostSettled, {
      kind: "settled",
      result: { tone: "unknown", text: "Connection dropped. Dom's records show this was settled: Refused." },
      announcement: "Connection dropped. Dom's records show this was settled: Refused.",
    });

    assert.equal(settledOutcomeLabel({ status: "rejected", outcome: "rejected" }), "Refused");
    assert.equal(settledOutcomeLabel({ status: "approved", outcome: "approved" }, "Queued to send"), "Approved · Queued to send");
    assert.equal(settledStatusOf({ status: "approved", outcome: "approved" }), "done");
    assert.equal(settledStatusOf({ status: "approved", outcome: "approved" }, "Not sent"), "failed");
    assert.equal(settledStatusOf({ status: "approved", outcome: "Not sent" }), "failed");
    assert.equal(settledStatusOf({ status: "rejected", outcome: "rejected" }), "cancelled");
    assert.equal(settledStatusOf({ status: "expired", outcome: "expired" }), "held");
  });
});
