<script lang="ts">
  import MemoryClassic from "./MemoryClassic.svelte";
  import MemoryNewLook from "./MemoryNewLook.svelte";
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import { look } from "$lib/look.svelte";
  import type { ComponentProps } from "svelte";
  let props: ComponentProps<typeof MemoryClassic> = $props();
</script>

{#if look.on}
  <LookScope class="-mx-4 min-w-0 px-4 pt-4 pb-[calc(2rem+env(safe-area-inset-bottom))] sm:mx-0 sm:rounded-3xl sm:px-5">
    <MemoryNewLook {...props} />
  </LookScope>
{:else}
  <MemoryClassic {...props} />
{/if}
