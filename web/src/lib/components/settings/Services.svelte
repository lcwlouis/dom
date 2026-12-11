<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import { onMount, untrack } from "svelte";
  import { getJSON, remembered, type ServicesView } from "$lib/api";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import GoogleCard from "./GoogleCard.svelte";
  import ServiceCard from "./ServiceCard.svelte";

  // Settings → Services (E81): what has no other home. `restartNeeded` tells the page to show its Restart banner when
  // a saved change (desktop hosts, the T3 switch) waits for a restart.
  let { revision = $bindable(), restartNeeded = $bindable(false) }: { revision: string; restartNeeded?: boolean } = $props();

  let view = $state<ServicesView | null>(null);
  let failed = $state("");

  function show(loaded: ServicesView) {
    view = loaded;
    restartNeeded = loaded.services.some((service) => service.restart_required);
  }

  async function load() {
    try {
      show(await getJSON<ServicesView>("/api/services", undefined, { keep: true }));
      failed = "";
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  // The last visit's read shows at once while a fresh one runs (stale-while-revalidate, $lib/api).
  const kept = remembered<ServicesView>("/api/services");
  if (kept) show(kept);
  onMount(load);
  $effect(() => {
    const current = revision;
    untrack(() => {
      if (view && current && current !== view.revision) void load();
    });
  });

  function saved(result: ServicesView) {
    show(result);
    revision = result.revision;
  }
</script>

{#if failed && !view}
  <StatusNote tone="error" title="Couldn't load the services" detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="secondary" onclick={load}>Retry</Button>
  </StatusNote>
{:else if !view}
  <Skeleton shape="cards" label="Loading services…" />
{:else}
  <div class="mb-4 flex items-center gap-1.5">
    <h2 class="text-lg font-semibold">Services</h2>
    <!-- One glyph: what services are, then any note that comes with them (the ZDR recommendation). -->
    <InfoGlyph label="About services">
      <span class="grid gap-2">
        <span>Keys and addresses Dom uses outside the model roles. Secret values go to .env and are never shown here.</span>
        {#each view.notices as notice (notice.id)}<span>{notice.text}</span>{/each}
      </span>
    </InfoGlyph>
  </div>
  <div class="grid gap-4 lg:grid-cols-2">
    {#each view.services as service (service.id)}
      <ServiceCard {service} revision={view.revision} onsaved={saved} />
    {/each}
    <Card.Root class="py-5">
      <Card.Content><GoogleCard /></Card.Content>
    </Card.Root>
  </div>
{/if}
