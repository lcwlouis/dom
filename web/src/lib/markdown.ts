// Markdown for the dashboard's previews. marked only tokenises; Svelte renders the tokens as elements and text, so
// no HTML string ever reaches the page: raw HTML in a note shows as its literal text, links keep only http(s) and
// mailto targets, and nothing carries a style attribute (the CSP is self-only).
import { Lexer, walkTokens, type Token, type TokensList } from "marked";

export type { Token };

/** The block tokens of `text`, GitHub-flavoured (tables, task lists, autolinks). `breaks` keeps every line break,
 *  for a journal whose mood, entry and nudges sit on lines of their own. */
export function tokens(text: string, breaks = false, inertLinks = false): TokensList {
  const result = new Lexer({ gfm: true, breaks }).lex(text);
  if (inertLinks) walkTokens(result, token => { if (token.type === "link") token.href = ""; });
  return result;
}

// A file's YAML frontmatter (SOUL.md's name and traits) is metadata for Dom, not text for a person: a preview leaves
// it out, while the file's source keeps it. Only a block that opens the file, closes on its own `---` line and holds
// `key:` lines counts, so a note that merely starts with a rule stays as written. The header is read one line at a
// time, each line tested on its own, so a long header that never closes costs one pass, never a backtracking search.
const FENCE = /^---[ \t]*$/;
const KEY = /^[A-Za-z_][\w-]*:/;
const HEADER_LINE = /^(?:[ \t]|#|$)/; // indented (a value's continuation), a comment, or blank

/** `text` without the YAML frontmatter that opens it, if any. */
export function withoutFrontmatter(text: string): string {
  let start = 0;
  let keyed = false;
  for (let index = 0; start <= text.length; index++) {
    const newline = text.indexOf("\n", start);
    const end = newline === -1 ? text.length : newline;
    const line = text.slice(start, end).replace(/\r$/, "");
    const next = newline === -1 ? text.length : newline + 1;
    if (index === 0) {
      if (newline === -1 || !FENCE.test(line)) return text;
    } else if (FENCE.test(line)) {
      return keyed ? text.slice(next) : text;
    } else if (KEY.test(line)) {
      keyed = true;
    } else if (!HEADER_LINE.test(line)) {
      return text;
    }
    if (newline === -1) return text;
    start = next;
  }
  return text;
}

const SAFE = new Set(["http:", "https:", "mailto:"]);

/** `href` when it is an absolute http(s) or mailto address; anything else (javascript:, data:, relative) is null. */
export function safeHref(href: string | null | undefined): string | null {
  if (!href) return null;
  try {
    return SAFE.has(new URL(href).protocol) ? href : null;
  } catch {
    return null;
  }
}

// marked leaves character references (&amp; &copy; &#39;) in text as written. A textarea's content is RCDATA, so
// setting it parses entities and never elements: what comes back is plain text, which Svelte escapes again.
let decoder: HTMLTextAreaElement | null = null;
export function decode(text: string): string {
  if (!text.includes("&")) return text;
  decoder ??= document.createElement("textarea");
  decoder.innerHTML = text;
  return decoder.value;
}
