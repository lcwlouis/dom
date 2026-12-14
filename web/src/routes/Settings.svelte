<script lang="ts">
  import SettingsClassic from "$lib/components/settings/SettingsClassic.svelte";
  import SettingsNewLook from "$lib/components/settings/SettingsNewLook.svelte";
  import { look } from "$lib/look.svelte";
  import type { Destination, Tab } from "$lib/nav";

  let props: { destination: Destination; tab: Tab } = $props();
</script>

{#if look.on}
  <SettingsNewLook {...props} />
{:else}
  <SettingsClassic {...props} />
{/if}
