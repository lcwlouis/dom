<script lang="ts">
  import JobsClassic from "$lib/components/work/JobsClassic.svelte";
  import JobsNewLook from "$lib/components/work/JobsNewLook.svelte";
  import { look } from "$lib/look.svelte";
  import type { Destination, Tab } from "$lib/nav";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();
</script>

{#if look.on}
  <JobsNewLook {destination} {tab} />
{:else}
  <JobsClassic {destination} {tab} />
{/if}
