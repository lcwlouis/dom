<script lang="ts">
  import EyeOff from "@lucide/svelte/icons/eye-off";
  import RefreshCw from "@lucide/svelte/icons/refresh-cw";
  import Unplug from "@lucide/svelte/icons/unplug";
  import { onMount } from "svelte";
  import { getJSON, type UnreachableChat } from "$lib/api";
  import ChatMessages from "$lib/components/ChatMessages.svelte";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Button } from "$lib/components/ui/button";
  import { Checkbox } from "$lib/components/ui/checkbox";
  import { Label } from "$lib/components/ui/label";

  // Not reachable (E74): chats the current bot can no longer reach, hidden ones included so they can come back. Their
  // history is kept and stays searchable; each can be read, hidden, or forgotten (with its history, after a second
  // ask). `write` is All chats' one-at-a-time write, which answers whether it went through.
  let { busy, write }: { busy: boolean; write: (path: string, body: object) => Promise<boolean> } = $props();

  let unreachable = $state<UnreachableChat[]>([]);
  let forgetting = $state<UnreachableChat | null>(null);
  let wipe = $state(false); // "Delete history too", which asks a second time
  let wiping = $state<UnreachableChat | null>(null);
  let reading = $state<number | null>(null);

  async function load() {
    try {
      unreachable = (await getJSON<{ unreachable: UnreachableChat[] }>("/api/chats/unreachable?include_hidden=true")).unreachable;
    } catch {
      // The section keeps what it showed; the page's own error covers a dashboard that isn't answering.
    }
  }
  onMount(load);

  async function checkNow() {
    if (await write("/api/chats/reachability", {})) await load();
  }
  async function hide(chat: UnreachableChat, hidden: boolean) {
    if (await write("/api/chats/hide", { chat_id: chat.id, hidden })) await load();
  }
  async function forget(chat: UnreachableChat, deleteHistory: boolean) {
    if (await write("/api/chats/forget", { chat_id: chat.id, delete_history: deleteHistory, confirm: deleteHistory })) {
      if (reading === chat.id) reading = null;
      await load();
    }
  }
  const shown = $derived(unreachable.filter((chat) => !chat.hidden));
  const hidden = $derived(unreachable.filter((chat) => chat.hidden));
  const scopeLabel = { owner_dm: "Owner DM", friend_dm: "Friend DM", group: "Group" } as const;
</script>

<section aria-labelledby="unreachable-title" class="grid gap-3">
  <div class="flex flex-wrap items-center gap-x-1.5 gap-y-2">
    <h2 id="unreachable-title" class="text-title font-semibold">Not reachable</h2>
    <InfoGlyph label="About chats Dom can't reach">
      Chats the current bot can no longer reach, for example after a bot token change. Their history is kept and stays searchable. Hide one to
      tidy this list, or forget it to drop it from Dom's chats.
    </InfoGlyph>
    <Button variant="outline" size="sm" class="ml-auto" disabled={busy} onclick={checkNow}><RefreshCw data-icon="inline-start" aria-hidden="true" /> Check now</Button>
  </div>
  {#if shown.length === 0}
    <p class="rounded-xl border border-dashed px-4 py-3 text-body text-muted-foreground">Dom can reach every chat he knows.</p>
  {:else}
    <ul class="divide-y divide-line/70 rounded-xl border bg-surface" aria-label="Chats Dom can't reach">
      {#each shown as chat (chat.id)}
        <li class="grid gap-3 px-3.5 py-2.5">
          <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
            <Unplug class="size-4 shrink-0 text-status-paused" aria-hidden="true" />
            <div class="min-w-0 flex-1 basis-40">
              <p class="truncate text-body font-medium">{chat.title}</p>
              <p class="text-meta text-muted-foreground">
                {scopeLabel[chat.scope]}{chat.since ? `, unreachable since ${chat.since}` : ""}{chat.reason ? `: ${chat.reason}` : ""}
              </p>
            </div>
            <div class="flex items-center gap-1">
              <Button
                variant="ghost"
                size="sm"
                aria-expanded={reading === chat.id}
                aria-label={`Messages in ${chat.title}`}
                onclick={() => (reading = reading === chat.id ? null : chat.id)}
              >
                Messages
              </Button>
              <IconButton label={`Hide ${chat.title}`} icon={EyeOff} disabled={busy} onclick={() => hide(chat, true)} />
              <Button variant="destructive" size="sm" disabled={busy} aria-label={`Forget ${chat.title}`} onclick={() => ((wipe = false), (forgetting = chat))}>Forget</Button>
            </div>
          </div>
          {#if reading === chat.id}<ChatMessages chatId={chat.id} title={chat.title} turns={false} />{/if}
        </li>
      {/each}
    </ul>
  {/if}
  {#if hidden.length}
    <details class="group rounded-xl border bg-surface text-body">
      <summary class="flex min-h-10 cursor-pointer items-center px-3.5 text-muted-foreground outline-none focus-visible:ring-3 focus-visible:ring-ring/50">Hidden ({hidden.length})</summary>
      <ul class="divide-y divide-line/70 border-t" aria-label="Hidden chats">
        {#each hidden as chat (chat.id)}
          <li class="flex items-center gap-3 px-3.5 py-2">
            <span class="min-w-0 flex-1 truncate">{chat.title}</span>
            <Button variant="ghost" size="sm" disabled={busy} aria-label={`Show ${chat.title} again`} onclick={() => hide(chat, false)}>Show again</Button>
          </li>
        {/each}
      </ul>
    </details>
  {/if}
</section>

<AlertDialog.Root open={forgetting !== null} onOpenChange={(open) => !open && (forgetting = null)}>
  <AlertDialog.Content>
    <AlertDialog.Header>
      <AlertDialog.Title>Forget {forgetting?.title}?</AlertDialog.Title>
      <AlertDialog.Description>Dom drops it from his chats. Its history is kept and stays searchable unless you delete it too.</AlertDialog.Description>
    </AlertDialog.Header>
    <div class="flex items-start gap-2.5">
      <Checkbox id="forget-wipe" class="mt-0.5" bind:checked={wipe} />
      <Label for="forget-wipe" class="items-start leading-snug font-normal">Delete history too</Label>
    </div>
    <AlertDialog.Footer>
      <AlertDialog.Cancel variant="outline">Keep it</AlertDialog.Cancel>
      <AlertDialog.Action
        variant="destructive-solid"
        onclick={() => {
          const chat = forgetting;
          forgetting = null;
          if (!chat) return;
          if (wipe) wiping = chat; // the second, explicit confirm
          else forget(chat, false);
        }}
      >
        Forget chat
      </AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>

<AlertDialog.Root open={wiping !== null} onOpenChange={(open) => !open && (wiping = null)}>
  <AlertDialog.Content>
    <AlertDialog.Header>
      <AlertDialog.Title>Delete every message from {wiping?.title}?</AlertDialog.Title>
      <AlertDialog.Description>This can't be undone. Dom forgets the chat and its history is deleted, so search won't find it either.</AlertDialog.Description>
    </AlertDialog.Header>
    <AlertDialog.Footer>
      <AlertDialog.Cancel variant="outline">Keep the history</AlertDialog.Cancel>
      <AlertDialog.Action variant="destructive-solid" onclick={() => { const chat = wiping; wiping = null; chat && forget(chat, true); }}>Delete history and forget</AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
