<script lang="ts">
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import type { Snippet } from "svelte";
  import type { HTMLSelectAttributes } from "svelte/elements";
  import { cn } from "$lib/utils";

  // A native <select> for a short filter or form choice: the phone's own wheel, the keyboard's own search. The
  // browser's arrow sits flush on the border and differs on every platform, so it is turned off and the app draws its
  // own chevron, inset by the same room on the right as on the left. Pair it with a <Label for={id}>. For a long or
  // searchable list, use AppPicker.
  let {
    value = $bindable(),
    class: className,
    children,
    ...rest
  }: HTMLSelectAttributes & { value?: unknown; children: Snippet } = $props();
</script>

<div class={cn("relative inline-grid", className)}>
  <select
    bind:value
    {...rest}
    class="h-10 w-full min-w-0 appearance-none rounded-lg border border-input bg-transparent pr-9 pl-3 text-sm outline-none transition-colors hover:border-muted-foreground/60 focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50 dark:bg-transparent [&>option]:bg-overlay [&>option]:text-foreground"
  >
    {@render children()}
  </select>
  <ChevronDown class="pointer-events-none absolute top-1/2 right-3 size-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
</div>
