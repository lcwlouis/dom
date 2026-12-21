<script lang="ts">
  import Inbox from "@lucide/svelte/icons/inbox";
  import PageAction from "$lib/components/kit/PageAction.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Sparkles from "@lucide/svelte/icons/sparkles";
  import { onMount } from "svelte";
  import { getJSON, remembered, send, type ChatList as ChatListData, type ChatsData } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import ChatList from "$lib/components/chat/ChatList.svelte";
  import StickerSets from "$lib/components/chat/StickerSets.svelte";
  import UnreachableChats from "$lib/components/chat/UnreachableChats.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Label } from "$lib/components/ui/label";
  import * as Select from "$lib/components/ui/select";
  import type { Destination, Tab } from "$lib/nav";
  import { toast } from "$lib/toast.svelte";

  // All chats (/app/chats), the switcher's overview: every chat with its last line, each opening in Chat, where its
  // own settings now live in its info. Here stays what belongs to no one chat until Stage 1 gives it a home: the
  // everywhere vibe (the agent panel, S2), chats Dom can't reach and the hidden ones, and sticker sets (Settings, S6).
  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  type Written = ChatsData & { message: string; changed?: boolean };

  // What the last visit read shows at once while a fresh read runs (stale-while-revalidate, $lib/api).
  const listPath = "/api/chats/list?panel=false"; // All chats has no DM panel.
  let data = $state<ChatsData | null>(remembered("/api/chats"));
  let list = $state<ChatListData | null>(remembered(listPath));
  let failed = $state("");
  let busy = $state(false); // one write at a time: each answer replaces the page data

  async function load() {
    try {
      [data, list] = await Promise.all([getJSON<ChatsData>("/api/chats", undefined, { keep: true }), getJSON<ChatListData>(listPath, undefined, { keep: true })]);
      failed = "";
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }
  onMount(load);

  /** Run one write; its answer is the fresh page data. A refused write toasts its reason and changes nothing. */
  async function write(path: string, body: object, tone: (changed?: boolean) => "ok" | "error" = () => "ok"): Promise<boolean> {
    if (busy) return false;
    busy = true;
    try {
      const { message, changed, ...fresh } = await send<Written>(path, body);
      data = fresh;
      toast.show(tone(changed), message);
      getJSON<ChatListData>(listPath).then((next) => (list = next), () => {});
      return true;
    } catch {
      return false; // the toast says why
    } finally {
      busy = false;
    }
  }

  const setEverywhere = (preset: string) => write("/api/chats/preset", { chat_id: "all", preset });
  const changeSticker = (action: "add" | "remove", name: string) => write("/api/stickers", { action, name }, (changed) => (changed ? "ok" : "error"));

  const everywhereLabel = $derived(
    data?.everywhere === "auto" ? "Auto (Dom picks daily)" : (data?.presets.find((item) => item.name === data?.everywhere)?.title ?? "None"),
  );
</script>

<PageHeader kicker={destination.label} title="All chats" subtitle={tab.blurb}>
  {#snippet aside()}
    {#if data && data.pending}
      <PageAction href="/app/waiting" variant="secondary" icon={Inbox} label={`${data.pending} waiting for approval`} />
    {/if}
  {/snippet}
</PageHeader>
<PageTabs {destination} {tab} />

{#if data === null && failed}
  <StatusNote tone="error" title="Couldn't load chats" detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="secondary" onclick={load}>Retry</Button>
  </StatusNote>
{:else if data === null || list === null}
  <Skeleton shape="panels" count={3} label="Loading chats…" />
{:else}
  {@const chats = data}
  <Card.Root class="mb-6" aria-labelledby="vibe-title">
    <Card.Content class="grid gap-5 md:grid-cols-[minmax(0,1fr)_16rem] md:items-end">
      <div>
        <p class="kicker flex items-center gap-2"><Sparkles class="size-3.5 text-signal" aria-hidden="true" /> Vibe everywhere</p>
        <h2 id="vibe-title" class="mt-2 text-xl font-semibold tracking-tight">
          {#if chats.vibe.mode === "none"}No preset everywhere{:else}{chats.vibe.title || "His usual self"}{/if}
        </h2>
        <p class="mt-1.5 text-sm text-muted-foreground">
          {#if chats.vibe.mode === "auto"}
            Dom picks his own vibe each day{chats.vibe.source === "switch" ? " (switched mid-day)" : ""}{chats.vibe.since ? ` · ${chats.vibe.since}` : ""}{chats.vibe.reason ? `: ${chats.vibe.reason}` : "."}
          {:else if chats.vibe.mode === "locked"}
            Fixed by you. {chats.vibe.description}
          {:else}
            Chats with no preset of their own use Dom's soul as written.
          {/if}
        </p>
      </div>
      <div class="grid gap-1.5">
        <div class="flex items-center gap-1">
          <Label id="everywhere-label">Everywhere</Label>
          <InfoGlyph label="About the everywhere preset">A chat's own preset, in its info, wins over this one.</InfoGlyph>
        </div>
        <Select.Root type="single" value={chats.everywhere} disabled={busy} onValueChange={setEverywhere}>
          <Select.Trigger class="h-9 w-full" aria-labelledby="everywhere-label">{everywhereLabel}</Select.Trigger>
          <Select.Content>
            <Select.Item value="" label="None" />
            <Select.Item value="auto" label="Auto (Dom picks daily)" />
            {#each chats.presets as item (item.name)}
              <Select.Item value={item.name} label={item.title} />
            {/each}
          </Select.Content>
        </Select.Root>
      </div>
    </Card.Content>
  </Card.Root>

  <section aria-labelledby="all-chats-title" class="mb-8 grid gap-3">
    <div class="flex items-center gap-1.5">
      <h2 id="all-chats-title" class="text-title font-semibold">Chats</h2>
      <InfoGlyph label="About the chats">Open one to read it, leave Dom a note, or change its vibe and personality in its info.</InfoGlyph>
    </div>
    {#if list.chats.length === 0}
      <StatusNote title="Dom doesn't know any chats yet" detail="Chats show up here once you approve them." />
    {:else}
      <ChatList chats={list.chats} class="rounded-xl border bg-surface p-1.5" />
    {/if}
  </section>

  <div class="mb-6"><UnreachableChats {busy} write={(path, body) => write(path, body)} /></div>

  <StickerSets stickers={chats.stickers} {busy} change={changeSticker} write={(path, body) => write(path, body)} />
{/if}
