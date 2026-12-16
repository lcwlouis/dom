<script lang="ts">
  import { onMount } from "svelte";
  import { getJSON, type SetupData } from "$lib/api";
  import { Button } from "$lib/components/ui/button";

  let { complete }: { complete: (result: SetupData) => void } = $props();
  let failed = $state(false);

  async function finish() {
    failed = false;
    try {
      complete(await getJSON<SetupData>("/api/setup", undefined, { keep: true }));
    } catch {
      failed = true;
    }
  }

  onMount(() => void finish());
</script>

<li class="flex min-h-14 items-center justify-between gap-2 px-3.5 py-2 text-sm">
  {#if failed}
    <span role="alert">Couldn't check Plugins.</span>
    <Button size="sm" variant="outline" onclick={finish}>Retry plugin check</Button>
  {:else}
    <span role="status" class="text-muted-foreground">Checking Plugins…</span>
  {/if}
</li>
