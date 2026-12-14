<script lang="ts">
  import SpendClassic from "$lib/components/settings/SpendClassic.svelte";
  import SpendNewLook from "$lib/components/settings/SpendNewLook.svelte";
  import { look } from "$lib/look.svelte";
  import type { Destination, Tab } from "$lib/nav";

  let props: { destination: Destination; tab: Tab } = $props();
</script>

{#if look.on}
  <SpendNewLook {...props} />
{:else}
  <SpendClassic {...props} />
{/if}
