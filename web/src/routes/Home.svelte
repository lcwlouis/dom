<script lang="ts">
  import HomeClassic from "$lib/components/home/HomeClassic.svelte";
  import HomeNewLook from "$lib/components/home/HomeNewLook.svelte";
  import { look } from "$lib/look.svelte";
  import type { Destination, Tab } from "$lib/nav";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();
</script>

{#if look.on}
  <HomeNewLook {destination} {tab} />
{:else}
  <HomeClassic {destination} {tab} />
{/if}
