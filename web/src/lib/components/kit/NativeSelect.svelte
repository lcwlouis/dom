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
    size = "default",
    class: className,
    children,
    ...rest
  }: Omit<HTMLSelectAttributes, "size"> & { value?: unknown; size?: "default" | "sm"; children: Snippet } = $props();
</script>

<div class={cn("relative inline-grid", className)}>
  <select
    bind:value
    {...rest}
    class={cn(
      "w-full min-w-0 appearance-none rounded-lg border border-input bg-transparent outline-none transition-colors hover:border-muted-foreground/60 focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50 disabled:cursor-not-allowed disabled:opacity-50 dark:bg-transparent [&>option]:bg-overlay [&>option]:text-foreground",
      size === "sm" ? "h-8 pr-7 pl-2.5 text-meta" : "h-10 pr-9 pl-3 text-sm",
    )}
  >
    {@render children()}
  </select>
  <ChevronDown class={cn("pointer-events-none absolute top-1/2 -translate-y-1/2 text-muted-foreground", size === "sm" ? "right-2 size-3.5" : "right-3 size-4")} aria-hidden="true" />
</div>
