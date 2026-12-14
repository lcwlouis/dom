<script lang="ts">
  import DeskClassic from "$lib/components/work/DeskClassic.svelte";
  import DeskNewLook from "$lib/components/work/DeskNewLook.svelte";
  import { look } from "$lib/look.svelte";
  import type { Destination, Tab } from "$lib/nav";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();
</script>

{#if look.on}
  <DeskNewLook {destination} {tab} />
{:else}
  <DeskClassic {destination} {tab} />
{/if}
