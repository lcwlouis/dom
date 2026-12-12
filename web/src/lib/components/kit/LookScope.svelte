<script lang="ts">
  import type { Snippet } from "svelte";
  import { look, provideLookScope } from "$lib/look.svelte";
  import { cn } from "$lib/utils";

  // The boundary a surface opts into once it moves to the new look (lib/look.svelte.ts). While the switch is on, the
  // new tokens in app.css apply inside this element and nowhere else; while it's off, this is a plain wrapper and the
  // surface looks as it always did. Portalled dialogs, sheets, menus and toasts opened from inside take the same scope.
  let { children, class: className }: { children: Snippet; class?: string } = $props();
  provideLookScope(() => look.value);
</script>

<div data-look={look.on ? "new" : undefined} class={cn(look.on && "look-surface", className)}>
  {@render children()}
</div>
