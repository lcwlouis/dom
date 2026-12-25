<script lang="ts">
  import ArrowLeft from "@lucide/svelte/icons/arrow-left";
  import PanelRightOpen from "@lucide/svelte/icons/panel-right-open";
  import X from "@lucide/svelte/icons/x";
  import { onMount, tick, untrack } from "svelte";
  import { MediaQuery } from "svelte/reactivity";
  import { getJSON, type ChatList, type ChatListItem, type ChatsData, type TalkData } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import ChatInfo from "$lib/components/chat/ChatInfo.svelte";
  import ChatSwitcher from "$lib/components/chat/ChatSwitcher.svelte";
  import ChatWorkspace from "$lib/components/chat/ChatWorkspace.svelte";
  import Conversation from "$lib/components/chat/Conversation.svelte";
  import { ListReads } from "$lib/components/chat/list-reads";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import PinnedWorkspace from "$lib/components/kit/PinnedWorkspace.svelte";
  import { buttonVariants } from "$lib/components/ui/button";
  import { Label } from "$lib/components/ui/label";
  import * as Sheet from "$lib/components/ui/sheet";
  import { Switch } from "$lib/components/ui/switch";
  import { look } from "$lib/look.svelte";
  import type { Destination, Tab } from "$lib/nav";
  import { backConfirmed, navigate, route, visit } from "$lib/router.svelte";
  import { provideArtifactReader, type Card } from "$lib/components/artifacts/artifacts";
  import LazyPage from "$lib/components/LazyPage.svelte";
  import LookScope from "$lib/components/kit/LookScope.svelte";

  // Chat, where the dashboard opens (/app): Talk and Chats in one place, conversation first (Stage 1, S4). The chat on
  // screen fills the page; its title is the switcher that opens every other chat, newest first after your DM, and All
  // chats for the rest. Its info (presence, vibe, personality, media, fresh start, and in a group Leave)
  // sits beside it on a wide screen and slides in on a phone. The address says which chat (`?chat=`, none for your
  // DM), whether Trace is on (`?trace=1`) and which turn a link opened (`?turn=`), so old /app/talk and /app/chats
  // links, a search hit and the status pill all land on the right chat. Switching chats here keeps the history: Back
  // returns to the chat before. A side thread (`?thread=`, or `?side=` for one about to start from a message) opens
  // beside the conversation on a wide screen, in place of the info, and in place of the conversation on a phone.
  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const PANEL_MS = 15_000;
  const params = $derived(new URLSearchParams(route.search));
  const asked = $derived.by(() => {
    const value = params.get("chat");
    return value && /^-?\d+$/.test(value) ? Number(value) : null;
  });
  const tracing = $derived(params.get("trace") === "1");
  const turn = $derived(params.get("turn") && /^\d+$/.test(params.get("turn")!) ? Number(params.get("turn")) : null);
  const thread = $derived(/^-?\d+$/.test(params.get("thread") ?? "") ? Number(params.get("thread")) : null);
  const sideFrom = $derived(thread === null && /^\d+$/.test(params.get("side") ?? "") ? Number(params.get("side")) : null);
  const threadOpen = $derived(thread !== null || sideFrom !== null);

  let list = $state<ChatList | null>(null);
  let chats = $state<ChatsData | null>(null);
  const home = $derived(list?.summary ?? null);
  const dm = $derived(list?.chats.find((chat) => chat.scope === "owner_dm"));
  // null is the owner's DM, however a link named it.
  const chatId = $derived(asked !== null && asked === dm?.id ? null : asked);
  const current = $derived<ChatListItem | undefined>(chatId === null ? dm : list?.chats.find((chat) => chat.id === chatId));
  const title = $derived(chatId === null ? "Your DM" : (current?.title ?? "This chat"));

  // A reader is a sibling of the workspace. Hide the conversation on phones without
  // unmounting either composer or its scroll position. Browser Back closes the reader.
  const artifact = $derived(chatId === null ? params.get("artifact") : null);
  const reading = $derived(artifact !== null);
  let fromSide = $state(false);
  let opener: HTMLElement | null = null;
  let select = $state<((card: Card) => void) | undefined>();
  function showArtifact(card: Card, replace = true) {
    const url = new URL(location.href);
    url.searchParams.set("artifact", card.id);
    url.searchParams.set("version", String(card.version));
    // The entry pushed to open the reader is marked, and stays marked across versions: closing goes back over it.
    navigate(url.href, { replace, state: replace ? history.state : { reader: true } });
  }
  provideArtifactReader((card, button, side, reply) => {
    if (reading) return;
    fromSide = side;
    opener = button;
    select = reply;
    showArtifact(card, false);
  });
  let closing = false; // Back is on its way: a second close must not go back twice
  let revising: Card | undefined; // handed over once the conversation shows again
  function closeArtifact(reply?: Card) {
    if (closing) return;
    if (reply) {
      opener = null;
      revising = reply;
    }
    if (history.state?.reader) {
      closing = true;
      backConfirmed(); // the reader has already asked about unsaved changes
      return;
    }
    // A direct link has no conversation entry behind it.
    const url = new URL(location.href);
    url.searchParams.delete("artifact");
    url.searchParams.delete("version");
    navigate(url.href, { replace: true });
  }
  $effect(() => {
    if (reading) return;
    const focus = opener;
    const card = revising;
    const reply = select;
    opener = null;
    select = undefined;
    revising = undefined;
    closing = false;
    if (card) untrack(() => reply?.(card)); // its reads are not this effect's
    if (focus) tick().then(() => {
      focus.focus({ preventScroll: true });
      focus.scrollIntoView({ block: "nearest" });
    });
  });

  // What the conversation on screen reported: whether traces are on at all, and whether Dom is typing there.
  let traced = $state(true);
  let typing = $state(false);
  let opened = $state(false); // the page's first conversation scrolls a wide screen to it; a switch later doesn't
  let infoOpen = $state(false);
  const wide = new MediaQuery("(min-width: 1024px)");

  const abort = new AbortController();
  // The new look mounts the conversation once the list says who the owner is. Its first page is asked for beside the
  // list, not after it, and handed to the first conversation if that is the page it wants.
  let early = untrack(() => {
    if (!look.on || threadOpen || params.has("message")) return null;
    const path = `/api/talk?${asked === null ? "" : `chat=${asked}&`}${tracing ? "trace=1" : ""}`;
    const answer = getJSON<TalkData>(path, abort.signal);
    answer.catch(() => {}); // it can fail before a conversation takes it, or with none to take it
    return { path, answer };
  });
  /** Once only, and only for the page asked for: any later mount reads for itself. */
  function takeEarly(path: string) {
    const answer = early?.path === path ? early.answer : undefined;
    early = null;
    return answer;
  }
  let listFailed = $state(false);
  const listReads = new ListReads<ChatList>(
    (signal) => getJSON("/api/chats/list", signal),
    (next) => {
      list = next;
      listFailed = false;
    },
    () => {
      listFailed = true; // the switcher keeps the last list it had
      early = null; // old by the time a retry works
    },
  );
  const loadList = () => listReads.refresh();
  async function loadChats() {
    try {
      chats = await getJSON<ChatsData>("/api/chats", abort.signal);
    } catch {
      // the info keeps the last answer
    }
  }
  onMount(() => {
    listReads.poll();
    loadChats();
    const refresh = () => {
      if (document.visibilityState === "visible") listReads.poll();
    };
    const timer = setInterval(refresh, PANEL_MS);
    document.addEventListener("visibilitychange", refresh);
    return () => {
      abort.abort();
      listReads.stop();
      document.removeEventListener("visibilitychange", refresh);
      clearInterval(timer);
    };
  });

  /** Change what the address says, in place: the router's search follows, and with it the chat on screen. */
  function go(change: (url: URL) => void, push: boolean) {
    const url = new URL(location.href);
    change(url);
    if (url.search === location.search) return;
    visit(url.href, push ? {} : { replace: true, state: history.state });
  }

  // A row in the switcher switches here without the router's page change (which scrolls to the top and moves focus
  // to the heading). A modified click still opens the row's link as usual, in a new tab or window.
  function switchTo(chat: ChatListItem, event: MouseEvent) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    traced = true;
    typing = false;
    go((url) => {
      if (chat.scope === "owner_dm") url.searchParams.delete("chat");
      else url.searchParams.set("chat", String(chat.id));
      for (const key of ["turn", "thread", "side", "message", "artifact", "version"]) url.searchParams.delete(key);
    }, true);
    // The new chat's conversation has its own title: focus goes back there, as it would to the one that was clicked
    // (once the popover has closed and tried to return it to the old one).
    setTimeout(() => document.querySelector<HTMLElement>("[data-talk-card] [data-popover-trigger]")?.focus());
  }

  function setTracing(value: boolean) {
    go((url) => {
      if (value) url.searchParams.set("trace", "1");
      else {
        url.searchParams.delete("trace");
        url.searchParams.delete("turn");
      }
    }, false);
  }

  /** Open a side thread, or one about to start from a message: a new history entry, so Back closes it. */
  function openThread(change: { thread?: number; side?: number }) {
    if (reading) return;
    go((url) => {
      url.searchParams.delete("thread");
      url.searchParams.delete("message");
      url.searchParams.delete("side");
      if (change.thread !== undefined) url.searchParams.set("thread", String(change.thread));
      if (change.side !== undefined) url.searchParams.set("side", String(change.side));
    }, true);
    if (!wide.current) window.scrollTo({ top: 0 });
  }
  /** The first message made the thread: the address names it now, in place. */
  function threadMade(id: number) {
    // The entry behind an open reader still says ?side=: close in place rather than go back to it.
    if (reading) history.replaceState({ ...history.state, reader: false }, "");
    go((url) => {
      url.searchParams.delete("side");
      url.searchParams.set("thread", String(id));
    }, false);
  }
  function closeThread() {
    if (reading) return;
    go((url) => {
      url.searchParams.delete("message");
      url.searchParams.delete("thread");
      url.searchParams.delete("side");
    }, true);
  }

  function noteState(state: { traced: boolean; typing: boolean; failed: string }) {
    opened = opened || !state.failed;
    traced = state.traced;
    typing = state.typing;
  }

  const word = { online: "online", asleep: "asleep", offline: "away" } as const;
  const sub = $derived.by(() => {
    if (!current) return "";
    if (typing || current.typing) return chatId === null ? "typing…" : "Dom is replying…";
    const presence = `${word[current.state]}${current.until ? ` till ${current.until}` : ""}`;
    // The workspace already names Dom above this line. Keep room for the full time on a phone.
    if (chatId === null) return look.on ? presence : `Dom is ${presence}`;
    return `${current.scope === "group" ? "Group" : "Friend's DM"} · Dom is ${presence}`;
  });
  // The info's chat: the Chats data for its settings, named the way the list names it (never by its id).
  const infoChat = $derived.by(() => {
    const row = chats?.chats.find((chat) => chat.id === (chatId ?? dm?.id));
    return row && current ? { ...row, title: chatId === null ? "your DM" : current.title } : row;
  });
</script>

<div class={reading ? "min-w-0 max-lg:flex max-lg:min-h-0 max-lg:flex-1 lg:grid lg:grid-cols-2 lg:gap-3" : "contents"}>
<div class={reading ? "min-w-0 max-lg:hidden" : "contents"}>
{#if look.on}
  <!-- The new look: the rooms, the conversation and its inspector in one workspace. The classic page is below. -->
  <ChatWorkspace
    {list}
    {listFailed}
    readerPane={reading ? fromSide ? "inspector" : "talk" : null}
    {chatId}
    owner={dm?.id}
    {title}
    {sub}
    {tracing}
    {traced}
    {turn}
    {thread}
    {sideFrom}
    {chats}
    {home}
    {takeEarly}
    onswitch={switchTo}
    ontrace={setTracing}
    onopenthread={(id) => openThread({ thread: id })}
    onstartthread={(msgId) => openThread({ side: msgId })}
    onthread={threadMade}
    onclosethread={closeThread}
    onsettled={loadList}
    onstate={noteState}
    onchatschange={(fresh) => ((chats = fresh), loadList())}
    onretrylist={loadList}
  />
{:else}
{#snippet info()}
  <ChatInfo chat={infoChat} data={chats} {home} onchange={(fresh) => ((chats = fresh), loadList())} />
{/snippet}

{#snippet bar(_title: string)}
  <ChatSwitcher {list} current={chatId ?? dm?.id ?? 0} {title} {sub} onopen={loadList} onswitch={switchTo} />
  {#if chatId !== null}
    <InfoGlyph label="About this chat" class="max-sm:hidden">One line a message, the way Dom reads it here. A note you add only Dom sees.</InfoGlyph>
  {/if}
  <span class="ml-auto flex shrink-0 items-center gap-1.5">
    <Switch id="talk-trace" checked={tracing} onCheckedChange={setTracing} disabled={!traced || reading} />
    <Label for="talk-trace">Trace</Label>
    <InfoGlyph label="About Trace">Shows every turn's full audit between the messages: triage, the exact prompt, each model call with its request and response, tools, checks, delivery and what ran after. Secrets are redacted.</InfoGlyph>
  </span>
  <Sheet.Root bind:open={infoOpen}>
    <Sheet.Trigger>
      {#snippet child({ props })}<IconButton {...props} label="Chat info" icon={PanelRightOpen} variant="ghost" class="shrink-0 lg:hidden" />{/snippet}
    </Sheet.Trigger>
    <Sheet.Content onswipe={() => (infoOpen = false)}>
      <div class="flex items-center justify-between px-4 pt-4 pb-2">
        <Sheet.Title class="text-lg font-semibold tracking-tight">Chat info</Sheet.Title>
        <Sheet.Close class={buttonVariants({ variant: "ghost", size: "sm" })}>Done</Sheet.Close>
      </div>
      <div class="overflow-y-auto px-4 pb-[max(1.5rem,env(safe-area-inset-bottom))]">{@render info()}</div>
    </Sheet.Content>
  </Sheet.Root>
{/snippet}

{#snippet threadBar(threadTitle: string)}
  <IconButton label="Back to the chat" icon={ArrowLeft} variant="ghost" class="shrink-0 lg:hidden" onclick={closeThread} />
  <div class="min-w-0 flex-1 px-1">
    <p class="kicker">Side thread{chatId === null ? "" : ` · ${title}`}</p>
    <p class="truncate text-sm font-semibold">{threadTitle || "…"}</p>
  </div>
  <IconButton label="Close the side thread" icon={X} variant="ghost" class="shrink-0 max-lg:hidden" disabled={reading} onclick={closeThread} />
{/snippet}

<!-- On a phone the page's header gives its room to the conversation: the card's own bar names the chat. The heading
     stays for screen readers and for the router, which moves focus to it. -->
<div class="max-lg:sr-only">
  <PageHeader
    kicker={destination.label}
    title={chatId === null ? "Dom" : title}
    subtitle={chatId === null
      ? "The same conversation as your Telegram DM. What you write here goes there too. Open any other chat from its title."
      : "Read along, one line a message. A note you add here only Dom sees, on his next turn in this chat."}
  />
</div>
<!-- Chat's tabs (this conversation, All chats) on a wide screen; on a phone the menu has them. -->
<div class="max-lg:hidden"><PageTabs {destination} {tab} /></div>

<!-- On a wide screen the header scrolls away and the card and the info fill the screen (PinnedWorkspace). -->
<PinnedWorkspace class="max-lg:flex max-lg:min-h-0 max-lg:flex-1 max-lg:flex-col" bodyClass="max-lg:flex max-lg:min-h-0 max-lg:flex-1 max-lg:flex-col">
  <div
    class={[
      reading && (fromSide ? "[&>[data-talk-card]:first-child:not(:only-child)]:hidden" : "[&>[data-talk-card]:nth-child(2)]:hidden"),
      "grid gap-6 max-lg:min-h-0 max-lg:flex-1 grid-rows-[minmax(0,1fr)] lg:h-full",
      reading ? "lg:grid-cols-1" : threadOpen ? "lg:grid-cols-[minmax(0,1fr)_minmax(22rem,28rem)]" : "lg:grid-cols-[minmax(0,1fr)_19rem]",
    ]}
  >
    <!-- On a phone a side thread takes the conversation's place; on a wide screen it sits beside it. -->
    {#if wide.current || !threadOpen}
      {#key `${chatId}:${tracing}`}
        <Conversation
          {chatId}
          {tracing}
          {turn}
          {title}
          first={!opened}
          header={bar}
          onstate={noteState}
          onsettled={loadList}
          onopenthread={(id) => openThread({ thread: id })}
          onstartthread={(msgId) => openThread({ side: msgId })}
        />
      {/key}
    {/if}
    {#if threadOpen}
      {#key `${chatId}:${thread}:${sideFrom}`}
        <Conversation
          {chatId}
          tracing={false}
          {title}
          header={threadBar}
          {thread}
          {sideFrom}
          onthread={threadMade}
          onsettled={loadList}
        />
      {/key}
    {:else if wide.current && !reading}
      <aside class="lg:min-h-0 lg:overflow-y-auto" aria-label="Chat info">
        <div class="rounded-xl border bg-surface p-4">{@render info()}</div>
      </aside>
    {/if}
  </div>
</PinnedWorkspace>
{/if}
</div>
{#if artifact !== null}
  <LookScope class="min-w-0 flex-1 max-lg:min-h-0 lg:h-[clamp(28rem,calc(100dvh-4.75rem),70rem)]">
    {#key artifact + ":" + params.get("version")}
      <LazyPage page={import("$lib/components/artifacts/Reader.svelte")} props={{
        id: artifact, version: Number(params.get("version")), chat: true,
        onversion: showArtifact, onclose: () => closeArtifact(), onreply: select ? closeArtifact : undefined,
      }} />
    {/key}
  </LookScope>
{/if}
</div>
