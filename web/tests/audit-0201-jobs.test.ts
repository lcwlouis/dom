import assert from "node:assert/strict";
import { describe, it } from "node:test";
import { highlight, languageOf } from "../src/lib/highlight.ts";

describe("E014: highlight languageOf own-property lookup", () => {
  it("returns null for inherited Object.prototype property names", () => {
    for (const name of [
      "constructor",
      "__proto__",
      "toString",
      "valueOf",
      "hasOwnProperty",
      "foo.constructor",
      "foo.__proto__",
      "CONSTRUCTOR",
    ]) {
      assert.equal(languageOf(name), null, `expected null for ${name}`);
      assert.equal(highlight("const x = 1;", languageOf(name)), null, `expected null highlight for ${name}`);
    }
  });

  it("still resolves bundled aliases and file extensions", () => {
    assert.equal(languageOf("py"), "python");
    assert.equal(languageOf("script.ts"), "typescript");
    assert.equal(languageOf("config.TOML"), "ini");
    assert.equal(languageOf(""), null);
    assert.equal(languageOf(null), null);
    assert.match(highlight("const x = 1;", languageOf("js")) ?? "", /hljs-/);
  });
});
