<script lang="ts">
  import type { DiffRow } from "$lib/api";
  import { highlight, languageOf } from "$lib/highlight";
  import { cn } from "$lib/utils";

  // A proposed change as unified-diff lines: "-" removed, "+" added, " " context. The sign sits in its own gutter, apart
  // from the line it marks (so an added note bullet reads "+  - Walks on Sundays", never "+- Walks"), and is left out
  // of copied text; a screen reader hears "Added" or "Removed" instead. Colour never carries it alone. A unified diff's
  // file and hunk headers are left out, unless `all`: a code review must never hide a changed line that merely looks
  // like a header. With a `language` or a `path`, each line's code is highlighted, while the line keeps its added or
  // removed tint, border and sign. A row of runs is a line that was only edited (the server decides which,
  // dom/word_diff.py): it shows once, what was dropped struck through in a <del> and what was written underlined in an
  // <ins>, each said aloud too.
  let {
    lines,
    all = false,
    label = "Proposed changes",
    language = null,
    path = null,
  }: { lines: DiffRow[]; label?: string; all?: boolean; language?: string | null; path?: string | null } = $props();
  // Headers sit in known places: "--- " and "+++ " as the first two lines, hunks as "@@ -a,b +c,d @@". A removed
  // Markdown rule ("----") or any other changed line that starts the same way still shows.
  const header = (line: DiffRow, index: number) =>
    typeof line === "string" && ((index < 2 && /^(--- |\+\+\+ )/.test(line)) || /^@@ -\d+(,\d+)? \+\d+(,\d+)? @@/.test(line));
  const shown = $derived(all ? lines : lines.filter((line, index) => !header(line, index)));
  const lang = $derived(languageOf(language) ?? languageOf(path));
  const signed = (line: string) => /^[-+ ]/.test(line);
</script>

<div role="group" aria-label={label} class="code grid gap-1 font-mono text-[0.8rem] leading-relaxed">
  {#each shown as line, index (index)}
    {#if typeof line !== "string"}
      <p class="grid grid-cols-[1ch_minmax(0,1fr)] gap-x-2 rounded-lg border bg-raised/50 px-3 py-1.5">
        <span class="font-semibold text-muted-foreground select-none" aria-hidden="true">~</span>
        <span class="sr-only select-none">Edited: </span>
        <span class="min-w-0 whitespace-pre-wrap text-foreground [overflow-wrap:anywhere]">{#each line.words as [op, text], at (at)}{#if op === "-"}<del class="box-decoration-clone rounded-sm bg-coral-tint text-coral line-through"><span class="sr-only select-none">{" removed: "}</span>{text}</del>{:else if op === "+"}<ins class={cn("box-decoration-clone rounded-sm bg-tint text-signal-strong underline decoration-signal/60 underline-offset-2", line.words[at - 1]?.[0] === "-" && "ml-1")}><span class="sr-only select-none">{" added: "}</span>{text}</ins>{:else}{text}{/if}{/each}</span>
      </p>
    {:else}
    {@const added = line.startsWith("+")}
    {@const removed = line.startsWith("-")}
    {@const body = signed(line) ? line.slice(1) : line}
    {@const html = lang && signed(line) ? highlight(body, lang) : null}
    <p
      class={cn(
        "grid grid-cols-[1ch_minmax(0,1fr)] gap-x-2 px-3 text-muted-foreground",
        (added || removed) && "rounded-lg border py-1.5",
        added && "border-signal/45 bg-tint text-signal-strong",
        removed && "border-coral/45 bg-coral-tint text-coral",
      )}
    >
      <span class="font-semibold select-none" aria-hidden="true">{added || removed ? line[0] : ""}</span>
      {#if added || removed}<span class="sr-only select-none">{added ? "Added: " : "Removed: "}</span>{/if}
      <span class={cn("min-w-0 whitespace-pre-wrap [overflow-wrap:anywhere]", html !== null && "text-foreground")}>{#if html !== null}{@html html}{:else}{body || " "}{/if}</span>
    </p>
    {/if}
  {/each}
</div>
