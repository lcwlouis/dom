<script lang="ts">
  import LayeredMemoryClassic from "./LayeredMemoryClassic.svelte";
  import LayeredMemoryNewLook from "./LayeredMemoryNewLook.svelte";
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import { look } from "$lib/look.svelte";
  import type { ComponentProps } from "svelte";
  let props: ComponentProps<typeof LayeredMemoryClassic> = $props();
</script>

{#if look.on}
  <LookScope class="min-w-0 pb-[calc(2rem+env(safe-area-inset-bottom))]">
    <LayeredMemoryNewLook {...props} />
  </LookScope>
{:else}
  <LayeredMemoryClassic {...props} />
{/if}
