import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { historyMarks, reviewCorrection } from "../src/lib/components/memory/layered/correction.ts";

// A fictional fact only.
const fact = { text: "Walks on Sundays", audience: "owner_dm", audience_label: "Only your DM", confirmed: false };

describe("reviewCorrection", () => {
  it("shows nothing pending while the draft is the saved wording", () => {
    const review = reviewCorrection(fact, fact.text);
    assert.equal(review.pending, false);
    assert.equal(review.savable, false);
  });

  it("shows now and after, keeps the audience, and says saving confirms it", () => {
    const review = reviewCorrection(fact, "  Walks on Saturdays ");
    assert.deepEqual([review.pending, review.savable, review.before, review.after], [true, true, "Walks on Sundays", "Walks on Saturdays"]);
    assert.deepEqual(review.notes, ["Same audience · Only your DM", "Saving marks it confirmed"]);
  });

  it("previews the plain line that will be stored and rejects empty or unchanged wording", () => {
    assert.equal(reviewCorrection(fact, "- Walks on Sundays {any}").savable, false);
    assert.equal(reviewCorrection(fact, "{any}").savable, false);
    assert.equal(reviewCorrection(fact, "1. • Walks  on\nFridays {chat -123} {entities A} {core owner B}").after, "Walks on Fridays");
    assert.equal(reviewCorrection(fact, "• {literal} {chatty}").after, "{literal} {chatty}");
  });

  it("never claims a confirmation that already happened", () => {
    assert.deepEqual(reviewCorrection({ ...fact, confirmed: true }, "Walks daily").notes, ["Same audience · Only your DM"]);
  });

  it("treats whitespace-only differences as pending but not savable", () => {
    const review = reviewCorrection(fact, "Walks on Sundays  ");
    assert.equal(review.pending, true);
    assert.equal(review.savable, false);
  });

  it("explains why an empty draft can't be saved and still names the audience", () => {
    const review = reviewCorrection({ ...fact, audience_label: "" }, "   ");
    assert.equal(review.savable, false);
    assert.deepEqual(review.notes, ["Same audience · Audience unavailable", "Empty wording can't be saved"]);
  });
});

describe("historyMarks", () => {
  const entry = (event: number, op: string, summary: string, undone = false) => ({ event, op, summary, undone });

  it("marks the newest live correction current and older ones earlier, skipping undone ones", () => {
    const marks = historyMarks([
      { ...entry(6, "correct", "Undone: Corrected: Walks on Mondays"), inverse: true },
      entry(5, "correct", "Corrected: Walks on Mondays", true),
      entry(4, "set_visibility", "Shown in Group A"),
      entry(3, "correct", "Corrected: Walks on Saturdays"),
      entry(2, "correct", "Corrected: Walks on Sundays"),
      entry(1, "add", "Noted: Walks"),
    ]);
    assert.deepEqual([...marks], [[6, null], [5, "undone"], [4, null], [3, "current"], [2, "earlier"], [1, null]]);
  });

  it("leaves a history without corrections unmarked", () => {
    assert.deepEqual([...historyMarks([entry(1, "add", "Noted: Walks")])], [[1, null]]);
  });
});
