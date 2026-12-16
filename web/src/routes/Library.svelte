<script lang="ts">
  import LibraryClassic from "./LibraryClassic.svelte";
  import LibraryNewLook from "./LibraryNewLook.svelte";
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import { look } from "$lib/look.svelte";
  import type { ComponentProps } from "svelte";
  let props: ComponentProps<typeof LibraryClassic> = $props();
</script>

{#if look.on}
  <LookScope class="min-w-0 pb-[calc(2rem+env(safe-area-inset-bottom))]">
    <LibraryNewLook {...props} />
  </LookScope>
{:else}
  <LibraryClassic {...props} />
{/if}
