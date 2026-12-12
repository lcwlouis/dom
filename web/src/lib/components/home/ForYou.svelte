<script lang="ts">
  import CalendarClock from "@lucide/svelte/icons/calendar-clock";
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import HandHelping from "@lucide/svelte/icons/hand-helping";
  import Lightbulb from "@lucide/svelte/icons/lightbulb";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import MessageCircle from "@lucide/svelte/icons/message-circle";
  import MessageCircleReply from "@lucide/svelte/icons/message-circle-reply";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import Puzzle from "@lucide/svelte/icons/puzzle";
  import Target from "@lucide/svelte/icons/target";
  import Users from "@lucide/svelte/icons/users";
  import Wrench from "@lucide/svelte/icons/wrench";
  import type { Component } from "svelte";
  import { send, type ForYou, type NoticingsData } from "$lib/api";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { toast } from "$lib/toast.svelte";
  import { cn } from "$lib/utils";

  // "For you" (R7): what Dom noticed in his nightly reflection, as a friend would say it, not a task inbox. Each card
  // is its title alone; a tap opens what he said and "Let's do it" (hands it to Dom) or "Not now" (lets it go), one
  // card at a time. The kind and where it came from are glyphs, their words on hover or tap. The latest night shows;
  // older nights fold under "N older ideas".
  let { data, onchange }: { data: ForYou; onchange?: () => void } = $props();
  type Item = ForYou["items"][number];

  let gone = $state<string[]>([]);
  let deciding = $state<string | null>(null);
  let open = $state<string | null>(null);
  let older = $state(false);
  const waiting = $derived(data.items.filter((item) => !gone.includes(item.id)));
  // One night's cards share a day; the server sends the newest first.
  const night = (item: Item) => new Date(item.created_at).toDateString();
  const latest = $derived(waiting.length ? night(waiting[0]) : "");
  const recent = $derived(waiting.filter((item) => night(item) === latest));
  const earlier = $derived(waiting.filter((item) => night(item) !== latest));

  const KIND: Record<string, { word: string; icon: Component }> = {
    deadline: { word: "Coming up", icon: CalendarClock },
    help: { word: "Could help", icon: HandHelping },
    followup: { word: "Follow up", icon: MessageCircleReply },
    idea: { word: "Idea", icon: Lightbulb },
    plugin: { word: "Plugin idea", icon: Puzzle },
  };
  // Where it came from, by the label the server gives (dom/noticings.py); a group chat's own name falls to the last.
  const SOURCE: [RegExp, Component][] = [
    [/^your dm$/i, MessageCircle],
    [/^(memory|dom's notes)$/i, NotebookPen],
    [/^own work$/i, Wrench],
    [/^goals$/i, Target],
  ];
  const sourceIcon = (label: string) => SOURCE.find(([match]) => match.test(label))?.[1] ?? Users;

  // A plugin pitch: "Build it" starts the build (its plugin card still waits for your review); "Not that" means never.
  async function decide(id: string, decision: "accept" | "dismiss" | "decline", revision?: string) {
    deciding = id;
    try {
      const result = await send<NoticingsData & { ok: boolean; message: string; noticing: { status: string } | null }>("/api/noticings/decide", { id, decision, revision });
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

{#snippet card(item: Item)}
  {@const kind = KIND[item.kind] ?? { word: item.kind, icon: Lightbulb }}
  {@const expanded = open === item.id}
  <li>
    <div class="flex items-center gap-2">
      <InfoGlyph label={kind.word} icon={kind.icon} class="size-8 rounded-md bg-raised text-foreground [&_svg]:size-4">{kind.word}</InfoGlyph>
      <button
        type="button"
        class="flex min-h-11 min-w-0 flex-1 items-center gap-2 rounded-md py-2 text-left font-medium outline-none focus-visible:ring-[3px] focus-visible:ring-ring/50"
        aria-expanded={expanded}
        aria-controls="for-you-{item.id}"
        onclick={() => (open = expanded ? null : item.id)}
      >
        <span class="min-w-0 flex-1">{item.title}</span>
        <ChevronDown class={cn("size-4 shrink-0 text-muted-foreground transition-transform duration-(--motion-quick)", expanded && "rotate-180")} aria-hidden="true" />
      </button>
    </div>
    <div id="for-you-{item.id}" hidden={!expanded} class="grid gap-2 pb-3 pl-10">
      {#if item.body}<p class="text-sm text-muted-foreground">{item.body}</p>{/if}
      <div class="flex flex-wrap items-center gap-2">
        <Button size="sm" onclick={() => decide(item.id, "accept", item.revision)} disabled={deciding !== null}>
          {#if deciding === item.id}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" />{/if}
          {item.kind === "plugin" ? "Build it" : "Let's do it"} <span class="sr-only">: {item.title}</span>
        </Button>
        <Button size="sm" variant="ghost" onclick={() => decide(item.id, "dismiss", item.revision)} disabled={deciding !== null}>
          Not now <span class="sr-only">: {item.title}</span>
        </Button>
        {#if item.kind === "plugin"}
          <Button size="sm" variant="ghost" onclick={() => decide(item.id, "decline", item.revision)} disabled={deciding !== null}>
            Not that <span class="sr-only">: {item.title}</span>
          </Button>
        {/if}
        {#if item.source_label}
          <InfoGlyph label="From {item.source_label}" icon={sourceIcon(item.source_label)} class="ml-auto">From {item.source_label}</InfoGlyph>
        {/if}
      </div>
    </div>
  </li>
{/snippet}

<Card.Root aria-labelledby="for-you-title">
  <Card.Header>
    <div class="flex items-center gap-1.5">
      <Card.Title id="for-you-title" class="text-lg">For you</Card.Title>
      <InfoGlyph label="About For you">Things Dom noticed in his nightly reflection. He may bring one up in your DM.</InfoGlyph>
    </div>
    <Card.Action><Lightbulb class="size-4 text-signal" aria-hidden="true" /></Card.Action>
  </Card.Header>
  <Card.Content>
    {#if waiting.length}
      <ul class="divide-y border-t">
        {#each recent as item (item.id)}{@render card(item)}{/each}
        {#if earlier.length && older}
          {#each earlier as item (item.id)}{@render card(item)}{/each}
        {/if}
      </ul>
      {#if earlier.length}
        <div class="border-t">
          <button
            type="button"
            class="flex min-h-11 w-full items-center justify-between gap-2 rounded-md text-left text-sm text-muted-foreground outline-none hover:text-foreground focus-visible:ring-[3px] focus-visible:ring-ring/50"
            aria-expanded={older}
            onclick={() => (older = !older)}
          >
            {earlier.length} older {earlier.length === 1 ? "idea" : "ideas"}
            <ChevronDown class={cn("size-4 transition-transform duration-(--motion-quick)", older && "rotate-180")} aria-hidden="true" />
          </button>
        </div>
      {/if}
    {:else}
      <p class="text-sm text-muted-foreground">Nothing new. Dom shares what he notices after his nightly reflection.</p>
    {/if}
  </Card.Content>
</Card.Root>
