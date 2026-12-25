<script lang="ts">
  import Inbox from "@lucide/svelte/icons/inbox";
  import MessagesSquare from "@lucide/svelte/icons/messages-square";
  import ArrowLeft from "@lucide/svelte/icons/arrow-left";
  import Info from "@lucide/svelte/icons/info";
  import Route from "@lucide/svelte/icons/route";
  import X from "@lucide/svelte/icons/x";
  import { tick, untrack } from "svelte";
  import type { ChatList, ChatListItem, ChatsData, ChatSummary, TalkData } from "$lib/api";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import ChatInfo from "$lib/components/chat/ChatInfo.svelte";
  import { chatHref } from "$lib/components/chat/ChatList.svelte";
  import Conversation from "$lib/components/chat/Conversation.svelte";
  import CountBadge from "$lib/components/kit/CountBadge.svelte";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import ChatAvatar from "./ChatAvatar.svelte";
  import { Button } from "$lib/components/ui/button";
  import { waitingTargetHref } from "$lib/deep-link";
  import { waiting } from "$lib/nav";
  import { shell } from "$lib/shell.svelte";
  import { cn } from "$lib/utils";

  // Chat in the new look: the rooms, the conversation and, on demand, an inspector (a side thread or the chat's
  // info) in one workspace. Chat.svelte keeps the address, the reads and every action; this lays them out.
  //   above 940 px of content: a 248 px list and the log, or 190 + log + 300 with the inspector open;
  //   691 to 940 px: a 200–240 px list, and an open inspector of 260 px takes the list's place;
  //   690 px and below: one pane at a time. Back returns to the pane before, with its draft, anchor and focus, all of
  //   which stay mounted (hidden) while another pane is shown.
  // Escape closes the inspector and puts the owner back in the conversation's composer.
  let {
    list,
    listFailed,
    readerPane,
    chatId,
    owner,
    title,
    sub,
    tracing,
    traced,
    turn,
    thread,
    sideFrom,
    chats,
    home,
    takeEarly,
    onswitch,
    ontrace,
    onopenthread,
    onstartthread,
    onthread,
    onclosethread,
    onsettled,
    onstate,
    onchatschange,
    onretrylist,
  }: {
    list: ChatList | null;
    listFailed: boolean;
    readerPane: "talk" | "inspector" | null;
    chatId: number | null;
    /** The signed-in owner: their DM's id, known once the list is read. */
    owner: number | undefined;
    title: string;
    sub: string;
    tracing: boolean;
    traced: boolean;
    turn: number | null;
    thread: number | null;
    sideFrom: number | null;
    chats: ChatsData | null;
    home: ChatSummary | null;
    takeEarly: (path: string) => Promise<TalkData> | undefined;
    onswitch: (chat: ChatListItem, event: MouseEvent) => void;
    ontrace: (value: boolean) => void;
    onopenthread: (id: number) => void;
    onstartthread: (msgId: number) => void;
    onthread: (id: number) => void;
    onclosethread: () => void;
    onsettled: () => void;
    onstate: (state: { full: boolean; traced: boolean; typing: boolean; failed: string }) => void;
    onchatschange: (fresh: ChatsData) => void;
    onretrylist: () => void;
  } = $props();

  const threadOpen = $derived(thread !== null || sideFrom !== null);
  let infoOpen = $state(false);
  $effect(() => {
    // Browser history can change rooms without going through pick().
    void chatId;
    infoOpen = false;
  });
  const inspector = $derived<"thread" | "info" | null>(threadOpen ? "thread" : infoOpen ? "info" : null);
  // On a phone, which one pane shows: the rooms, or the conversation (the inspector shows over it when open).
  let roomsShown = $state(false);
  const phonePane = $derived(inspector ? "inspector" : roomsShown ? "rooms" : "talk");

  let announcement = $state("");
  let root = $state<HTMLElement | null>(null);

  const here = $derived(chatId ?? owner);
  const currentRoom = $derived(list?.chats.find(chat => chat.id === here));
  const infoChat = $derived.by(() => {
    const row = chats?.chats.find((chat) => chat.id === here);
    return row ? { ...row, title: chatId === null ? "your DM" : title } : row;
  });
  const scopeWord = { owner_dm: "Your DM", friend_dm: "Friend's DM", group: "Group" } as const;

  let focusRun = 0;
  async function focusPane(selector: string) {
    const run = ++focusRun;
    await tick();
    if (run === focusRun) root?.querySelector<HTMLElement>(selector)?.focus();
  }

  /** Put the owner in a composer once it can take text: the side thread's, or the conversation's. */
  async function focusComposer(where: "talk" | "side" = "talk") {
    const run = ++focusRun;
    for (let tries = 0; tries < 40; tries++) {
      await tick();
      if (run !== focusRun || !root) return;
      const field = root?.querySelector<HTMLTextAreaElement>(`#${where}-draft:not(:disabled), #${where}-note:not(:disabled)`);
      if (field && field.checkVisibility()) {
        field.focus();
        return;
      }
      await new Promise((resolve) => setTimeout(resolve, 50));
    }
  }

  // What had focus when an inspector opened, so closing it (Back, the close button) returns there.
  let opener: HTMLElement | null = null;
  let was: typeof inspector = untrack(() => inspector);
  $effect(() => {
    const now = inspector;
    if (now === was) return;
    if (now && !was) opener = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    if (!now && was) {
      const back = opener;
      opener = null;
      const run = ++focusRun;
      tick().then(() => {
        if (run !== focusRun) return;
        if (back?.isConnected && back.checkVisibility()) back.focus();
        else focusComposer();
      });
    }
    if (now === "info") focusPane('[aria-label="Close chat info"]');
    if (now === "thread") focusComposer("side");
    was = now;
  });

  function pick(chat: ChatListItem, event: MouseEvent) {
    const same = chat.id === here || (chat.scope === "owner_dm" && chatId === null);
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    roomsShown = false;
    // Opening a conversation is a reading action. Cancel pending focus from the old room,
    // and let keyboard navigation start at the conversation without opening the phone keyboard.
    ++focusRun;
    if (same) {
      event.preventDefault();
      focusPane("[data-chat-title]");
      return;
    }
    infoOpen = false;
    // Dismissing the previous room’s inspector must not restore its composer.
    was = null;
    opener = null;
    onswitch(chat, event);
    announcement = `Opened ${chat.scope === "owner_dm" ? "your DM with Dom" : chat.title}.`;
    focusPane("[data-chat-title]");
  }

  function close() {
    if (threadOpen) onclosethread();
    infoOpen = false;
  }
  function onkeydown(event: KeyboardEvent) {
    if (readerPane || event.key !== "Escape" || event.defaultPrevented) return;
    // A dialog, menu or popover open over the workspace closes itself first.
    if (event.target instanceof Element && event.target.closest("[role=dialog],[role=alertdialog],[role=menu],[role=listbox]")) return;
    if (inspector) {
      event.preventDefault();
      opener = null; // Escape puts the owner back in the composer
      close();
      focusComposer();
    } else if (roomsShown) {
      event.preventDefault();
      roomsShown = false;
      focusComposer();
    }
  }

  const roomSub = (chat: ChatListItem) =>
    chat.typing ? (chat.scope === "owner_dm" ? "typing…" : "Dom is replying…") : chat.last ? `${chat.last.who}: ${chat.last.text}` : scopeWord[chat.scope];
</script>

{#snippet talkBar(_title: string)}
  {#if !readerPane}
  <IconButton label="All chats" icon={ArrowLeft} size="icon-lg" class="phone-only size-11 shrink-0" onclick={() => {
    roomsShown = true;
    focusPane('.rooms [aria-current="page"]');
  }} />
  {/if}
  {#if currentRoom && currentRoom.scope !== "owner_dm"}
    <div class="mr-1"><ChatAvatar chat={currentRoom} /></div>
  {/if}
  <div class="min-w-0 flex-1 py-2">
    <h2 data-chat-title tabindex="-1" class="truncate text-title font-semibold tracking-tight">{chatId === null ? "Dom" : title}</h2>
    <!-- Your DM, or another chat read along: what's written here never posts there. -->
    <p class="text-meta text-muted-foreground" class:truncate={chatId !== null}>
      {#if chatId === null}{sub ? `Your DM · ${sub}` : "Your DM"}
      {:else}<span class="max-sm:sr-only">{sub ? `${sub} · ` : ""}</span>Read along{/if}
    </p>
  </div>
  {#if !readerPane}
  <IconButton
    label={traced ? "Trace" : "Trace is off: Dom couldn't open its trace store"}
    icon={Route}
    size="icon-lg"
    class={cn("size-11 shrink-0", tracing && "bg-look-selected text-signal")}
    aria-pressed={tracing}
    disabled={!traced}
    onclick={() => ontrace(!tracing)}
  />
  <IconButton
    label="Chat info"
    icon={Info}
    size="icon-lg"
    class={cn("size-11 shrink-0", inspector === "info" && "bg-look-selected text-signal")}
    aria-pressed={inspector === "info"}
    onclick={() => {
      if (threadOpen) onclosethread();
      infoOpen = !infoOpen;
    }}
  />
  {/if}
{/snippet}

{#snippet threadBar(threadTitle: string)}
  <div class="min-w-0 flex-1 py-2">
    <h2 class="truncate text-title font-semibold tracking-tight">Side thread</h2>
    <p class="truncate text-meta text-muted-foreground">{threadTitle || (chatId === null ? "In your DM" : `In ${title}`)}</p>
  </div>
  {#if !readerPane}<IconButton label="Close the side thread" icon={X} size="icon-lg" class="size-11 shrink-0" onclick={onclosethread} />{/if}
{/snippet}

<svelte:window onkeydowncapture={onkeydown} />

<LookScope class="chat-ws-root flex min-h-0 flex-col max-lg:flex-1">
  <!-- The page's heading, for the router's focus and screen readers; the workspace's own bars name what is open. -->
  <h1 tabindex="-1" class="sr-only">{chatId === null ? "Dom" : title}</h1>
  <p class="sr-only" aria-live="polite" data-chat-announce>{announcement}</p>

  <div
    bind:this={root}
    data-chat-workspace
    data-inspect={inspector ?? undefined}
    data-phone={readerPane ?? phonePane}
    class="chat-ws relative grid min-h-0 overflow-hidden rounded-[1.25rem] border bg-surface max-lg:flex-1"
  >
    <nav class="pane rooms flex min-h-0 flex-col overflow-y-auto border-r px-2.5 py-4" aria-label="Chats">
      <h2 class="mx-2.5 mb-3 text-xl leading-tight font-semibold tracking-tight">Chats</h2>
      {#if list}
        <ul class="grid gap-1">
          {#each list.chats as chat (chat.id)}
            {@const selected = chat.id === here}
            <li>
              <a
                href={chatHref(chat)}
                aria-current={selected ? "page" : undefined}
                onclick={(event) => pick(chat, event)}
                class={cn(
                  "flex min-h-16 items-center gap-2.5 rounded-xl px-2.5 py-2 text-meta outline-none hover:bg-look-hover",
                  selected && "bg-look-selected text-signal hover:bg-look-selected",
                )}
              >
                <ChatAvatar {chat} />
                <span class="grid min-w-0 flex-1">
                  <strong class="line-clamp-2 font-semibold [overflow-wrap:anywhere]">{chat.scope === "owner_dm" ? "Dom" : chat.title}</strong>
                  <span class={cn("truncate text-caption", chat.typing ? "text-signal" : "text-muted-foreground")}>
                    <span class="sr-only">{scopeWord[chat.scope]}. </span>{roomSub(chat)}
                  </span>
                </span>
                <CountBadge count={chat.unread} what="unread" class="shrink-0" />
              </a>
            </li>
          {/each}
        </ul>
      {:else if listFailed}
        <div class="grid gap-2 px-2.5 text-meta text-muted-foreground">
          <p>Couldn't load your chats.</p>
          <Button size="sm" variant="outline" onclick={onretrylist}>Try again</Button>
        </div>
      {:else}
        <p class="sr-only" role="status">Loading your chats…</p>
        <div class="grid gap-2 px-1" aria-hidden="true" data-skeleton>{#each [0, 1, 2] as index (index)}<div class="skeleton h-14 rounded-xl"></div>{/each}</div>
      {/if}
      <div class="mt-4 grid gap-1 border-t pt-3">
        <a href={waiting.href} class="flex min-h-11 items-center gap-2 rounded-xl px-2.5 text-meta font-semibold outline-none hover:bg-look-hover">
          <Inbox class="size-4 shrink-0 text-signal" aria-hidden="true" />{waiting.label}
          {#if shell.waiting > 0}
            <span class="rounded-lg bg-look-attention-tint px-1.5 text-meta font-semibold text-look-attention-ink tabular-nums">{shell.waiting}<span class="sr-only"> waiting</span></span>
          {/if}
        </a>
        <a href="/app/chats" class="flex min-h-11 items-center gap-2 rounded-xl px-2.5 text-meta text-muted-foreground outline-none hover:bg-look-hover"><MessagesSquare class="size-4 shrink-0 text-signal" aria-hidden="true" />All chats</a>
      </div>
    </nav>

    <section class="pane talk flex min-h-0 min-w-0 flex-col" aria-label={chatId === null ? "Your DM with Dom" : `Conversation in ${title}`}>
      {#if owner === undefined}
        <!-- Drafts are kept for the signed-in owner: the conversation opens once the list says who that is. -->
        {#if listFailed}
          <StatusNote class="m-4" tone="error" title="Couldn't open the conversation" detail="Dom's chats didn't load.">
            <Button variant="outline" onclick={onretrylist}>Try again</Button>
          </StatusNote>
        {:else}
          <div class="grid gap-3 p-4" aria-hidden="true" data-skeleton>{#each [0, 1, 2] as index (index)}<div class={cn("skeleton h-12 w-2/3 rounded-2xl", index % 2 && "ml-auto")}></div>{/each}</div>
        {/if}
      {:else}
        {#if chatId === null && home}
          {@const held = home.waiting.items.filter((item) => item.target?.type === "proposal" && item.target.publicId && item.label.startsWith("Message to another chat"))}
          {#if held.length}
            <div class="grid max-h-28 shrink-0 gap-1 overflow-y-auto border-b px-4 py-2 text-meta">
              {#each held as item}
                <a class="truncate text-signal-strong underline" href={waitingTargetHref(item.target)}>{item.detail || item.title}</a>
              {/each}
            </div>
          {/if}
        {/if}
        {#key `${chatId}:${tracing}`}
          <Conversation
            {chatId}
            {tracing}
            {turn}
            {title}
            {owner}
            {takeEarly}
            header={talkBar}
            {onstate}
            {onsettled}
            onopenthread={(id) => onopenthread(id)}
            onstartthread={(msgId) => onstartthread(msgId)}
          />
        {/key}
      {/if}
    </section>

    {#if inspector}
      <aside class="pane inspector flex min-h-0 min-w-0 flex-col border-l" aria-label={inspector === "thread" ? "Side thread" : "Chat info"}>
        {#if inspector === "thread" && owner !== undefined}
          {#key `${chatId}:${thread}:${sideFrom}`}
            <Conversation {chatId} tracing={false} {title} {owner} header={threadBar} {thread} {sideFrom} {onthread} {onsettled} />
          {/key}
        {:else}
          <div class="mx-4 flex min-h-[4.25rem] shrink-0 items-center gap-1 border-b">
            <h2 class="min-w-0 flex-1 truncate text-title font-semibold tracking-tight">Chat info</h2>
            <IconButton label="Close chat info" icon={X} size="icon-lg" class="size-11 shrink-0" onclick={() => (infoOpen = false)} />
          </div>
          <div class="min-h-0 flex-1 overflow-y-auto p-4">
            <ChatInfo chat={infoChat} data={chats} {home} onchange={onchatschange} />
          </div>
        {/if}
      </aside>
    {/if}
  </div>
</LookScope>

<style>
  /* The workspace's panes follow the width the page gives it, not the window's: 940 and 690 px of content. */
  :global(.chat-ws-root) {
    container: chat-ws / inline-size;
  }
  .chat-ws {
    grid-template-columns: 248px minmax(0, 1fr);
    grid-template-rows: minmax(0, 1fr);
  }
  .chat-ws[data-inspect] {
    grid-template-columns: 190px minmax(0, 1fr) 300px;
  }
  .rooms {
    background: color-mix(in srgb, var(--raised) 55%, var(--surface));
  }
  .chat-ws :global(.phone-only) {
    display: none;
  }
  /* A wide screen gives the workspace the window's height below the shell, so the log scrolls and the composer stays. */
  @media (min-width: 1024px) {
    .chat-ws {
      height: clamp(28rem, calc(100dvh - 4.75rem), 70rem);
    }
  }
  @container chat-ws (max-width: 940px) {
    .chat-ws {
      grid-template-columns: clamp(200px, 26%, 240px) minmax(0, 1fr);
    }
    .chat-ws[data-inspect] {
      grid-template-columns: minmax(0, 1fr) 260px;
    }
    .chat-ws[data-inspect] .rooms {
      display: none;
    }
  }
  @container chat-ws (max-width: 690px) {
    .chat-ws,
    .chat-ws[data-inspect] {
      display: block;
    }
    .chat-ws[data-inspect] .rooms {
      display: flex;
    }
    .pane {
      position: absolute;
      inset: 0;
      border: 0;
    }
    /* One pane shows. The others stay mounted, hidden from sight, pointer and screen reader, so Back finds them as left. */
    .chat-ws[data-phone="rooms"] .pane:not(.rooms),
    .chat-ws[data-phone="talk"] .pane:not(.talk),
    .chat-ws[data-phone="inspector"] .pane:not(.inspector) {
      visibility: hidden;
      pointer-events: none;
    }
    .chat-ws :global(.phone-only) {
      display: inline-flex;
    }
  }
</style>
