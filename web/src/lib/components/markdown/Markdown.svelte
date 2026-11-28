<script lang="ts">
  import { tokens, withoutFrontmatter } from "$lib/markdown";
  import { cn } from "$lib/utils";
  import Blocks from "./Blocks.svelte";

  // A markdown document as safe elements: see $lib/markdown for what is kept and what shows as text. `file` marks a
  // whole file (a memory file, SOUL.md, WORLD.md), whose frontmatter is left out of the preview.
  let {
    text,
    breaks = false,
    file = false,
    class: className = "",
  }: { text: string; breaks?: boolean; file?: boolean; class?: string } = $props();
  const blocks = $derived(tokens(file ? withoutFrontmatter(text) : text, breaks));
</script>

<div class={cn("markdown", className)}><Blocks tokens={blocks} /></div>
