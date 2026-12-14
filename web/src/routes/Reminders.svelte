<script lang="ts">
  import RemindersClassic from "$lib/components/work/RemindersClassic.svelte";
  import RemindersNewLook from "$lib/components/work/RemindersNewLook.svelte";
  import { look } from "$lib/look.svelte";
  import type { Destination, Tab } from "$lib/nav";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();
</script>

{#if look.on}
  <RemindersNewLook {destination} {tab} />
{:else}
  <RemindersClassic {destination} {tab} />
{/if}
