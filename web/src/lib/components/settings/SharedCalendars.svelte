<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import { onMount } from "svelte";
  import { getJSON, send, type GoogleSharedCalendars } from "$lib/api";
  import { Button } from "$lib/components/ui/button";
  import { Checkbox } from "$lib/components/ui/checkbox";
  import { toast } from "$lib/toast.svelte";

  // Settings → Services → Google: which other calendars on the owner's list show on the Today page (0.21). Nothing is
  // chosen until the owner ticks it and saves. `reading` is whether Calendar: read events is on, which their events need.
  let { reading }: { reading: boolean } = $props();
  const PATH = "/api/integrations/google/shared-calendars";

  let view = $state<GoogleSharedCalendars | null>(null);
  let chosen = $state<string[]>([]);
  let saving = $state(false);
  let failed = $state("");

  function adopt(next: GoogleSharedCalendars) {
    view = next;
    chosen = next.calendars.filter((item) => item.selected).map((item) => item.id);
  }

  async function load() {
    failed = "";
    try {
      adopt(await getJSON<GoogleSharedCalendars>(PATH));
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  onMount(load);

  const changed = $derived(
    view !== null && view.calendars.some((item) => item.selected !== chosen.includes(item.id)),
  );

  function pick(id: string, on: boolean) {
    chosen = on ? [...chosen, id] : chosen.filter((item) => item !== id);
  }

  async function save() {
    saving = true;
    try {
      adopt(await send<GoogleSharedCalendars>(PATH, { ids: $state.snapshot(chosen) }));
      toast.show("ok", chosen.length ? "Shared calendars saved." : "No shared calendars will show.");
    } catch {
      // the toast says why
    } finally {
      saving = false;
    }
  }
</script>

<div class="grid gap-1.5" role="group" aria-labelledby="google-shared-title">
  <h4 id="google-shared-title" class="text-sm font-medium">Shared calendars on Today</h4>
  {#if failed}
    <p class="text-sm text-coral">Couldn't load your calendars ({failed}).</p>
    <div><Button type="button" variant="outline" size="sm" onclick={load}>Retry</Button></div>
  {:else if view === null}
    <Skeleton shape="lines" />
  {:else}
    <p class="text-sm text-muted-foreground">
      Their events for today and tomorrow show on your Today page only. Dom doesn't read them in chats or use them for booking.
    </p>
    {#if !reading}
      <p class="text-sm text-muted-foreground">Turn on "Calendar: read events" above to show their events.</p>
    {/if}
    {#if view.calendars.length === 0}
      <p class="text-sm text-muted-foreground">No other calendars on your list.</p>
    {:else}
      <ul class="grid gap-2">
        {#each view.calendars as item (item.id)}
          <li class="flex items-center gap-2">
            <Checkbox
              id={`google-shared-${item.id}`}
              checked={chosen.includes(item.id)}
              disabled={saving || (!chosen.includes(item.id) && chosen.length >= view.max)}
              onCheckedChange={(on) => pick(item.id, on === true)}
            />
            <label for={`google-shared-${item.id}`} class="min-w-0 flex-1 text-sm break-words">{item.name}</label>
          </li>
        {/each}
      </ul>
      {#if view.more}<p class="text-xs text-muted-foreground">More calendars exist than are listed.</p>{/if}
      <div class="flex flex-wrap items-center gap-2">
        <Button type="button" size="sm" onclick={save} disabled={saving || !changed}>
          {#if saving}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…{:else}Save calendars{/if}
        </Button>
        <span class="text-xs text-muted-foreground">Up to {view.max}.</span>
      </div>
    {/if}
  {/if}
</div>
