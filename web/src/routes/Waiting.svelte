<script lang="ts">
  import WaitingClassic from "$lib/components/waiting/WaitingClassic.svelte";
  import WaitingNewLook from "$lib/components/waiting/WaitingNewLook.svelte";
  import { look } from "$lib/look.svelte";
</script>

{#if look.on}
  <WaitingNewLook />
{:else}
  <WaitingClassic />
{/if}
