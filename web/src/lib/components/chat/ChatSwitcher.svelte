<script lang="ts">
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import { Popover } from "bits-ui";
  import type { ChatList as ChatListData, ChatListItem } from "$lib/api";
  import ChatList from "./ChatList.svelte";
  import { initials } from "./initials";
  import { cn } from "$lib/utils";

  // The conversation's own title, which opens every chat (Stage 1's conversation-first Chat, the way Muse switches
  // chats): the chat on screen with a line on Dom there, then a popover with every chat, newest first after your DM,
  // and All chats for the rest (the everywhere vibe, chats Dom can't reach, sticker sets). The same on a phone, where
  // the list takes the screen's width. `open` asks for a fresh list.
  let {
    list,
    current,
    title,
    sub,
    onopen,
    onswitch,
  }: {
    list: ChatListData | null;
    current: number;
    title: string;
    sub: string;
    onopen?: () => void;
    /** A row was clicked: the page may switch in place (and prevent the link's own navigation). */
    onswitch?: (chat: ChatListItem, event: MouseEvent) => void;
  } = $props();

  let open = $state(false);
  const here = $derived(list?.chats.find((chat) => chat.id === current));
  const badge = $derived<Pick<ChatListItem, "title" | "scope">>(here ?? { title, scope: "owner_dm" });
  const gone = $derived((list?.more.unreachable ?? 0) + (list?.more.hidden ?? 0));
</script>

<Popover.Root bind:open onOpenChange={(next) => next && onopen?.()}>
  <Popover.Trigger
    aria-label={`Switch chat: ${title}`}
    class="flex min-w-0 items-center gap-2.5 rounded-lg py-1 pr-2 pl-1 text-left outline-none transition-colors duration-(--motion-quick) hover:bg-raised focus-visible:ring-3 focus-visible:ring-ring/50 data-[state=open]:bg-raised"
  >
    <span
      class={cn(
        "grid size-8 shrink-0 place-items-center rounded-full border text-caption font-semibold",
        badge.scope === "owner_dm" ? "border-signal/40 bg-tint text-signal-strong" : "bg-surface text-muted-foreground",
      )}
      aria-hidden="true">{initials(badge)}</span
    >
    <span class="grid min-w-0">
      <span class="flex min-w-0 items-center gap-1">
        <span class="truncate font-medium">{title}</span>
        <ChevronDown class="size-3.5 shrink-0 text-muted-foreground transition-transform duration-(--motion-quick) {open ? 'rotate-180' : ''}" aria-hidden="true" />
      </span>
      {#if sub}<span class="truncate text-caption text-muted-foreground">{sub}</span>{/if}
    </span>
  </Popover.Trigger>
  <Popover.Portal>
    <Popover.Content
      side="bottom"
      align="start"
      sideOffset={6}
      collisionPadding={16}
      aria-label="Chats"
      class="data-open:animate-in data-closed:animate-out data-closed:fade-out-0 data-open:fade-in-0 data-open:zoom-in-95 z-50 flex max-h-[min(32rem,70dvh)] w-[min(24rem,calc(100vw-2rem))] flex-col overflow-hidden rounded-xl border bg-overlay text-foreground shadow-xl duration-(--motion-quick) outline-none motion-reduce:animate-none"
    >
      {#if !list}
        <div class="grid gap-2 p-2" aria-hidden="true">
          {#each [0, 1, 2] as index (index)}<div class="skeleton h-12 rounded-lg"></div>{/each}
        </div>
        <p class="sr-only" role="status">Loading chats…</p>
      {:else}
        <div class="min-h-0 overflow-y-auto overscroll-contain p-1.5">
          <ChatList
            chats={list.chats}
            {current}
            onpick={(chat, event) => {
              open = false;
              onswitch?.(chat, event);
            }}
          />
        </div>
        <div class="grid gap-0.5 border-t p-1.5 text-meta">
          {#if gone}
            <a href="/app/chats#unreachable-title" onclick={() => (open = false)} class="flex min-h-10 items-center rounded-lg px-2.5 text-muted-foreground outline-none hover:bg-raised focus-visible:ring-3 focus-visible:ring-ring/50">
              More: {[list.more.unreachable ? `not reachable (${list.more.unreachable})` : "", list.more.hidden ? `hidden (${list.more.hidden})` : ""].filter(Boolean).join(" · ")}
            </a>
          {/if}
          <a href="/app/chats" onclick={() => (open = false)} class="flex min-h-10 items-center rounded-lg px-2.5 font-medium text-signal-strong outline-none hover:bg-raised focus-visible:ring-3 focus-visible:ring-ring/50">
            All chats <ChevronRight class="ml-auto size-4" aria-hidden="true" />
          </a>
        </div>
      {/if}
    </Popover.Content>
  </Popover.Portal>
</Popover.Root>
