import assert from "node:assert/strict";
import { beforeEach, describe, it, mock } from "node:test";
import { ListReads, MAX_READS, READ_MS } from "../src/lib/components/chat/list-reads.ts";

// Each read is a promise the test settles, and the cut-off runs on a mocked clock.
type Read = PromiseWithResolvers<string> & { signal: AbortSignal };
let begun: Read[];
let shown: string[];
let failures: number;
let reads: ListReads<string>;

/** Every promise already settled has run its course. */
const settled = () => new Promise((resolve) => setImmediate(resolve));
async function answer(n: number, data: string) {
  begun[n - 1].resolve(data);
  await settled();
}
async function fail(n: number) {
  begun[n - 1].reject(new Error("500"));
  await settled();
}
async function pass(ms: number) {
  mock.timers.tick(ms);
  await settled();
}
const aborted = () => begun.map((read) => read.signal.aborted);

beforeEach(() => {
  mock.timers.reset();
  mock.timers.enable({ apis: ["setTimeout"] });
  begun = [];
  shown = [];
  failures = 0;
  reads = new ListReads(
    (signal) => {
      const read = { ...Promise.withResolvers<string>(), signal };
      begun.push(read);
      return read.promise;
    },
    (data) => shown.push(data),
    () => failures++,
  );
});

describe("the timer's reads", () => {
  it("shows each answer that lands after the next read began", async () => {
    reads.poll();
    for (const n of [1, 2, 3]) {
      reads.poll();
      await answer(n, `list ${n}`);
    }
    assert.deepEqual(shown, ["list 1", "list 2", "list 3"]);
  });

  it("drops an answer older than the one on screen", async () => {
    reads.poll();
    reads.poll();
    await answer(2, "without the group");
    await answer(1, "with the group");
    assert.deepEqual(shown, ["without the group"]);
  });

  it("has no more than two out, and asks again once one is answered", async () => {
    for (let i = 0; i < 5; i++) reads.poll();
    assert.equal(begun.length, MAX_READS);
    await answer(1, "list 1");
    reads.poll();
    reads.poll();
    assert.equal(begun.length, 3);
  });

  it("cuts off reads that never answer, says so, and asks again", async () => {
    reads.poll();
    await pass(READ_MS / 2);
    reads.poll();
    await pass(READ_MS / 2 - 1);
    assert.deepEqual([aborted(), failures], [[false, false], 0]);
    await pass(1);
    assert.deepEqual([aborted(), failures], [[true, false], 1]);
    reads.poll();
    await answer(3, "list 3");
    assert.deepEqual(shown, ["list 3"]);
    await answer(1, "too late");
    assert.deepEqual(shown, ["list 3"]);
  });
});

describe("a refresh", () => {
  it("cuts off every read before it, whichever answers first", async () => {
    reads.poll();
    reads.poll();
    reads.refresh();
    assert.deepEqual(aborted(), [true, true, false]);
    await answer(1, "before the change");
    await answer(3, "after the change");
    await answer(2, "before the change");
    assert.deepEqual([shown, failures], [["after the change"], 0]);
  });

  it("begins even with two out, and the timer's next read doesn't replace it", async () => {
    reads.poll();
    reads.poll();
    reads.refresh();
    reads.poll();
    reads.poll();
    assert.equal(begun.length, 4); // the refresh and one more: two out
    await answer(3, "refreshed");
    await answer(4, "polled");
    assert.deepEqual(shown, ["refreshed", "polled"]);
  });
});

describe("a failed read", () => {
  it("frees its place and leaves an older read's answer to show", async () => {
    reads.poll();
    reads.poll();
    await fail(2);
    assert.equal(failures, 1);
    await answer(1, "list 1");
    reads.poll();
    reads.poll();
    assert.equal(begun.length, 4);
    assert.deepEqual(shown, ["list 1"]);
  });

  it("says nothing once a later answer is on screen", async () => {
    reads.poll();
    reads.poll();
    await answer(2, "list 2");
    await fail(1);
    assert.deepEqual([shown, failures], [["list 2"], 0]);
  });
});

describe("a closed page", () => {
  it("cuts off its reads, then shows, reports and reads nothing", async () => {
    reads.poll();
    reads.poll();
    reads.stop();
    assert.deepEqual(aborted(), [true, true]);
    await answer(1, "late");
    await fail(2);
    reads.poll();
    reads.refresh(); // a write that ends after the page closed asks for one
    await pass(READ_MS);
    assert.deepEqual([begun.length, shown, failures], [2, [], 0]);
  });
});
