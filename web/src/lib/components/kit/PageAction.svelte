<script lang="ts">
  import type { Component } from "svelte";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import { Button, type ButtonProps, type ButtonVariant } from "$lib/components/ui/button";

  // A page's own action beside its header or tab strip (PageHeader's `aside`, Memory's bar): a worded button from a
  // small tablet up, and on a phone an icon button, so the header stays one row; its label is the tooltip and the
  // accessible name there. A link with `href` (and `download`), else a button; other attributes (aria-pressed) go to both.
  let {
    icon: Icon,
    label,
    variant = "outline",
    size = "default",
    ...rest
  }: Omit<ButtonProps, "children" | "size" | "variant" | "ref"> & { icon: Component; label: string; variant?: ButtonVariant; size?: "default" | "sm" } = $props();
</script>

<Button {...rest} {variant} {size} class="max-sm:hidden"><Icon aria-hidden="true" />{label}</Button>
<IconButton {...rest} {variant} size="icon" side="bottom" icon={Icon} {label} class="sm:hidden" />
