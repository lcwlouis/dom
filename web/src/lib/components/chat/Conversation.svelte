<script lang="ts">
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import CornerDownRight from "@lucide/svelte/icons/corner-down-right";
  import MessagesSquare from "@lucide/svelte/icons/messages-square";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import type { Snippet } from "svelte";
  import { onMount, tick, untrack } from "svelte";
  import { MediaQuery } from "svelte/reactivity";
  import { getJSON, type SideThread, type TalkData, type TalkMessage, type TraceSummary } from "$lib/api";
  import { route, visit } from "$lib/router.svelte";
  import { download, openArtifact, validId, validVersion, type Card } from "$lib/components/artifacts/artifacts";
  import FileText from "@lucide/svelte/icons/file-text";
  import MessageBubble from "$lib/components/MessageBubble.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import { pinScroll } from "$lib/components/kit/PinnedWorkspace.svelte";
  import TraceLoader from "$lib/components/trace/TraceLoader.svelte";
  import { Button } from "$lib/components/ui/button";
  import { useLookScope } from "$lib/look.svelte";
  import { cn } from "$lib/utils";
  import Composer from "./Composer.svelte";
  import { composerKey, drafts, recordedOutcome, scrolls, viewKey } from "./drafts";

  // One chat's conversation, the same as in Telegram: the owner's DM in full, any other approved chat one line a message
  // with who wrote it and the chat's notes (dom/web/api_talk.py). It polls /api/talk with a cursor, every second while
  // Dom is composing and every few seconds otherwise, and not at all while the tab is hidden. With Trace on, each
  // turn's full audit (dom/tracer.py) sits between the messages. The page mounts one per chat and Trace setting
  // (Chat.svelte keys it), so nothing from one chat's load can land in another's. With `thread` (or `sideFrom`, before
  // its first message) it is one side thread of the chat instead: the message it started from on top, then its own
  // messages; the main chat shows each side thread as a chip under the message it started from.
  let {
    chatId,
    tracing,
    turn = null,
    title,
    first = false,
    header,
    onstate,
    onsettled,
    thread = null,
    sideFrom = null,
    onopenthread,
    onstartthread,
    onthread,
    owner = undefined,
    takeEarly,
  }: {
    /** null: the owner's DM. */
    chatId: number | null;
    tracing: boolean;
    /** A turn a link asked for (`?turn=`): opened and scrolled to. */
    turn?: number | null;
    title: string;
    /** The page's first load: on a wide screen it scrolls to the conversation. */
    first?: boolean;
    /** The card's bar; a side thread's gets its title. */
    header: Snippet<[string]>;
    onstate?: (state: { full: boolean; traced: boolean; typing: boolean; failed: string }) => void;
    /** Dom finished a turn or a command here: what the panels show may have changed. */
    onsettled?: () => void;
    /** A side thread of this chat to show instead of the main chat. */
    thread?: number | null;
    /** A side thread about to start from this message of the DM (the first message sent makes it). */
    sideFrom?: number | null;
    /** The main chat: a chip opens its side thread, and a message's action starts one. */
    onopenthread?: (thread: number) => void;
    onstartthread?: (msgId: number) => void;
    /** A side thread's first message made it. */
    onthread?: (thread: number) => void;
    /** The new look: the signed-in owner (their DM's id), for the drafts' and scroll positions' keys. */
    owner?: number;
    /** The first page, if Chat already asked for it. */
    takeEarly?: (path: string) => Promise<TalkData> | undefined;
  } = $props();

  // The new look (Chat's workspace) pins a side thread's message above its log, keeps each view's scroll position and
  // the draft when the conversation can't load, and says only what a turn's trace recorded.
  const look = useLookScope();
  const fresh = $derived(look() === "new");

  const FAST_MS = 1000;
  const SLOW_MS = 4000;

  const asked = untrack(() => chatId);
  const opening = untrack(() => first);
  const traceOn = untrack(() => tracing);
  const inThread = untrack(() => thread);
  const startFrom = untrack(() => sideFrom);
  const sided = inThread !== null || startFrom !== null;
  const query =
    (asked === null ? "" : `chat=${asked}&`) +
    (inThread !== null ? `thread=${inThread}&` : startFrom !== null ? `side_from=${startFrom}&` : "");
  const idPrefix = sided ? "side" : "talk";
  const open = openArtifact();
  const reading = $derived(new URLSearchParams(route.search).has("artifact"));
  // Written to the draft book, not this instance: the composer that reads it may be a later mount.
  function selectRevision(card: Card) {
    const side = sided ? { thread: inThread, from: startFrom } : null;
    drafts.setRevision(composerKey(owner, asked, side, sided ? "side" : "message"), card);
    tick().then(() => document.getElementById(idPrefix + "-draft")?.focus());
  }
  // A source link belongs only to the specified thread. Polls continue from the page cursor.
  let source = $state(untrack(() => {
    const params = new URLSearchParams(route.search);
    const value = Number(params.get("message"));
    return asked === null && params.has("thread") === sided && Number.isSafeInteger(value) && value > 0 ? value : null;
  }));
  const me = untrack(() => owner);
  const place = me === undefined ? null : viewKey(me, asked ?? me, inThread, startFrom);
  let openTurn = $state<number | null>(untrack(() => turn));

  let messages = $state<TalkMessage[]>([]);
  let turns = $state<Map<number, TraceSummary>>(new Map());
  let hasMore = $state(false);
  let typing = $state(false);
  let full = $state(asked === null);
  let loaded = $state(false);
  let failed = $state("");
  // The main chat's side threads by the message each started from; on a thread's own page, that thread.
  let sideThreads = $state<SideThread[]>([]);
  let threadInfo = $state<(SideThread & { anchor: TalkMessage | null }) | null>(null);
  const threadsAt = $derived.by(() => {
    const at = new Map<number, SideThread[]>();
    for (const side of sideThreads) {
      if (side.anchor_msg_id === null || side.id === null) continue;
      at.set(side.anchor_msg_id, [...(at.get(side.anchor_msg_id) ?? []), side]);
    }
    return at;
  });

  let scroller = $state<HTMLElement | null>(null);
  const lastId = () => (messages.length ? messages[messages.length - 1].id : 0);
  // Traces have their own cursor: a long turn, or a slow writer, finishes after the messages it answered.
  const traceIndex = $derived.by(() => {
    let last = 0;
    const parts = new Map<number, number[]>();
    for (const part of turns.values()) {
      last = Math.max(last, part.id);
      if (part.turn_id === null) continue;
      const ids = parts.get(part.turn_id);
      if (ids) ids.push(part.id);
      else parts.set(part.turn_id, [part.id]);
    }
    for (const ids of parts.values()) ids.sort((a, b) => a - b);
    return { last, parts };
  });
  // Every request stops when the conversation goes away, so no poll outlives it.
  const abort = new AbortController();
  let disposed = false;

  function merge(rows: TalkMessage[], older = false) {
    const known = new Set(messages.map((row) => row.id));
    const fresh = rows.filter((row) => !known.has(row.id));
    if (!fresh.length) return 0;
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
  // The composer and message fonts can also change size after the first layout. Only
  // follow the bottom if we were pinned to it immediately before the size change.
  $effect(() => {
    const box = scroller;
    const list = loaded && box?.querySelector("ol");
    if (!box || !list || !settleUntil) return;
    let bottom = box.scrollHeight - box.clientHeight;
    const observer = new ResizeObserver(() => {
      const pinned = box.scrollTop >= bottom - 1;
      bottom = box.scrollHeight - box.clientHeight;
      if (pinned && openTurn === null && Date.now() < settleUntil) box.scrollTop = bottom;
    });
    observer.observe(box);
    observer.observe(list, { box: "border-box" });
    return () => observer.disconnect();
  });

  /** Where the owner is in this view, kept for coming back to it (the new look). */
  let above = $state(false);
  function mark() {
    above = (scroller?.scrollTop ?? 0) > 0;
    if (place !== null && loaded && scroller) scrolls.set(place, { top: scroller.scrollTop, bottom: nearBottom() });
  }
  const nearBottom = (within = 120) => !scroller || scroller.scrollHeight - scroller.scrollTop - scroller.clientHeight < within;
  async function toBottom() {
    await tick();
    scroller?.scrollTo({ top: scroller.scrollHeight });
  }

  let traced = true;
  let page = 0;
  let jumping = $state(false);
  let jumpFailed = $state(false);
  const load = () => loadPage(false);

  async function loadPage(latest: boolean): Promise<void> {
    if (disposed) return;
    // Pages, polls and older reads all belong to the same cursor generation.
    // An old poll completing after a jump cannot fill a gap out of order.
    const current = ++page;
    jumping = latest;
    jumpFailed = loadingOlder = false;
    olderFailed = "";
    try {
      const anchor = !latest && source ? "message=" + source + "&" : "";
      const signal = latest ? AbortSignal.any([abort.signal, AbortSignal.timeout(15000)]) : abort.signal;
      const path = `/api/talk?${query}${anchor}${traceOn ? "trace=1" : ""}`;
      const read = () => getJSON<TalkData>(path, signal);
      // An early read that failed is made again, as if there had been none.
      const data = await (takeEarly?.(path)?.catch(read) ?? read());
      if (disposed || current !== page) return;
      if (latest) {
        const url = new URL(location.href);
        if (Number(url.searchParams.get("message")) === source) {
          url.searchParams.delete("message");
          visit(url.href, { replace: true, state: history.state });
        }
        source = null;
        openTurn = null;
      }
      const wasTyping = typing;
      full = data.full;
      messages = [];
      merge(data.messages);
      turns = new Map();
      mergeTurns(data.turns);
      sideThreads = data.side_threads ?? [];
      threadInfo = data.thread ?? null;
      ({ has_more: hasMore, typing, traced } = data);
      failed = "";
      loaded = true;
      report(traced);
      if (latest && wasTyping && !typing) onsettled?.();
      settleUntil = Date.now() + 5000;
      // Coming back to a view the owner had scrolled up in (the new look) opens where they were.
      const mark = !latest && place !== null ? scrolls.get(place) : undefined;
      if (source !== null) {
        settleUntil = 0;
        await tick();
        scroller?.querySelector(`[data-message="${source}"]`)?.scrollIntoView({ block: "center" });
      } else if (mark && !mark.bottom && openTurn === null) {
        settleUntil = 0;
        await tick();
        if (scroller) scroller.scrollTop = mark.top;
      } else await toBottom();
      if (disposed || current !== page) return;
      if (openTurn !== null) document.getElementById(`turn-${openTurn}`)?.scrollIntoView({ block: "start" });
      // A wide screen opens on the conversation: the header scrolled just out of view, the card filling the screen
      // with its composer in reach. Scrolling up brings the header back (PinnedWorkspace).
      if (opening && wide.current && openTurn === null && !fresh) window.scrollTo({ top: document.documentElement.scrollHeight });
    } catch (error) {
      if (disposed || current !== page) return;
      if (latest) {
        checkAccess(error);
        jumpFailed = loaded;
        return;
      }
      if (source !== null && error instanceof Error && /^404\b/.test(error.message)) {
        source = null;
        return load();
      }
      failed = error instanceof Error ? error.message : "Unknown error";
      report(traced);
    } finally {
      if (current === page) jumping = false;
    }
  }

  function checkAccess(error: unknown) {
    if (disposed || !(error instanceof Error) || !/^(401|403|404)\b/.test(error.message)) return;
    loaded = false;
    failed = error.message;
    typing = false;
    report(traced);
  }

  async function recheck(requestId?: string): Promise<number | null> {
    if (startFrom === null || !requestId) {
      await poll();
      return null;
    }
    try {
      // This receipt belongs to the draft book even if the owner switched panes.
      const data = await getJSON<TalkData>(`/api/talk?${query}request_id=${requestId}`, AbortSignal.timeout(15000));
      return data.thread?.id ?? null;
    } catch (error) {
      checkAccess(error);
      return null;
    }
  }

  async function poll() {
    if (disposed || !loaded || jumping || document.visibilityState !== "visible") return;
    const current = page;
    try {
      const stick = nearBottom();
      const data = await getJSON<TalkData>(`/api/talk?${query}after=${lastId()}${traceOn ? `&trace=1&trace_after=${traceIndex.last}` : ""}`, abort.signal);
      if (disposed || !loaded || current !== page) return;
      const wasTyping = typing;
      const added = merge(data.messages);
      mergeTurns(data.turns);
      if (data.side_threads && !sameThreads(sideThreads, data.side_threads)) sideThreads = data.side_threads;
      if (data.thread) threadInfo = data.thread;
      typing = data.typing;
      if (wasTyping !== typing) report(traced);
      if (wasTyping && !typing) onsettled?.();
      if ((added || data.turns?.length) && stick) await toBottom();
    } catch (error) {
      if (current === page) checkAccess(error); // Transient failures leave the next poll enabled.
    }
  }

  function sameThreads(a: SideThread[], b: SideThread[]) {
    return a.length === b.length && a.every((t, i) => {
      const next = b[i];
      return t.id === next.id && t.kind === next.kind && t.title === next.title && t.summary === next.summary
        && t.messages === next.messages && t.last_at === next.last_at && t.anchor_msg_id === next.anchor_msg_id;
    });
  }

  let loadingOlder = $state(false);
  let olderFailed = $state("");

  async function older() {
    const oldest = messages[0]?.id;
    if (!oldest || loadingOlder || jumping) return;
    const current = page;
    loadingOlder = true;
    olderFailed = "";
    try {
      const height = scroller?.scrollHeight ?? 0;
      const data = await getJSON<TalkData>(`/api/talk?${query}before=${oldest}${traceOn ? "&trace=1" : ""}`, abort.signal);
      if (disposed || !loaded || current !== page) return;
      merge(data.messages, true);
      mergeTurns(data.turns);
      hasMore = data.has_more;
      await tick();
      if (scroller) scroller.scrollTop += scroller.scrollHeight - height;
    } catch (error) {
      if (abort.signal.aborted || current !== page) return;
      checkAccess(error);
      olderFailed = error instanceof Error ? error.message : "Unknown error";
    } finally {
      if (current === page) loadingOlder = false;
    }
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
      mark();
      disposed = true;
      abort.abort();
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  });

  /** After the composer sent: Dom is on it (the DM) or the note is in (another chat). */
  async function sent(command = false) {
    if (full) typing = true;
    if (source !== null || jumping) return loadPage(true);
    await poll();
    // A DM (including commands) reports completion on the typing-to-idle transition.
    if (command && !full && !typing) onsettled?.();
    await toBottom();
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
    return list.sort((a, b) => a.at < b.at ? -1 : a.at > b.at ? 1 : a.kind === b.kind ? 0 : a.kind === "message" ? -1 : 1);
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
      setTimeout(() => (composing = [`${idPrefix}-draft`, `${idPrefix}-note`].includes(document.activeElement?.id ?? "")));
    };
    window.addEventListener("pointerup", done);
    window.addEventListener("pointercancel", done);
  }
  async function startComposing() {
    composing = true;
    if (wide.current) return;
    await tick();
    fit();
    await toBottom();
  }
  $effect(() => {
    const view = window.visualViewport;
    const style = document.documentElement.style;
    const measure = async () => {
      if (view && Math.abs(view.scale - 1) > 0.01) return; // a pinch zoom shrinks it too: follow the keyboard, not that
      visible = view?.height ?? window.innerHeight;
      if (!sided) style.setProperty("--visible-height", `${visible}px`);
      if (!sided) style.setProperty("--visible-top", `${view?.offsetTop ?? 0}px`);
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
      if (!sided) style.removeProperty("--visible-height");
      if (!sided) style.removeProperty("--visible-top");
    };
  });

  const dateLabel = new Intl.DateTimeFormat(undefined, { weekday: "long", day: "numeric", month: "long" });
  const timeLabel = new Intl.DateTimeFormat(undefined, { hour: "2-digit", minute: "2-digit" });
  function formatted(label: Intl.DateTimeFormat, iso: string) {
    const value = Date.parse(iso);
    return Number.isFinite(value) ? label.format(value) : "";
  }
  const day = (iso: string) => formatted(dateLabel, iso);
  const time = (iso: string) => formatted(timeLabel, iso);
  const newDay = (index: number) => index === 0 || new Date(items[index].at).toDateString() !== new Date(items[index - 1].at).toDateString();
  const short = (text: string) => (text.length > 40 ? `${text.slice(0, 39).trimEnd()}…` : text);
  const count = (side: SideThread) => `${side.messages} ${side.messages === 1 ? "message" : "messages"}`;

  // The new look keeps the composer, and the draft in it, when the conversation can't be read, and says why nothing
  // can be sent: the thread's message is gone, Dom left the chat or lost access to it, or the read failed.
  const gone = $derived(!loaded && failed.startsWith("404"));
  const blocked = $derived.by(() => {
    if (!fresh || loaded || !failed) return "";
    if (/^(401|403)\b/.test(failed)) return "Access to this conversation was lost, so nothing can be sent here. Your draft is kept.";
    if (gone && sided) return "The message this side thread started from is gone, so nothing can be sent here. Your draft is kept.";
    if (gone) return "Dom isn't in this chat now, so nothing can be sent here. Your draft is kept.";
    return "The conversation didn't load, so nothing can be sent yet. Your draft is kept.";
  });
</script>

{#snippet anchorBlock(pinned: boolean)}
  <!-- What the side thread is about: the message it started from, and where Dom says it stands. -->
  <figure
    data-thread-anchor={pinned ? "" : undefined}
    class={pinned
      ? "mx-3 mt-3 grid max-h-[40%] shrink-0 gap-2 overflow-y-auto rounded-2xl bg-raised p-4 sm:mx-4"
      : "mb-4 grid gap-2 rounded-xl border border-dashed bg-canvas/60 p-3"}
  >
    <figcaption class="kicker flex items-center gap-1.5"><CornerDownRight class="size-3.5" aria-hidden="true" />Started from</figcaption>
    {#if threadInfo?.anchor}
      {@const anchor = threadInfo.anchor}
      {#if pinned && anchor.text && !anchor.media}
        <blockquote class="m-0 font-[Georgia,serif] text-title leading-snug break-words">{anchor.text}</blockquote>
        <p class="text-caption text-muted-foreground">{full ? (anchor.mine ? "Dom" : "You") : anchor.who} · <time datetime={anchor.at}>{time(anchor.at)}</time></p>
      {:else}
        <MessageBubble message={anchor} time={time(anchor.at)} named={!full} />
      {/if}
    {:else if pinned && gone}
      <p class="text-meta text-muted-foreground">That message is gone: it was deleted, or it isn't in this chat any more.</p>
    {:else}
      <p class="text-meta text-muted-foreground">{threadInfo?.kind === "topic" ? "A topic opened in Telegram." : "That message is gone."}</p>
    {/if}
    {#if threadInfo?.summary}<p class="text-meta text-muted-foreground"><span class="font-medium text-foreground">Where it stands:</span> {threadInfo.summary}</p>{/if}
  </figure>
{/snippet}

<!-- On a phone the card fills the screen below the shell's slim bar, and the whole visible height above the keyboard
     while writing, so the composer sits on the keyboard and the conversation above it. -->
<div
  bind:this={card}
  style:height={fresh ? undefined : cardHeight}
  data-talk-card
  class={fresh ? "relative flex h-full min-h-0 min-w-0 flex-col overflow-hidden" : "relative flex min-w-0 flex-col overflow-hidden rounded-xl border bg-surface lg:h-full"}
>
  <!-- The card's own bar: which chat (the switcher), Trace and Chat info. It is the page's bar once pinned. -->
  <div class={fresh ? "mx-3 flex min-h-[4.25rem] shrink-0 items-center gap-1 border-b sm:mx-4" : "flex min-h-14 items-center gap-2 border-b px-2 py-1.5 sm:px-3"}>
    {@render header(threadInfo?.title ?? "")}
  </div>
  {#if fresh && sided && (loaded || gone)}
    <!-- The new look pins it above the thread's log, so it stays in view however far the log scrolls. -->
    {@render anchorBlock(true)}
  {/if}
  <!-- Positioned, so what is placed inside it (screen-reader text) scrolls with it and never stretches the page. -->
  <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
  <div
    bind:this={scroller}
    onloadcapture={settle}
    onloadedmetadatacapture={settle}
    onscroll={mark}
    tabindex="0"
    role="log"
    style:mask-image={fresh && above ? "linear-gradient(transparent, black 10px)" : undefined}
    aria-label={sided ? `Side thread${threadInfo ? `: ${threadInfo.title}` : ""}` : full ? "Conversation with Dom" : `Conversation in ${title}`}
    aria-live="polite"
    class={cn("relative min-h-0 flex-1 overflow-y-auto px-3 max-lg:overscroll-contain py-4 sm:px-5", !fresh && pinScroll)}
  >
    {#if !loaded && failed && fresh && gone}
      <StatusNote
        tone="error"
        title={sided ? "This side thread can't be opened" : "Dom can't open this chat now"}
        detail={sided ? "The message it started from is gone. What you wrote is kept below." : "Dom isn't in that chat now, or lost access to it. All chats lists the ones he can't reach."}
      />
    {:else if !loaded && failed}
      <StatusNote
        tone="error"
        title="Couldn't load the conversation"
        detail={failed.startsWith("404") ? "Dom isn't in that chat now. All chats lists the ones he can't reach." : `Dom's dashboard answered: ${failed}.`}
      >
        <Button variant="outline" onclick={load}>Try again</Button>
      </StatusNote>
    {:else if !loaded}
      <p class="sr-only" role="status">Loading the conversation…</p>
      <div class="grid gap-3" aria-hidden="true" data-skeleton>
        {#each [0, 1, 2] as index (index)}<div class="skeleton h-12 w-2/3 rounded-2xl {index % 2 ? 'ml-auto' : ''}"></div>{/each}
      </div>
    {:else}
      {#if hasMore}
        <div class="mb-4 grid justify-items-center gap-1 text-center">
          <Button variant="outline" size="sm" disabled={loadingOlder} onclick={older}>{olderFailed ? "Try loading earlier messages again" : "Load earlier messages"}</Button>
          {#if olderFailed}<p role="alert" class="text-meta text-muted-foreground">Couldn't load earlier messages: {olderFailed}.</p>{/if}
        </div>
      {/if}
      {#if sided && !fresh}
        {@render anchorBlock(false)}
      {/if}
      {#if !items.length}
        <StatusNote
          title={sided ? "A side thread" : "Nothing here yet"}
          detail={sided
            ? full
              ? "Write here to talk about this message without derailing your chat. Dom keeps the main chat in mind, and the main chat keeps one line on where this ends up."
              : "No messages in this side thread yet."
            : full
              ? "Say hi: Dom answers here and in Telegram."
              : "No messages in this chat yet."}
        />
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
            {@const sides = message.msg_id !== null ? (threadsAt.get(message.msg_id) ?? []) : []}
            <li data-message={message.id} class={cn("group/message", message.id === source && "rounded-xl ring-2 ring-signal/60")}>
              {#snippet start()}
                <IconButton
                  label={`Start a side thread from “${short(message.text)}”`}
                  icon={MessagesSquare}
                  class="shrink-0 opacity-0 group-hover/message:opacity-100 focus-visible:opacity-100 pointer-coarse:opacity-40"
                  onclick={() => onstartthread?.(message.msg_id!)}
                />
              {/snippet}
              <MessageBubble
                {message}
                time={time(message.at)}
                named={!full}
                turn={message.turn ?? null}
                action={full && !reading && !sided && onstartthread && message.msg_id !== null && message.msg_id > 0 ? start : undefined}
              />
              {#if full && asked === null && !message.mine && message.artifact && validId(message.artifact.id) && validVersion(message.artifact.version)}
                {@const card = message.artifact}
                <div class="mt-1 ml-auto grid max-w-80 gap-2 rounded-xl border bg-raised p-3">
                  <p class="flex items-start gap-2 text-meta font-semibold"><FileText class="size-4 shrink-0 text-signal" aria-hidden="true" />
                    <span class="min-w-0 flex-1 [overflow-wrap:anywhere]">{card.title}</span>
                    <span class="font-mono text-caption text-muted-foreground">v{card.version}</span>
                  </p>
                  <div class="flex flex-wrap gap-2">
                    <Button size="sm" variant="secondary" aria-label={`Open ${card.title} v${card.version}`}
                      disabled={reading} onclick={event => open(card, event.currentTarget, sided, selectRevision)}>Open</Button>
                    <Button size="sm" variant="outline" href={download(card)}>Download</Button>
                  </div>
                </div>
              {/if}
              {#each sides as side (side.id)}
                <div class={cn("mt-1 flex", message.mine ? "justify-start" : "justify-end")}>
                  <button
                    type="button"
                    class="flex max-w-[min(85%,36rem)] min-w-0 items-start gap-1.5 rounded-lg border bg-canvas/60 px-2.5 py-1.5 text-left text-meta outline-none hover:bg-raised focus-visible:ring-3 focus-visible:ring-ring/50"
                    disabled={reading} onclick={() => onopenthread?.(side.id!)}
                  >
                    <CornerDownRight class="mt-0.5 size-3.5 shrink-0 text-signal" aria-hidden="true" />
                    <span class="min-w-0">
                      <!-- Under one message several threads go by their names; one goes by its kind, named for a screen reader. -->
                      <span class="font-medium">{sides.length > 1 ? side.title : "Side thread"}</span>
                      <span class="text-muted-foreground"> · {count(side)}</span>
                      {#if sides.length === 1}<span class="sr-only">: {side.title}</span>{/if}
                      {#if side.summary}<span class="block truncate text-caption text-muted-foreground">{side.summary}</span>{/if}
                    </span>
                  </button>
                </div>
              {/each}
            </li>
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
                  <!-- The new look says only what the trace recorded: no outcome recorded is not "stayed quiet". -->
                  <span class="text-muted-foreground">{fresh ? recordedOutcome(part.outcome) : part.outcome || "Stayed quiet"} · {time(part.at)}</span>
                </summary>
                <div class="border-t px-3 py-3">
                  {#if part.kind === "turn" && part.turn_id !== null}
                    <!-- Keyed on the turn's parts, so work after the turn that arrives later loads in. -->
                    {#key traceIndex.parts.get(part.turn_id)?.join(",")}<TraceLoader turnId={part.turn_id} />{/key}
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

  {#if loaded && source !== null && (source !== lastId() || jumpFailed)}
    <div class="flex shrink-0 flex-wrap items-center justify-center gap-1 px-2 py-1">
      {#if jumpFailed}<span class="text-caption text-coral" role="alert">Couldn’t load the latest messages.</span>{/if}
      <Button size="sm" variant="secondary" onclick={() => loadPage(true)} disabled={jumping}><ChevronDown />Jump to latest</Button>
    </div>
  {/if}
  {#if !sided || full}
    <Composer
      {full}
      chatId={asked}
      {title}
      ready={loaded}
      {composing}
      onfocus={startComposing}
      onblur={stopComposing}
      {sent}
      {idPrefix}
      side={sided ? { thread: inThread, from: startFrom } : null}
      {onthread}
      owner={me}
      {blocked}
      {recheck}
    />
  {:else}
    <p class="border-t p-3 text-center text-caption text-muted-foreground">Read only: this side thread is in Telegram.</p>
  {/if}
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
