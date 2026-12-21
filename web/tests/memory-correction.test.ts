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
      entry(5, "correct", "Corrected: Walks on Mondays", true),
      entry(4, "set_visibility", "Shown in Group A"),
      entry(3, "correct", "Corrected: Walks on Saturdays"),
      entry(2, "correct", "Corrected: Walks on Sundays"),
      entry(1, "add", "Noted: Walks"),
    ]);
    assert.deepEqual([...marks], [[5, "undone"], [4, null], [3, "current"], [2, "earlier"], [1, null]]);
  });

  it("leaves a history without corrections unmarked", () => {
    assert.deepEqual([...historyMarks([entry(1, "add", "Noted: Walks")])], [[1, null]]);
  });
});
