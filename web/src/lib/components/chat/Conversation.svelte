<script lang="ts">
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import type { Snippet } from "svelte";
  import { onMount, tick, untrack } from "svelte";
  import { MediaQuery } from "svelte/reactivity";
  import { getJSON, type TalkData, type TalkMessage, type TraceSummary } from "$lib/api";
  import MessageBubble from "$lib/components/MessageBubble.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { pinScroll } from "$lib/components/kit/PinnedWorkspace.svelte";
  import TraceLoader from "$lib/components/trace/TraceLoader.svelte";
  import { Button } from "$lib/components/ui/button";
  import { cn } from "$lib/utils";
  import Composer from "./Composer.svelte";

  // One chat's conversation, the same as in Telegram: the owner's DM in full, any other approved chat one line a message
  // with who wrote it and the chat's notes (dom/web/api_talk.py). It polls /api/talk with a cursor, every second while
  // Dom is composing and every few seconds otherwise, and not at all while the tab is hidden. With Trace on, each
  // turn's full audit (dom/tracer.py) sits between the messages. The page mounts one per chat and Trace setting
  // (Chat.svelte keys it), so nothing from one chat's load can land in another's.
  let {
    chatId,
    tracing,
    turn = null,
    title,
    first = false,
    header,
    onstate,
    onsettled,
  }: {
    /** null: the owner's DM. */
    chatId: number | null;
    tracing: boolean;
    /** A turn a link asked for (`?turn=`): opened and scrolled to. */
    turn?: number | null;
    title: string;
    /** The page's first load: on a wide screen it scrolls to the conversation. */
    first?: boolean;
    header: Snippet;
    onstate?: (state: { full: boolean; traced: boolean; typing: boolean; failed: string }) => void;
    /** Dom finished a turn or a command here: what the panels show may have changed. */
    onsettled?: () => void;
  } = $props();

  const FAST_MS = 1000;
  const SLOW_MS = 4000;

  const asked = untrack(() => chatId);
  const opening = untrack(() => first);
  const traceOn = untrack(() => tracing);
  const query = asked === null ? "" : `chat=${asked}&`;
  let openTurn = $state<number | null>(untrack(() => turn));

  let messages = $state<TalkMessage[]>([]);
  let turns = $state<Map<number, TraceSummary>>(new Map());
  let hasMore = $state(false);
  let typing = $state(false);
  let full = $state(asked === null);
  let loaded = $state(false);
  let failed = $state("");

  let scroller = $state<HTMLElement | null>(null);
  const lastId = () => (messages.length ? messages[messages.length - 1].id : 0);
  // Traces have their own cursor: a long turn, or a slow writer, finishes after the messages it answered.
  const lastTrace = () => Math.max(0, ...turns.keys());
  // The ids of every stored part of one turn (the turn, then its after parts as they arrive).
  const partsOf = (turnId: number) =>
    [...turns.values()].filter((part) => part.turn_id === turnId).map((part) => part.id).sort((a, b) => a - b).join(",");
  // Every request stops when the conversation goes away, so no poll outlives it.
  const abort = new AbortController();
  let disposed = false;

  function merge(rows: TalkMessage[], older = false) {
    const known = new Set(messages.map((row) => row.id));
    const fresh = rows.filter((row) => !known.has(row.id));
    messages = older ? [...fresh, ...messages] : [...messages, ...fresh];
    return fresh.length;
  }
  function mergeTurns(rows: TraceSummary[] | undefined) {
    if (!rows?.length) return;
    const next = new Map(turns);
    for (const row of rows) next.set(row.id, row);
    turns = next;
  }
  function report(traced = true) {
    onstate?.({ full, traced, typing, failed });
  }

  // Photos and videos load after the first scroll to the bottom and push it up: for a few seconds after a load, each
  // one that arrives scrolls back down (unless a turn was asked for, or the owner scrolled away).
  let settleUntil = 0;
  function settle() {
    if (Date.now() < settleUntil && openTurn === null && nearBottom(400)) scroller?.scrollTo({ top: scroller.scrollHeight });
  }
  const nearBottom = (within = 120) => !scroller || scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < within;
  async function toBottom(force = false) {
    if (!force && !nearBottom()) return;
    await tick();
    scroller?.scrollTo({ top: scroller.scrollHeight });
  }

  let traced = true;
  async function load() {
    try {
      const data = await getJSON<TalkData>(`/api/talk?${query}${traceOn ? "trace=1" : ""}`, abort.signal);
      full = data.full;
      messages = [];
      merge(data.messages);
      turns = new Map();
      mergeTurns(data.turns);
      ({ has_more: hasMore, typing, traced } = data);
      failed = "";
      loaded = true;
      report(traced);
      settleUntil = Date.now() + 5000;
      await toBottom(true);
      if (openTurn !== null) document.getElementById(`turn-${openTurn}`)?.scrollIntoView({ block: "start" });
      // A wide screen opens on the conversation: the header scrolled just out of view, the card filling the screen
      // with its composer in reach. Scrolling up brings the header back (PinnedWorkspace).
      if (opening && wide.current && openTurn === null) window.scrollTo({ top: document.documentElement.scrollHeight });
    } catch (error) {
      if (disposed) return;
      failed = error instanceof Error ? error.message : "Unknown error";
      report(traced);
    }
  }

  async function poll() {
    if (disposed || !loaded || document.visibilityState !== "visible") return;
    try {
      const stick = nearBottom();
      const data = await getJSON<TalkData>(`/api/talk?${query}after=${lastId()}${traceOn ? `&trace=1&trace_after=${lastTrace()}` : ""}`, abort.signal);
      const wasTyping = typing;
      const added = merge(data.messages);
      mergeTurns(data.turns);
      typing = data.typing;
      if (wasTyping !== typing) report(traced);
      if (wasTyping && !typing) onsettled?.();
      if ((added || data.turns?.length) && stick) await toBottom(true);
    } catch {
      // a missed poll is retried on the next one; the conversation keeps what it has
    }
  }

  async function older() {
    const oldest = messages[0]?.id;
    if (!oldest) return;
    const height = scroller?.scrollHeight ?? 0;
    const data = await getJSON<TalkData>(`/api/talk?${query}before=${oldest}${traceOn ? "&trace=1" : ""}`, abort.signal);
    merge(data.messages, true);
    mergeTurns(data.turns);
    hasMore = data.has_more;
    await tick();
    if (scroller) scroller.scrollTop += scroller.scrollHeight - height;
  }

  onMount(() => {
    load();
    let timer: ReturnType<typeof setTimeout>;
    const loop = async () => {
      await poll();
      if (!disposed) timer = setTimeout(loop, typing ? FAST_MS : SLOW_MS);
    };
    timer = setTimeout(loop, SLOW_MS);
    const onVisible = () => document.visibilityState === "visible" && poll();
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      disposed = true;
      abort.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  });

  /** After the composer sent: Dom is on it (the DM) or the note is in (another chat). */
  async function sent(command = false) {
    if (full) typing = true;
    await poll();
    if (command && !typing) onsettled?.();
    await toBottom(true);
  }

  // The conversation and, with Trace on, each turn placed where it started: after the messages it answered and
  // before the bubbles it sent. Work after a turn sits inside that turn's audit; background work stands alone.
  type Item =
    | { kind: "message"; at: string; key: string; message: TalkMessage }
    | { kind: "turn"; at: string; key: string; turn: TraceSummary };
  const items = $derived.by<Item[]>(() => {
    const list: Item[] = messages.map((message) => ({ kind: "message", at: message.at, key: `m${message.id}`, message }));
    if (traceOn) {
      const oldest = messages[0]?.at ?? "";
      for (const part of turns.values()) {
        if (part.kind === "after" || part.at < oldest) continue;
        list.push({ kind: "turn", at: part.at, key: `t${part.id}`, turn: part });
      }
    }
    return list.sort((a, b) => (a.at < b.at ? -1 : a.at > b.at ? 1 : a.kind === "message" ? -1 : 1));
  });

  // Phone: the shell is the visible screen (App.svelte), kept here on the visual viewport, which shrinks while the
  // keyboard is up and, on iOS, pans under it. At rest the card fills what is left below the header; while writing it
  // is the whole visible height and the shell scrolls so its bottom (the composer) sits on the keyboard. A wide screen
  // sizes the card with CSS.
  const wide = new MediaQuery("(min-width: 1024px)");
  let card = $state<HTMLElement | null>(null);
  let composing = $state(false);
  let visible = $state(0);
  const cardHeight = $derived(!wide.current && composing && visible ? `${Math.round(visible - 8)}px` : undefined);
  function fit() {
    if (card && !wide.current) card.scrollIntoView({ block: "end", behavior: "instant" });
  }
  // A tap elsewhere blurs the draft on its way down: the card keeps its size until the tap is over, so what was tapped
  // (Trace, Chat info) doesn't move out from under it.
  let pressing = false;
  function stopComposing() {
    if (!pressing) {
      composing = false;
      return;
    }
    const done = () => {
      window.removeEventListener("pointerup", done);
      window.removeEventListener("pointercancel", done);
      setTimeout(() => (composing = ["talk-draft", "talk-note"].includes(document.activeElement?.id ?? "")));
    };
    window.addEventListener("pointerup", done);
    window.addEventListener("pointercancel", done);
  }
  async function startComposing() {
    composing = true;
    if (wide.current) return;
    await tick();
    fit();
    await toBottom(true);
  }
  $effect(() => {
    const view = window.visualViewport;
    const style = document.documentElement.style;
    const measure = async () => {
      if (view && Math.abs(view.scale - 1) > 0.01) return; // a pinch zoom shrinks it too: follow the keyboard, not that
      visible = view?.height ?? window.innerHeight;
      style.setProperty("--visible-height", `${visible}px`);
      style.setProperty("--visible-top", `${view?.offsetTop ?? 0}px`);
      if (composing) {
        await tick();
        fit();
      }
    };
    const press = (event: PointerEvent) => (pressing = event.type === "pointerdown");
    untrack(measure);
    window.addEventListener("pointerdown", press, true);
    window.addEventListener("pointerup", press, true);
    window.addEventListener("pointercancel", press, true);
    view?.addEventListener("resize", measure);
    view?.addEventListener("scroll", measure);
    window.addEventListener("resize", measure);
    return () => {
      view?.removeEventListener("resize", measure);
      view?.removeEventListener("scroll", measure);
      window.removeEventListener("resize", measure);
      window.removeEventListener("pointerdown", press, true);
      window.removeEventListener("pointerup", press, true);
      window.removeEventListener("pointercancel", press, true);
      style.removeProperty("--visible-height");
      style.removeProperty("--visible-top");
    };
  });

  const day = (iso: string) => new Date(iso).toLocaleDateString(undefined, { weekday: "long", day: "numeric", month: "long" });
  const time = (iso: string) => new Date(iso).toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
  const newDay = (index: number) => index === 0 || day(items[index].at) !== day(items[index - 1].at);
</script>

<!-- On a phone the card fills the screen below the shell's slim bar, and the whole visible height above the keyboard
     while writing, so the composer sits on the keyboard and the conversation above it. -->
<div bind:this={card} style:height={cardHeight} data-talk-card class="relative flex min-w-0 flex-col overflow-hidden rounded-xl border bg-surface lg:h-full">
  <!-- The card's own bar: which chat (the switcher), Trace and Chat info. It is the page's bar once pinned. -->
  <div class="flex min-h-14 items-center gap-2 border-b px-2 py-1.5 sm:px-3">{@render header()}</div>
  <!-- Positioned, so what is placed inside it (screen-reader text) scrolls with it and never stretches the page. -->
  <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
  <div
    bind:this={scroller}
    onloadcapture={settle}
    onloadedmetadatacapture={settle}
    tabindex="0"
    role="log"
    aria-label={full ? "Conversation with Dom" : `Conversation in ${title}`}
    aria-live="polite"
    class={cn("relative min-h-0 flex-1 overflow-y-auto px-3 max-lg:overscroll-contain py-4 sm:px-5", pinScroll)}
  >
    {#if !loaded && failed}
      <StatusNote
        tone="error"
        title="Couldn't load the conversation"
        detail={failed.startsWith("404") ? "Dom isn't in that chat now. All chats lists the ones he can't reach." : `Dom's dashboard answered: ${failed}.`}
      >
        <Button variant="outline" onclick={load}>Try again</Button>
      </StatusNote>
    {:else if !loaded}
      <div class="grid gap-3" aria-hidden="true">
        {#each [0, 1, 2] as index (index)}<div class="h-12 w-2/3 animate-pulse rounded-2xl bg-raised {index % 2 ? 'ml-auto' : ''}"></div>{/each}
      </div>
    {:else}
      {#if hasMore}
        <div class="mb-4 text-center"><Button variant="outline" size="sm" onclick={older}>Load earlier messages</Button></div>
      {/if}
      {#if !items.length}
        <StatusNote title="Nothing here yet" detail={full ? "Say hi: Dom answers here and in Telegram." : "No messages in this chat yet."} />
      {/if}
      <ol class="grid grid-cols-[minmax(0,1fr)] gap-1.5" aria-label="Messages and turns">
        {#each items as item, index (item.key)}
          {#if newDay(index)}
            <li class="my-3 text-center text-caption text-muted-foreground" aria-hidden="true">{day(item.at)}</li>
          {/if}
          {#if item.kind === "message" && item.message.kind === "event"}
            <!-- A note in the chat's history: what Dom reads there besides the messages. -->
            <li class="my-1.5 flex justify-center">
              <p class="flex max-w-[min(90%,36rem)] items-start gap-2 rounded-xl border border-dashed bg-canvas/60 px-3 py-2 text-meta text-muted-foreground">
                <NotebookPen class="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
                <span class="min-w-0 break-words"><span class="sr-only">Note for Dom: </span>{item.message.text}</span>
                <time datetime={item.message.at} class="shrink-0 text-caption">{time(item.message.at)}</time>
              </p>
            </li>
          {:else if item.kind === "message"}
            {@const message = item.message}
            <li><MessageBubble {message} time={time(message.at)} named={!full} turn={message.turn ?? null} /></li>
          {:else}
            {@const part = item.turn}
            <li id={`turn-${part.turn_id ?? part.id}`} class="my-1.5 min-w-0">
              <details
                class="group/turn rounded-xl border border-dashed bg-canvas/60"
                open={openTurn !== null && openTurn === part.turn_id}
                ontoggle={(event) => {
                  if ((event.currentTarget as HTMLDetailsElement).open && part.turn_id !== null) openTurn = part.turn_id;
                }}
              >
                <summary class="flex min-h-10 cursor-pointer list-none flex-wrap items-center gap-x-2 rounded-xl px-3 text-meta outline-none focus-visible:ring-3 focus-visible:ring-ring/50">
                  <ChevronDown class="size-3.5 shrink-0 text-muted-foreground transition-transform duration-(--motion-quick) group-open/turn:rotate-180" aria-hidden="true" />
                  <span class="font-medium">{part.kind === "turn" ? "Turn" : part.label}</span>
                  <span class="text-muted-foreground">{part.outcome || "Stayed quiet"} · {time(part.at)}</span>
                </summary>
                <div class="border-t px-3 py-3">
                  {#if part.kind === "turn" && part.turn_id !== null}
                    <!-- Keyed on the turn's parts, so work after the turn that arrives later loads in. -->
                    {#key partsOf(part.turn_id)}<TraceLoader turnId={part.turn_id} />{/key}
                  {:else}
                    <TraceLoader partId={part.id} />
                  {/if}
                </div>
              </details>
            </li>
          {/if}
        {/each}
        {#if typing}
          <li class="flex justify-start" aria-label="Dom is typing">
            <div class="flex items-center gap-1 rounded-2xl rounded-bl-md bg-raised px-3.5 py-3" aria-hidden="true">
              <span class="typing-dot"></span><span class="typing-dot"></span><span class="typing-dot"></span>
            </div>
          </li>
        {/if}
      </ol>
    {/if}
  </div>

  <Composer {full} chatId={asked} {title} ready={loaded} {composing} onfocus={startComposing} onblur={stopComposing} {sent} />
</div>

<style>
  .typing-dot {
    width: 0.4rem;
    height: 0.4rem;
    border-radius: 9999px;
    background: var(--color-muted-foreground);
    animation: typing 1.2s infinite ease-in-out;
  }
  .typing-dot:nth-child(2) {
    animation-delay: 0.15s;
  }
  .typing-dot:nth-child(3) {
    animation-delay: 0.3s;
  }
  @keyframes typing {
    0%,
    80%,
    100% {
      opacity: 0.3;
    }
    40% {
      opacity: 1;
    }
  }
  @media (prefers-reduced-motion: reduce) {
    .typing-dot {
      animation: none;
      opacity: 0.6;
    }
  }
</style>
