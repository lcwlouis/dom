<script lang="ts" generics="Props extends Record<string, unknown>">
  import { tick, type Component } from "svelte";
  import { Button } from "$lib/components/ui/button";
  import StatusNote from "$lib/components/StatusNote.svelte";

  let { page, props }: { page: Promise<{ default: Component<Props> }>; props: Props } = $props();

  // The router parks focus on main during a page change. Don't steal it back
  // from a control the owner has already moved to while the chunk was loading.
  $effect(() => {
    let current = true;
    page.then(async () => {
      await tick();
      if (current && document.activeElement?.id === "main") {
        document.querySelector<HTMLElement>("main h1")?.focus();
      }
    }, () => {});
    return () => { current = false; };
  });
</script>

{#await page}
  <p class="sr-only" role="status">Loading page…</p>
{:then view}
  <view.default {...props} />
{:catch}
  <StatusNote tone="error" title="Couldn’t load this page" detail="Check your connection or reload to get the latest dashboard.">
    <Button onclick={() => location.reload()}>Reload</Button>
  </StatusNote>
{/await}
