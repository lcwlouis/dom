<script lang="ts">
  import Lightbulb from "@lucide/svelte/icons/lightbulb";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import { send, type ForYou, type NoticingsData } from "$lib/api";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { toast } from "$lib/toast.svelte";

  // "For you" (R7): what Dom noticed in his nightly reflection, as a friend would say it, not a task inbox. "Let's do
  // it" hands it to Dom to act on; "Not now" lets it go. Either way it leaves this list.
  let { data, onchange }: { data: ForYou; onchange?: () => void } = $props();

  let gone = $state<string[]>([]);
  let deciding = $state<string | null>(null);
  const FIRST = 3; // the card shows this many until "Show more" opens the rest
  let all = $state(false);
  const waiting = $derived(data.items.filter((item) => !gone.includes(item.id)));
  const items = $derived(all ? waiting : waiting.slice(0, FIRST));
  const more = $derived(waiting.length - FIRST);
  const KIND: Record<string, string> = {
    deadline: "Coming up", help: "Could help", followup: "Follow up", idea: "Idea", plugin: "Plugin idea",
  };

  // A plugin pitch: "Build it" starts the build (its plugin card still waits for your review); "Not that" means never.
  async function decide(id: string, decision: "accept" | "dismiss" | "decline") {
    deciding = id;
    try {
      const result = await send<NoticingsData & { ok: boolean; message: string; noticing: { status: string } | null }>("/api/noticings/decide", { id, decision });
      if (result.noticing?.status !== "pending") gone = [...gone, id]; // a build that couldn't start yet stays
      toast.show(result.ok ? "ok" : "error", result.message || (decision === "accept" ? "Dom's on it." : "Let go."));
      onchange?.();
    } catch {
      // the toast says why; the noticing stays
    } finally {
      deciding = null;
    }
  }
</script>

<Card.Root aria-labelledby="for-you-title">
  <Card.Header>
    <div class="flex items-center gap-1.5">
      <Card.Title id="for-you-title" class="text-lg">For you</Card.Title>
      <InfoGlyph label="About For you">Things Dom noticed in his nightly reflection. He may bring one up in your DM.</InfoGlyph>
    </div>
    <Card.Action><Lightbulb class="size-4 text-signal" aria-hidden="true" /></Card.Action>
  </Card.Header>
  <Card.Content>
    {#if items.length}
      <ul class="divide-y border-t">
        {#each items as item (item.id)}
          <li class="grid gap-2 py-3">
            <div class="flex flex-wrap items-center gap-2">
              <Badge variant="secondary">{KIND[item.kind] ?? item.kind}</Badge>
              <span class="min-w-0 font-medium">{item.title}</span>
            </div>
            {#if item.body}<p class="text-sm text-muted-foreground">{item.body}</p>{/if}
            {#if item.source_label}<p class="text-xs text-muted-foreground">From {item.source_label}</p>{/if}
            <div class="flex flex-wrap gap-2">
              <Button size="sm" onclick={() => decide(item.id, "accept")} disabled={deciding !== null}>
                {#if deciding === item.id}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" />{/if}
                {item.kind === "plugin" ? "Build it" : "Let's do it"} <span class="sr-only">: {item.title}</span>
              </Button>
              <Button size="sm" variant="ghost" onclick={() => decide(item.id, "dismiss")} disabled={deciding !== null}>
                Not now <span class="sr-only">: {item.title}</span>
              </Button>
              {#if item.kind === "plugin"}
                <Button size="sm" variant="ghost" onclick={() => decide(item.id, "decline")} disabled={deciding !== null}>
                  Not that <span class="sr-only">: {item.title}</span>
                </Button>
              {/if}
            </div>
          </li>
        {/each}
      </ul>
      {#if more > 0}
        <Button variant="ghost" size="sm" class="mt-2" aria-expanded={all} onclick={() => (all = !all)}>
          {all ? "Show fewer" : `Show ${more} more`}
        </Button>
      {/if}
    {:else}
      <p class="text-sm text-muted-foreground">Nothing new. Dom shares what he notices after his nightly reflection.</p>
    {/if}
  </Card.Content>
</Card.Root>
