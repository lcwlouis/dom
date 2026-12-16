<script lang="ts">
  import SearchClassic from "./SearchClassic.svelte";
  import SearchNewLook from "./SearchNewLook.svelte";
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import { look } from "$lib/look.svelte";
</script>

{#if look.on}
  <LookScope class="min-w-0 pb-[calc(2rem+env(safe-area-inset-bottom))]">
    <SearchNewLook />
  </LookScope>
{:else}
  <SearchClassic />
{/if}
