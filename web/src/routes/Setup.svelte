<script lang="ts">
  import SetupClassic from "$lib/components/settings/SetupClassic.svelte";
  import SetupNewLook from "$lib/components/settings/SetupNewLook.svelte";
  import { look } from "$lib/look.svelte";
  import type { Destination, Tab } from "$lib/nav";

  let props: { destination: Destination; tab: Tab; module?: string } = $props();
</script>

{#if look.on}
  <SetupNewLook {...props} />
{:else}
  <SetupClassic {...props} />
{/if}
