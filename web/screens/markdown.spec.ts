// src/lib/markdown.ts on its own, no page: what a preview leaves out of a file, and in what time.
import { expect, test } from "@playwright/test";
import { withoutFrontmatter } from "../src/lib/markdown";

test.describe("markdown: frontmatter", () => {
  test("a file's YAML frontmatter is left out of its preview, and only that", () => {
    expect(withoutFrontmatter("---\nname: Dom\ntraits:\n  - warm\n\n# a comment\n---\n# Soul\n")).toBe("# Soul\n");
    expect(withoutFrontmatter("---\r\nname: Dom\r\n---\r\nBody")).toBe("Body");
    expect(withoutFrontmatter("---  \nname: Dom\n---")).toBe("");
    // A rule that opens a note, a block with no key, or one that never closes stays as written.
    for (const text of ["---\nJust a rule\n---\nText", "---\n\n  \n---\nText", "---\nname: Dom\nno close", "Text\n---\nname: x\n---\n", "---name: x\n---\n"]) {
      expect(withoutFrontmatter(text)).toBe(text);
    }
  });

  test("a long header that never closes is read in linear time", () => {
    const hostile = [
      "---\n" + ("          \n").repeat(40) + "x",
      "---\n" + ("key: value\r\n").repeat(40) + "x",
      "---\n" + (" ".repeat(5000) + "\n").repeat(20) + "x",
    ];
    for (const text of hostile) {
      const started = performance.now();
      expect(withoutFrontmatter(text)).toBe(text);
      expect(performance.now() - started).toBeLessThan(100);
    }
  });
});
