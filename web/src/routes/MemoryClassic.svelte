<script lang="ts">
  import PageAction from "$lib/components/kit/PageAction.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import CodeEditor from "$lib/components/code/CodeEditor.svelte";
  import ArrowLeft from "@lucide/svelte/icons/arrow-left";
  import Archive from "@lucide/svelte/icons/archive";
  import Bell from "@lucide/svelte/icons/bell";
  import Bot from "@lucide/svelte/icons/bot";
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import Pin from "@lucide/svelte/icons/pin";
  import Trash from "@lucide/svelte/icons/trash-2";
  import UserRound from "@lucide/svelte/icons/user-round";
  import Download from "@lucide/svelte/icons/download";
  import FileText from "@lucide/svelte/icons/file-text";
  import Lock from "@lucide/svelte/icons/lock";
  import Search from "@lucide/svelte/icons/search";
  import Sparkles from "@lucide/svelte/icons/sparkles";
  import Eye from "@lucide/svelte/icons/eye";
  import PenLine from "@lucide/svelte/icons/pen-line";
  import Upload from "@lucide/svelte/icons/upload";
  import X from "@lucide/svelte/icons/x";
  import Hourglass from "@lucide/svelte/icons/hourglass";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import { onMount, tick, untrack } from "svelte";
  import { getJSON, send, ApiError, type ApproveAllResult, type CoreMemories, type CoreMemory, type MemoryFile, type MemoryHealth, type MemoryIndex, type MemoryWaiting } from "$lib/api";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import PinnedWorkspace, { pinScroll } from "$lib/components/kit/PinnedWorkspace.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { setMemoryTags, stripTags, visibleLength } from "$lib/memory-tags";
  import DiffLines from "$lib/components/memory/DiffLines.svelte";
  import ImportSheet from "$lib/components/memory/ImportSheet.svelte";
  import NameChange from "$lib/components/memory/NameChange.svelte";
  import MemoryHealthLine from "$lib/components/memory/MemoryHealth.svelte";
  import ScrollRegion from "$lib/components/kit/ScrollRegion.svelte";
  import ApproveResults from "$lib/components/waiting/ApproveResults.svelte";
  import EditGroup from "$lib/components/waiting/EditGroup.svelte";
  import ImportReview from "$lib/components/waiting/ImportReview.svelte";
  import ReminderDetail from "$lib/components/waiting/ReminderDetail.svelte";
  import ReviewItem from "$lib/components/waiting/ReviewItem.svelte";
  import { approveAllMessage, approveInBatches, groupByNote, memoryReviewCount, outcomes, problems, type Outcome } from "$lib/components/waiting/review";
  import { LINKED, linkedId, reveal as revealItem } from "$lib/deep-link";
  import GoneNote from "$lib/components/kit/GoneNote.svelte";
  import SectionHeading from "$lib/components/kit/SectionHeading.svelte";
  import { shell } from "$lib/shell.svelte";
  import SoulChat, { type SoulFile, type SoulTurn } from "$lib/components/memory/SoulChat.svelte";
  import { navigate, route } from "$lib/router.svelte";
  import Markdown from "$lib/components/markdown/Markdown.svelte";
  import * as Tabs from "$lib/components/ui/tabs";
  import { look } from "$lib/look.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Label } from "$lib/components/ui/label";
  import type { Destination, Tab } from "$lib/nav";
  import type { ReviewKind } from "$lib/components/waiting/review";
  import { cn } from "$lib/utils";
  import { toast } from "$lib/toast.svelte";

  // `embedded`: only the review queue, inside layered memory's Inbox (owner decision A), with no header or tabs of its
  // own; `only` shows one kind of it (the Inbox's filter pills), and `onqueue` tells the Inbox how many of each wait.
  let {
    destination,
    tab,
    embedded = false,
    showEmpty,
    only = null,
    onqueue,
  }: {
    destination: Destination;
    tab?: Tab;
    embedded?: boolean;
    /** Show the empty-queue StatusNote even when `embedded` hides the header and tabs (New Look's standalone Review tab). */
    showEmpty?: boolean;
    only?: ReviewKind | null;
    onqueue?: (counts: Record<ReviewKind, number>) => void;
  } = $props();
  // Memory's two pages share this component, so a draft, the open file and a soul conversation survive a switch between them.
  const onReview = $derived(tab?.id === "review" || embedded);
  // Where the review queue lives: Library → Review, or the Inbox once layered memory is on.
  const reviewHref = $derived(shell.layered ? "/app/memory/inbox" : "/app/memory/review");

  const SOUL = "SOUL.md";
  const CORE = "core"; // the Core memories view, opened like a file
  // The file a wide screen opens first: MEMORY.md, or the first one listed once layered memory no longer lists it.
  const first = () => {
    const listed = index?.sections.flatMap((section) => section.files.map((item) => item.path)) ?? [];
    return listed.includes("memory/MEMORY.md") ? "memory/MEMORY.md" : (listed[0] ?? SOUL);
  };
  const field =
    "w-full rounded-[0.65rem] border border-input bg-canvas/50 px-3 py-2.5 text-sm outline-none transition-colors placeholder:text-muted-foreground hover:border-muted-foreground/60 focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50";

  let index = $state<MemoryIndex | null>(null);
  let failed = $state("");
  // `open` is the file in the editor; null shows the file list alone on a phone. `talking` is the soul conversation.
  let open = $state<string | null>(null);
  // The World page and a link can open the conversation on WORLD.md (?talk=world), and Back then returns there.
  const asked = new URLSearchParams(location.search);
  let talking = $state(asked.has("talk"));
  let talkAbout = $state<SoulFile>(asked.get("talk") === "world" ? "WORLD.md" : "SOUL.md");
  const fromWorld = asked.get("from") === "world";
  function talk(about: SoulFile) {
    guard(() => {
      fileTicket++;
      talkAbout = about;
      talking = true;
    });
  }
  function stopTalking() {
    talking = false;
    if (fromWorld) navigate("/app/memory/world");
    else if (open === null && matchMedia("(min-width: 1024px)").matches) openFile(first());
  }
  let file = $state<MemoryFile | null>(null);
  let fileError = $state("");
  let draft = $state("");
  let view = $state<"preview" | "edit">("preview"); // the open file's tab; the draft survives switching
  let saving = $state(false);
  let saveError = $state("");
  let leaving = $state<(() => void) | null>(null); // a switch waiting on the discard-changes dialog

  const dirty = $derived(file !== null && draft !== file.content);
  const used = $derived(file?.soft_limit != null ? visibleLength(draft) : draft.length);
  const over = $derived(file?.limit != null && used > file.limit);
  const makesRoom = $derived(file?.soft_limit != null && used > file.soft_limit && !over);
  const needsLook = $derived(!!file && (index?.doctor.needs_look?.includes(file.file) ?? false));
  const canSave = $derived(dirty ? !over : needsLook);

  async function load() {
    try {
      index = await getJSON<MemoryIndex>("/api/memory");
      failed = "";
      const wanted = new URLSearchParams(location.search).get("file"); // a search result opens its file
      if (embedded) return; // the Inbox shows the review queue only: no file opens
      if (open === null && wanted) await openFile(wanted);
      else if (open === null && !talking && matchMedia("(min-width: 1024px)").matches) await openFile(first());
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  onMount(load);
  // The Review tab's badge, on every Memory page (the others ask for it, in App.svelte).
  $effect(() => {
    if (index) shell.review = memoryReviewCount(index);
  });
  // A link that names a review card (?proposal=) opens the Review tab at it, from Notes too.
  $effect(() => {
    if (!onReview && tab && new URLSearchParams(route.search).has("proposal")) navigate(`${reviewHref}${route.search}`, { replace: true });
  });
  // On the Review tab, the card the link names is outlined and focused; one already decided says so.
  let linkedEdit = $state<string | null>(null);
  let gone = $state(false);
  let followed = ""; // the link already followed, so a decision doesn't follow it again
  $effect(() => {
    const named = linkedId("proposal", new URLSearchParams(route.search));
    if (!onReview || !index || named === null || followed === route.search) return;
    followed = route.search;
    untrack(() => followLink(named, index!));
  });
  function followLink(named: string, memory: MemoryIndex) {
    const card = memory.imports.find((item) => item.id === named || item.facts.some((fact) => fact.id === named));
    if (memory.edits.some((edit) => edit.id === named) || (memory.reminders ?? []).some((item) => item.id === named)) {
      linkedEdit = named;
      revealItem(`waiting-proposal-${named}`);
    } else if (card) {
      revealed = card.id;
      revealItem(`memory-import-${card.id}`);
    } else gone = true;
  }

  function waiting(result: MemoryWaiting) {
    if (!index) return;
    const { imports, edits, reminders = [], organizing, organizing_full, organizing_stuck, organizing_disputed } = result;
    index = { ...index, imports, edits, reminders, organizing, organizing_full, organizing_stuck, organizing_disputed };
  }

  // The open file's pane. On a phone the list hides once a file opens, so the pane is brought to the top of the view
  // instead of staying wherever the list had scrolled to.
  let pane = $state<HTMLElement | null>(null);
  async function reveal() {
    await tick();
    if (!pane || matchMedia("(min-width: 1024px)").matches) return;
    if (pane.getBoundingClientRect().top < 0) pane.scrollIntoView({ block: "start", behavior: "instant" });
  }

  let fileTicket = 0;

  async function openFile(path: string) {
    const ticket = ++fileTicket;
    open = path;
    talking = false;
    reveal();
    file = null;
    fileError = "";
    saveError = "";
    try {
      const loaded = await getJSON<MemoryFile>(`/api/memory/file?file=${encodeURIComponent(path)}`);
      if (ticket !== fileTicket || open !== path) return;
      file = loaded;
      draft = loaded.content;
      view = "preview"; // preview by default; Edit is one tap away
    } catch (error) {
      if (ticket !== fileTicket || open !== path) return;
      fileError = error instanceof Error ? error.message : "Unknown error";
    }
  }

  // A journal keeps every line break: its mood, entry and nudges sit on lines of their own.
  const journal = (path: string) => /(^|\/)JOURNAL\.md$|(^|\/)journal\//.test(path);
  // Source tags read as the chat's name in the preview's chips, and `{entities person:7}` as the name the file API
  // gives (`file.entities`), else the person's name from the People list.
  const people = $derived(
    Object.fromEntries(
      (index?.sections.flatMap((section) => section.files) ?? []).flatMap((item) => {
        const id = /^memory\/people\/(\d+)\.md$/.exec(item.path)?.[1];
        return id ? [[`person:${id}`, item.label]] : [];
      }),
    ),
  );
  setMemoryTags(() => ({ chats: index?.chat_names ?? {}, entities: { ...people, ...(file?.entities ?? {}) } }));
  const archived = $derived(new Set(index?.sections.filter((section) => section.archive).flatMap((section) => section.files.map((item) => item.path)) ?? []));
  // The file list's filter: by name or path, groups with nothing left hide, and the folded archive opens.
  let filter = $state("");
  const needle = $derived(filter.trim().toLowerCase());
  const sections = $derived(
    (index?.sections ?? [])
      .map((section) => ({
        ...section,
        files: needle ? section.files.filter((item) => `${item.label} ${item.path}`.toLowerCase().includes(needle)) : section.files,
      }))
      .filter((section) => section.files.length > 0),
  );
  const shownCount = $derived(sections.reduce((total, section) => total + section.files.length, 0));
  const row =
    "flex min-h-10 w-full items-center gap-2.5 rounded-[0.55rem] px-2.5 text-left text-sm text-muted-foreground transition-colors outline-none hover:bg-raised hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50 lg:min-h-8";
  const rowHere = "bg-tint text-signal-strong hover:bg-tint hover:text-signal-strong";
  const labelOf = (path: string) => index?.sections.flatMap((section) => section.files).find((item) => item.path === path)?.label ?? path;

  // Core memories (W2): every pinned line, who pinned it and why. Deleting one edits its file through the same save.
  let core = $state<CoreMemories | null>(null);
  let coreError = $state("");
  let dropping = $state<CoreMemory | null>(null);
  let coreBusy = $state(false);

  async function openCore() {
    const ticket = ++fileTicket;
    open = CORE;
    talking = false;
    reveal();
    file = null;
    fileError = "";
    coreError = "";
    try {
      const loaded = await getJSON<CoreMemories>("/api/memory/core");
      if (ticket !== fileTicket || open !== CORE) return;
      core = loaded;
    } catch (error) {
      if (ticket !== fileTicket || open !== CORE) return;
      coreError = error instanceof Error ? error.message : "Unknown error";
    }
  }

  const PIN = /[ \t]*\{core (?:owner|dom) \d{4}-\d{2}-\d{2}(?::[^{}\n]*)?\}/;
  /** Unpin (drop the line's core mark, keep the fact) or delete the whole line, saved like a hand edit. */
  async function dropCore(item: CoreMemory, mode: "unpin" | "delete") {
    if (coreBusy) return;
    coreBusy = true;
    try {
      const current = await getJSON<MemoryFile>(`/api/memory/file?file=${encodeURIComponent(item.file)}`).catch((error: unknown) => {
        const detail = error instanceof Error && error.message ? ` (${error.message})` : "";
        toast.show("error", `Couldn't read ${labelOf(item.file)}${detail}. Try again.`);
        return null;
      });
      if (!current) return;
      const lines = current.content.split("\n");
      // The exact line when the API gives it: two pinned lines can share their text and differ only in their tags.
      const at = item.raw !== undefined
        ? lines.indexOf(item.raw)
        : lines.findIndex((line) => PIN.test(line) && stripTags(line) === item.text);
      if (at < 0) {
        toast.show("error", "That line has changed since the list loaded. Reload the list and try again.");
        return;
      }
      if (mode === "unpin") lines[at] = lines[at].replace(PIN, "");
      else lines.splice(at, 1);
      await send("/api/memory/save", { file: item.file, version: current.version, content: lines.join("\n") });
      toast.show("ok", mode === "unpin" ? "Unpinned. The line stays in its file." : "Deleted the core memory.");
      await refreshHealth();
      core = await getJSON<CoreMemories>("/api/memory/core");
    } catch {
      // send() reports save failures. A later visit refreshes the list if the reload failed.
    } finally {
      coreBusy = false;
    }
  }
  const bullet = (text: string) => text.replace(/^[ \t]*[-*][ \t]+/, "");
  const index_chat = (source: string) => (/^-?\d+$/.test(source) ? (index?.chat_names[source] ?? `chat ${source}`) : "");

  // A person's preferred name is the owner's to set (docs/reference/memory-files.md). The profile's ID goes with the request, never a path.
  const personId = $derived(file ? /^memory\/people\/(\d+)\.md$/.exec(file.file)?.[1] : undefined);
  async function setPreferredName(name: string) {
    if (!personId || dirty) return; // a name save reloads the note: never over an unsaved draft
    const result = await send<{ message: string }>("/api/memory/preferred-name", { person: Number(personId), name }, { quiet: true });
    toast.show("ok", result.message);
    await load(); // the People list's label
    if (file) await openFile(file.file);
  }

  let importOpen = $state(false); // the Import sheet

  /** Go somewhere else; a draft with changes asks first. */
  function guard(action: () => void) {
    if (dirty) leaving = action;
    else action();
  }

  async function save() {
    if (!file || !canSave || saving) return;
    const opened = file;
    const content = draft;
    saving = true;
    saveError = "";
    try {
      const result = await send<{ message: string; content: string; version: string; entities?: Record<string, string> }>(
        "/api/memory/save",
        { file: opened.file, version: opened.version, content },
        { quiet: true },
      );
      if (file === opened) {
        file = { ...opened, content: result.content, version: result.version, entities: result.entities ?? opened.entities };
        if (draft === content) draft = result.content;
      }
      toast.show("ok", result.message);
      await refreshHealth();
    } catch (error) {
      if (file === opened) saveError = error instanceof ApiError ? error.message : "Couldn't save this file.";
    } finally {
      saving = false;
    }
  }

  async function refreshHealth() {
    try {
      const doctor = await getJSON<MemoryHealth>("/api/memory/doctor");
      if (index) index = { ...index, doctor };
    } catch {
      // The note was saved. The next visit to Memory loads health again.
    }
  }

  // The soul conversation lives here, so closing the panel and coming back keeps it.
  let soulTurns = $state<SoulTurn[]>([]);
  // An edit Dom proposed in the conversation is decided there: while it shows, Review doesn't repeat it.
  const inConversation = $derived(new Set(talking && !onReview ? soulTurns.flatMap((turn) => (turn.proposal ? [turn.proposal.id] : [])) : []));
  const edits = $derived(index?.edits.filter((edit) => !inConversation.has(edit.id)) ?? []);
  const reminders = $derived(index?.reminders ?? []);

  // Groups in the file list fold, each remembered on this device; a filter opens every group with a match.
  const FOLDED_KEY = "dom-memory-folded";
  let folded = $state<Record<string, boolean>>(readFolded());
  function readFolded(): Record<string, boolean> {
    try {
      const saved = JSON.parse(localStorage.getItem(FOLDED_KEY) ?? "{}");
      return saved && typeof saved === "object" ? saved : {};
    } catch {
      return {};
    }
  }
  function fold(heading: string) {
    folded = { ...folded, [heading]: !folded[heading] };
    try {
      localStorage.setItem(FOLDED_KEY, JSON.stringify(folded));
    } catch {
      // private mode or blocked storage: the fold still holds while the page is open
    }
  }

  // Waiting for you: imports and edits to review, the Waiting page's way (one column, edits to one note grouped).
  let deciding = $state(false);
  let results = $state<Outcome[] | null>(null); // what Approve all did to a group, until dismissed
  let pending = $state<Record<string, string>>({});

  async function decide<T extends MemoryWaiting & { message: string }>(path: string, body: object) {
    if (deciding) return;
    deciding = true;
    try {
      const result = await send<T & { ok?: boolean }>(path, body);
      waiting(result);
      toast.show(result.ok === false ? "error" : "ok", result.message); // ok: false: it changed, and the current version shows
      shell.refresh(); // the sidebar's Waiting for you count
    } catch (error) {
      // The toast says why. Already handled (elsewhere, or in another tab): show what still waits.
      if (error instanceof ApiError && error.status === 404) {
        try {
          waiting(await getJSON<MemoryWaiting>("/api/memory"));
        } catch {
          // the page keeps what it showed
        }
      }
    } finally {
      deciding = false;
    }
  }

  async function makeJob(id: string) {
    if (deciding) return;
    deciding = true;
    try {
      const result = await send<{ ok: boolean; message: string; job_id: string }>("/api/waiting/reminder/to-job", { id });
      toast.show("ok", result.message);
      shell.refresh();
      navigate(`/app/waiting?proposal=${result.job_id}`);
    } catch {
      // send() showed the error toast
    } finally {
      deciding = false;
    }
  }

  /** A group's Approve all (it asks first), through the Waiting page's API; the page's own lists are read again after it. */
  async function approveAll(ids: string[]) {
    if (deciding) return;
    deciding = true;
    const titles = new Map(edits.map((edit) => [edit.id, edit.title]));
    try {
      // More than the server takes at once go as several requests, oldest first, read as one answer.
      const answer = await approveInBatches(ids, index?.approve_all_max ?? ids.length, (chunk) =>
        send<ApproveAllResult>("/api/waiting/approve-all", { ids: chunk, revisions: Object.fromEntries(chunk.map((id) => [id, edits.find((edit) => edit.id === id)?.revision])) }),
      );
      if (!answer) return;
      toast.show(answer.failed.length ? "error" : "ok", approveAllMessage(answer));
      results = outcomes(answer, titles);
      pending = problems(answer);
      waiting(await getJSON<MemoryIndex>("/api/memory"));
      shell.refresh();
    } catch {
      // the toast says why
    } finally {
      deciding = false;
    }
  }

  // Run now: the doctor checks in the background, so the health line is read again every few seconds until it is
  // done, and then the page's own lists, for the fixes it filed.
  let checking = $state(false);
  async function runDoctor() {
    if (checking || !index) return;
    checking = true;
    try {
      const answer = await send<{ message: string; doctor: MemoryHealth }>("/api/memory/doctor-run", {});
      index = { ...index, doctor: answer.doctor };
      for (let tries = 0; index?.doctor.running && tries < 120; tries++) {
        await new Promise((done) => setTimeout(done, 3000));
        const doctor = await getJSON<MemoryHealth>("/api/memory/doctor");
        if (index) index = { ...index, doctor };
      }
      const fresh = await getJSON<MemoryIndex>("/api/memory");
      waiting(fresh);
      if (index) index = { ...index, doctor: fresh.doctor };
      shell.refresh();
    } catch {
      // the toast says why
    } finally {
      checking = false;
    }
  }

  /** Open a note on the Notes tab, from a link in Review (a draft with changes asks first). From the Inbox, the notes
   * are the file view (?files=1), which opens the file the link names. */
  function showFile(path: string) {
    if (embedded) {
      navigate(`/app/memory?files=1&file=${encodeURIComponent(path)}`);
      return;
    }
    guard(() => {
      navigate("/app/memory");
      openFile(path);
    });
  }

  const grouped = $derived(groupByNote(edits, (edit) => edit.kind === "memory_edit"));
  // The Inbox's pills: how many of each kind wait, and which are shown.
  $effect(() => {
    if (index) onqueue?.({
      memory_edit: edits.filter((edit) => edit.kind === "memory_edit").length,
      soul_edit: edits.filter((edit) => edit.kind === "soul_edit").length,
      imports: index.imports.length + index.organizing_disputed.length,
      reminder: reminders.length,
    });
  });
  const shows = (kind: ReviewKind) => only === null || only === kind;
  const shownEntries = $derived(
    grouped.filter((entry) => shows(entry.group || entry.item.kind === "memory_edit" ? "memory_edit" : "soul_edit")),
  );

  /** After an import: close the sheet and bring the newest import's review into view, on the Review tab. */
  let revealed = $state<string | null>(null); // the import "Review them" brought into view, outlined
  function reviewImport() {
    importOpen = false;
    navigate(reviewHref);
    const newest = index?.imports.at(-1)?.id; // the list is oldest first
    if (newest) {
      revealed = newest;
      revealItem(`memory-import-${newest}`);
    }
  }

  const count = (n: number) => n.toLocaleString("en-US");
</script>

{#if !embedded}
  <PageHeader kicker={destination.label} title={look.on ? "Library" : "Memory"} subtitle={tab?.blurb ?? destination.blurb} />
  {#if look.on && !onReview}
    <PageTabs {destination} {tab} />
    <p class="mb-3 text-sm">Audience unavailable · <a class="underline" href={shell.layered ? "/app/memory/inbox" : "/app/memory/review"}>Review</a>
      · Journal files are fiction.</p>
  {/if}
{/if}

{#snippet actions()}
  {#if !look.on}<PageTabs {destination} {tab} class="mr-auto max-w-full min-w-0" />{/if}
  <!-- On a phone these are icon buttons, one row under the header. -->
  <div class="flex flex-wrap items-center gap-2">
    <PageAction href="/api/memory/export/dom-memory.zip" download size="sm" icon={Download} label="Export memory" />
    <PageAction size="sm" onclick={() => (importOpen = true)} icon={Upload} label="Import memories" />
    <PageAction
      variant={talking ? "default" : "secondary"}
      size="sm"
      aria-pressed={talking}
      onclick={() => (talking ? stopTalking() : talk(open === "memory/WORLD.md" ? "WORLD.md" : "SOUL.md"))}
      icon={Sparkles}
      label="Talk to Dom about his soul and world"
    />
  </div>
{/snippet}

{#if index === null && embedded}
  <!-- inside the Inbox, which has its own header and tabs -->
{:else if index === null && onReview}
  <PageTabs {destination} {tab} />
{:else if index === null}
  <div class="mb-4 flex flex-wrap items-center gap-2">{@render actions()}</div>
{/if}
{#if index === null && failed}
  <StatusNote tone="error" title={embedded ? "Couldn't load memory edits and imports" : "Couldn't load memory"} detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="secondary" onclick={load}>Retry</Button>
  </StatusNote>
{:else if index === null}
  <div class="grid gap-4 lg:grid-cols-[17rem_minmax(0,1fr)]">
    <Skeleton shape="rows" count={5} label="Loading memory…" />
    <Skeleton shape="panels" count={1} label="" class="[&>div]:min-h-96" />
  </div>
{:else}
  {@const memory = index}
  {#if onReview}
    {#if !embedded}<PageTabs {destination} {tab} />{/if}
    {@const waitingCount = memory.imports.length + edits.length + reminders.length + memory.organizing_disputed.length}
    <div class="grid max-w-4xl gap-8">
      <section aria-labelledby="review-waiting">
        {#if embedded}
          <h2 id="review-waiting" class="sr-only">Memory edits and imports</h2>
        {:else}
          <SectionHeading id="review-waiting" title="Waiting for you" kicker={waitingCount ? `${String(waitingCount).padStart(2, "0")} to review` : undefined} />
        {/if}
        {#if gone}<GoneNote text="That item is already decided, or it has gone." ondismiss={() => (gone = false)} />{/if}
        <div class="grid gap-4">
        {#if results}<ApproveResults outcomes={results} ondismiss={() => ((results = null), (pending = {}))} />{/if}
        {#if memory.organizing && shows("imports")}
          {@const full = memory.organizing_full}
          {@const held = full.reduce((sum, note) => sum + note.count, 0)}
          <div class="flex flex-wrap items-start gap-x-2.5 gap-y-3 rounded-xl border bg-surface px-4 py-3 text-sm">
            <Hourglass class="mt-0.5 size-4 shrink-0 text-status-waiting" aria-hidden="true" />
            <div role="status" class="grid min-w-0 flex-1 basis-64 gap-1.5">
              <p>
                {count(memory.organizing)} approved {memory.organizing === 1 ? "fact waits" : "facts wait"} to be organized into your notes.
                <span class="text-muted-foreground">Dom does it while he's offline or asleep.</span>
              </p>
              {#if held}
                <p>
                  {count(held)} {held === 1 ? "waits" : "wait"} for room:
                  {#each full as note, i (note.file)}<!--
                    --><button type="button" class="font-mono text-[0.8125rem] break-all underline decoration-border underline-offset-4 hover:decoration-current" onclick={() => showFile(note.file)}>{note.file}</button><!--
                    -->{i < full.length - 2 ? ", " : i === full.length - 2 ? " and " : ""}<!--
                  -->{/each}
                  {full.length === 1 ? "is" : "are"} full.
                  <span class="text-muted-foreground">Dom tries again once you make room there.</span>
                </p>
              {/if}
              {#if memory.organizing_stuck}
                <p>
                  {count(memory.organizing_stuck)} couldn't be placed after 3 tries.
                  <span class="text-muted-foreground">They stay queued until you try again.</span>
                </p>
              {/if}
            </div>
            {#if held || memory.organizing_stuck}
              <Button variant="outline" size="sm" class="ml-auto" disabled={deciding} onclick={() => decide("/api/memory/organize-retry", {})}>Try again</Button>
            {/if}
            {#if memory.organizing_disputed.length}
              {@const disputed = memory.organizing_disputed}
              <div class="grid basis-full gap-2 border-t pt-3 sm:pl-6.5">
                <p id="disputed-title">
                  Dom thinks {count(disputed.length)} {disputed.length === 1 ? "is" : "are"} already in your notes.
                  <span class="text-muted-foreground">The line he named doesn't say so, so {disputed.length === 1 ? "it waits" : "they wait"} for you.</span>
                </p>
                <ul class="grid gap-2" aria-labelledby="disputed-title">
                  {#each disputed as fact (fact.id)}
                    <li class="flex flex-wrap items-center gap-x-3 gap-y-2 rounded-lg border bg-canvas/40 px-3 py-2.5">
                      <div class="grid min-w-0 flex-1 basis-56 gap-0.5">
                        <p class="break-words">{fact.text}</p>
                        <p class="break-words text-xs text-muted-foreground">
                          {#if fact.line && fact.file}
                            Dom pointed at “{fact.line}” in
                            <button type="button" class="text-left font-mono break-all underline decoration-border underline-offset-4 hover:decoration-current" onclick={() => showFile(fact.file)}>{fact.file}</button>
                          {:else if fact.line}
                            Dom pointed at “{fact.line}”, which isn't in your notes.
                          {:else}
                            Dom didn't name the line.
                          {/if}
                        </p>
                      </div>
                      <div class="ml-auto flex shrink-0 gap-2">
                        <Button variant="outline" size="sm" disabled={deciding} aria-label={`It's there: ${fact.text}`} title="It's in your notes: take it off the queue" onclick={() => decide("/api/memory/organize-disputed", { id: fact.id, decision: "there" })}>It's there</Button>
                        <Button variant="secondary" size="sm" disabled={deciding} aria-label={`Add it: ${fact.text}`} title="Dom writes it at his next downtime" onclick={() => decide("/api/memory/organize-disputed", { id: fact.id, decision: "add" })}>Add it</Button>
                      </div>
                    </li>
                  {/each}
                </ul>
              </div>
            {/if}
          </div>
        {/if}
        {#if memory.imports.length || edits.length || reminders.length}
          <ul class="grid gap-4" aria-labelledby="review-waiting">
            {#each shownEntries as entry (entry.group ? `note:${entry.file}` : entry.item.id)}
              <li id={entry.group ? `memory-note-${entry.file}` : `waiting-proposal-${entry.item.id}`} tabindex="-1" class={!entry.group && linkedEdit === entry.item.id ? LINKED : "rounded-xl outline-none"}>
                {#if entry.group}
                  <EditGroup
                    file={entry.file}
                    items={entry.items}
                    busy={deciding}
                    problems={pending}
                    linked={linkedEdit}
                    ondecide={(id, approve) => decide("/api/memory/proposal", { id, decision: approve ? "approve" : "reject", revision: edits.find((edit) => edit.id === id)?.revision })}
                    onapproveall={approveAll}
                  />
                {:else}
                  {@const edit = entry.item}
                  <ReviewItem
                    kind={edit.kind === "soul_edit" ? "Soul edit" : "Memory edit"}
                    title={edit.title}
                    icon={edit.kind === "soul_edit" ? Sparkles : NotebookPen}
                    id={edit.id}
                    problem={pending[edit.id]}
                  >
                    {#if edit.label !== "Memory edit" && edit.label !== "Soul edit"}<p class="text-meta text-muted-foreground">{edit.label}</p>{/if}
                    <ScrollRegion label={`Changes in #${edit.id}`}><DiffLines lines={edit.diff} language="markdown" /></ScrollRegion>
                    {#snippet actions()}
                      <Button disabled={deciding} onclick={() => decide("/api/memory/proposal", { id: edit.id, decision: "approve", revision: edit.revision })}>Approve</Button>
                      <Button variant="destructive" disabled={deciding} onclick={() => decide("/api/memory/proposal", { id: edit.id, decision: "reject", revision: edit.revision })}>Reject</Button>
                    {/snippet}
                  </ReviewItem>
                {/if}
              </li>
            {/each}
            {#each shows("reminder") ? reminders : [] as reminder (reminder.id)}
              <li id={`waiting-proposal-${reminder.id}`} tabindex="-1" class={linkedEdit === reminder.id ? LINKED : "rounded-xl outline-none"}>
                <ReviewItem kind="Imported reminder" title={reminder.title} icon={Bell} id={reminder.id} problem={pending[reminder.id]}>
                  {#if reminder.label !== "Imported reminder"}<p class="text-meta text-muted-foreground">{reminder.label}</p>{/if}
                  <ReminderDetail
                    text={reminder.text}
                    canApprove={reminder.can_approve}
                    unavailable={reminder.unavailable}
                    held={reminder.held}
                    canMakeJob={Boolean(reminder.can_make_job)}
                    busy={deciding}
                    onmakejob={() => makeJob(reminder.id)}
                  />
                  {#snippet actions()}
                    {#if !reminder.can_approve}
                      <Button variant="outline" disabled={deciding} onclick={() => decide("/api/memory/proposal", { id: reminder.id, decision: "reject", revision: reminder.revision })}>Dismiss</Button>
                    {:else}
                      <Button disabled={deciding} onclick={() => decide("/api/memory/proposal", { id: reminder.id, decision: "approve", revision: reminder.revision })}>{reminder.held ? "Send as written" : "Approve"}</Button>
                      <Button variant="destructive" disabled={deciding} onclick={() => decide("/api/memory/proposal", { id: reminder.id, decision: "reject", revision: reminder.revision })}>Reject</Button>
                    {/if}
                  {/snippet}
                </ReviewItem>
              </li>
            {/each}
            {#each shows("imports") ? memory.imports : [] as card (card.id)}
              <li id={`memory-import-${card.id}`} tabindex="-1" class={revealed === card.id ? LINKED : "rounded-xl outline-none"}>
                <ImportReview
                  {card}
                  busy={deciding}
                  ondecide={(decision, selected) => decide("/api/memory/import-review", { id: card.id, decision, selected, revisions: Object.fromEntries(card.facts.map((fact) => [fact.id, fact.revision])) })}
                />
              </li>
            {/each}
          </ul>
        {/if}
        {#if (showEmpty ?? !embedded) && !memory.imports.length && !edits.length && !reminders.length && !memory.organizing && !results}
          <StatusNote title="Nothing waits for you" detail="Memory edits, imports, imported reminders and facts Dom is unsure about land here for your yes or no." />
        {/if}
        </div>
      </section>
      {#if only === null}<MemoryHealthLine health={memory.doctor} busy={checking} onrun={runDoctor} onopen={showFile} />{/if}
    </div>
  {:else}
  <!-- The header scrolls away, then the bar pins and the list and the open file fill the screen (PinnedWorkspace). -->
  <PinnedWorkspace bar={actions} active={!talking}>
  {#if talking}
    <SoulChat index={memory} bind:turns={soulTurns} file={talkAbout} back={fromWorld ? "World" : "Files"} onwaiting={waiting} onclose={stopTalking} />
  {:else}
  <div class="grid items-start gap-5 lg:h-full lg:grid-cols-[17rem_minmax(0,1fr)] lg:grid-rows-[minmax(0,1fr)]">
    <!-- On a phone the file list is a screen of its own, and a file opens full width with a way back. -->
    <!-- On a wide screen the list and the open file each fill the workspace and scroll on their own, so a file deep
         in the list opens beside it without scrolling back up. -->
    <nav
      aria-label="Memory files"
      class={cn("rounded-xl border bg-surface pb-2 lg:h-full", pinScroll, open !== null && "max-lg:hidden")}
    >
      <!-- The filter stays at the top of the list, and each group's heading sticks under it while its files scroll. -->
      <div class="sticky top-0 z-10 rounded-t-xl bg-surface px-2 pt-2 pb-1.5">
        <label for="memory-filter" class="sr-only">Filter memory files</label>
        <div class="relative">
          <Search class="pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
          <input
            id="memory-filter"
            type="search"
            bind:value={filter}
            onkeydown={(event) => event.key === "Escape" && filter && (event.preventDefault(), (filter = ""))}
            placeholder="Filter files"
            autocomplete="off"
            class="h-9 w-full rounded-lg border border-input bg-canvas/50 pr-2.5 pl-8 text-sm outline-none placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
          />
        </div>
        <p class="sr-only" role="status">{needle ? `${shownCount} ${shownCount === 1 ? "file matches" : "files match"}` : ""}</p>
      </div>
      {#if !needle || "core memories".includes(needle)}
        <ul class="grid px-2 pb-1">
          <li>
            <button
              type="button"
              aria-current={open === CORE ? "page" : undefined}
              onclick={() => guard(openCore)}
              class={cn(row, open === CORE && rowHere)}
            >
              <Pin class="size-4 shrink-0" aria-hidden="true" />
              <span class="min-w-0 truncate">Core memories</span>
            </button>
          </li>
        </ul>
      {/if}
      {#snippet entries(files: { path: string; label: string }[], labelledby: string)}
        <ul class="grid px-2" aria-labelledby={labelledby}>
          {#each files as item (item.path)}
            {@const here = open === item.path}
            <li>
              <button
                type="button"
                aria-current={here ? "page" : undefined}
                title={item.label.length > 28 ? item.label : undefined}
                onclick={() => guard(() => openFile(item.path))}
                class={cn(row, here && rowHere)}
              >
                {#if archived.has(item.path)}<Archive class="size-4 shrink-0" aria-hidden="true" />{:else if item.path.startsWith("private/")}<Lock class="size-4 shrink-0" aria-hidden="true" />{:else}<FileText class="size-4 shrink-0" aria-hidden="true" />{/if}
                <span class="min-w-0 truncate">{item.label}</span>
              </button>
            </li>
          {/each}
        </ul>
      {/snippet}
      {#each sections as section, at (section.heading)}
        {@const id = `memory-group-${at}`}
        {#if section.archive}
          <!-- The record: journal months and former lines, read-only and folded until wanted (open while filtering). -->
          <details class="group mt-1 border-t pt-1" open={!!needle || section.files.some((item) => item.path === open)}>
            <summary class="mx-2 flex min-h-9 cursor-pointer list-none items-center gap-1.5 rounded-[0.6rem] px-2 outline-none focus-visible:ring-3 focus-visible:ring-ring/50">
              <ChevronRight class="size-3.5 text-muted-foreground transition-transform duration-(--motion-quick) group-open:rotate-90" aria-hidden="true" />
              <h2 {id} class="kicker">{section.heading}</h2>
              <span class="ml-auto text-caption text-muted-foreground tabular-nums">{section.files.length}</span>
            </summary>
            {@render entries(section.files, id)}
          </details>
        {:else}
          {@const shut = !needle && folded[section.heading] === true}
          <!-- Each group folds by its heading, which sticks under the filter while its files scroll. While a filter shows
               every match the heading is only a heading (no fold to work), its label where it was. -->
          <h2 {id} class="sticky top-[3.125rem] z-[5] border-b border-line/60 bg-surface/95 backdrop-blur-sm">
            {#if needle}
              <span class="flex min-h-9 w-full items-center gap-1.5 px-4 pt-2.5 pb-1.5">
                <span class="size-3.5 shrink-0" aria-hidden="true"></span>
                <span class="kicker">{section.heading}</span>
                <span class="ml-auto text-caption text-muted-foreground tabular-nums">{section.files.length}</span>
              </span>
            {:else}
              <button
                type="button"
                aria-expanded={!shut}
                aria-controls={`${id}-files`}
                onclick={() => fold(section.heading)}
                class="flex min-h-9 w-full items-center gap-1.5 px-4 pt-2.5 pb-1.5 text-left outline-none focus-visible:ring-3 focus-visible:ring-ring/50 focus-visible:ring-inset"
              >
                <ChevronRight class={cn("size-3.5 shrink-0 text-muted-foreground transition-transform duration-(--motion-quick)", !shut && "rotate-90")} aria-hidden="true" />
                <span class="kicker">{section.heading}</span>
                <span class="ml-auto text-caption text-muted-foreground tabular-nums">{section.files.length}</span>
              </button>
            {/if}
          </h2>
          <div id={`${id}-files`} class="pt-1 pb-1.5" hidden={shut}>{@render entries(section.files, id)}</div>
        {/if}
      {/each}
      {#if needle && shownCount === 0 && !"core memories".includes(needle)}
        <p class="px-4 py-3 text-meta text-muted-foreground">No files match “{filter.trim()}”.</p>
      {/if}
    </nav>

    <div
      bind:this={pane}
      class={cn("min-w-0 scroll-mt-4 lg:flex lg:max-h-full lg:flex-col lg:*:min-h-0", open === null && "max-lg:hidden")}
    >
      {#if open === CORE}
        <Card.Root aria-labelledby="core-title">
          <Card.Header>
            <Button variant="ghost" size="sm" class="mb-1 w-fit lg:hidden" onclick={() => (open = null)}>
              <ArrowLeft aria-hidden="true" /> Files
            </Button>
            <div class="flex flex-wrap items-center gap-1.5">
              <h2 id="core-title" class="text-lg font-semibold">Core memories</h2>
              <InfoGlyph label="About core memories">
                Lines that never fade: summaries never drop them and the memory pass never rewrites them. Dom pins his own with a reason; lines you add or change
                on this page are pinned for you. Unpin one to let it age like the rest, or delete the line.
              </InfoGlyph>
              {#if core}<span class="ml-auto text-meta text-muted-foreground tabular-nums">{core.items.length} of {core.cap}</span>{/if}
            </div>
          </Card.Header>
          <Card.Content class={pinScroll}>
            {#if coreError}
              <StatusNote tone="error" title="Couldn't load core memories" detail={coreError}>
                <Button variant="secondary" onclick={openCore}>Retry</Button>
              </StatusNote>
            {:else if core === null}
              <Skeleton shape="lines" count={4} label="Loading core memories…" />
            {:else if core.items.length === 0}
              <StatusNote title="No core memories yet" detail="Dom pins the moments that matter to him; lines you write here are pinned too." />
            {:else}
              <ul class="divide-y divide-line/70 rounded-lg border" aria-label="Core memories">
                {#each core.items as item, index (index)}
                  <li class="flex items-start gap-3 px-3 py-2.5">
                    <span
                      class={cn("mt-0.5 grid size-7 shrink-0 place-items-center rounded-full border", item.by === "owner" ? "border-signal/50 bg-tint text-signal-strong" : "border-status-held/50 text-status-held")}
                      aria-hidden="true"
                    >
                      {#if item.by === "owner"}<UserRound class="size-3.5" />{:else}<Bot class="size-3.5" />{/if}
                    </span>
                    <div class="min-w-0 flex-1">
                      <p class="text-body break-words">{bullet(item.text)}</p>
                      <p class="mt-0.5 text-meta text-muted-foreground">
                        <span class={item.by === "owner" ? "text-signal-strong" : "text-status-held"}>{item.by === "owner" ? "Pinned by you" : "Pinned by Dom"}</span>
                        on {item.day} in {labelOf(item.file)}{item.source !== "any" && index_chat(item.source) ? `, from ${index_chat(item.source)}` : ""}
                      </p>
                      {#if item.why}<p class="mt-1 text-meta break-words text-muted-foreground">Why: {item.why}</p>{/if}
                    </div>
                    <IconButton
                      label={`Delete core memory: ${bullet(item.text)}`}
                      icon={Trash}
                      class="bg-transparent text-muted-foreground hover:bg-coral-tint hover:text-coral"
                      disabled={coreBusy}
                      onclick={() => (dropping = item)}
                    />
                  </li>
                {/each}
              </ul>
            {/if}
          </Card.Content>
        </Card.Root>
      {:else if fileError}
        <StatusNote tone="error" title="Couldn't open that file" detail={fileError}>
          <Button variant="secondary" onclick={() => open && openFile(open)}>Retry</Button>
        </StatusNote>
      {:else if file}
        {@const locked = file.readonly}
        <Card.Root>
          <Card.Header>
            <Button variant="ghost" size="sm" class="mb-1 w-fit lg:hidden" onclick={() => guard(() => (open = null))}>
              <ArrowLeft aria-hidden="true" /> Files
            </Button>
            <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
              <Card.Title class="text-lg">{file.label}</Card.Title>
              {#if archived.has(file.file)}
                <span class="rounded-full border px-2 text-caption text-muted-foreground">Archive, read-only</span>
              {:else if file.readonly}
                <InfoGlyph label="About this file">Dom writes this from message counts, so it is read-only.</InfoGlyph>
              {:else if file.file.startsWith("private/")}
                <InfoGlyph label="About private files">Only in your DM: Dom never shares this file with other chats.</InfoGlyph>
              {/if}
            </div>
            <p class="font-mono text-caption text-muted-foreground">{file.file}</p>
            {#if personId}
              <div class="mt-2">
                <NameChange
                  label="Preferred name"
                  current={labelOf(file.file)}
                  maxlength={40}
                  help="What the People list and the “about” chips call them. Their notes file stays where it is."
                  disabled={dirty}
                  apply={setPreferredName}
                />
              </div>
            {/if}
            {#if file.file === SOUL || file.file === "memory/WORLD.md"}
              {@const about = file.file === SOUL ? "SOUL.md" : "WORLD.md"}
              <Card.Action>
                <Button variant="secondary" size="sm" onclick={() => talk(about)}>
                  <Sparkles aria-hidden="true" /> Talk it over with Dom
                </Button>
              </Card.Action>
            {/if}
          </Card.Header>
          <Card.Content class={cn("grid gap-3", pinScroll)}>
            <Tabs.Root bind:value={view}>
              <Tabs.List class="mb-1 w-fit">
                <Tabs.Trigger value="preview" class="px-3"><Eye aria-hidden="true" /> Preview</Tabs.Trigger>
                <Tabs.Trigger value="edit" class="px-3"><PenLine aria-hidden="true" /> {locked ? "Source" : "Edit"}</Tabs.Trigger>
              </Tabs.List>
              <Tabs.Content value="preview">
                {#if draft.trim()}
                  <div class="min-h-[22rem] rounded-[0.65rem] border bg-canvas/50 px-4 py-3.5 sm:px-5 lg:min-h-[28rem]">
                    <Markdown file text={draft} breaks={journal(file.file)} />
                  </div>
                {:else}
                  <StatusNote title="Nothing here yet" detail={locked ? "Dom fills this in as he goes." : "Open Edit to write the first lines."} />
                {/if}
                {#if dirty}<p class="mt-2 text-sm text-muted-foreground">Showing your unsaved edits.</p>{/if}
              </Tabs.Content>
              <Tabs.Content value="edit" class="grid gap-3">
                <Label for="memory-text" class="sr-only">{file.label}</Label>
                <CodeEditor
                  id="memory-text"
                  class={cn(field, "min-h-[22rem] resize-y leading-relaxed lg:min-h-[28rem]")}
                  language={file.file}
                  spellcheck="false"
                  readonly={locked}
                  aria-describedby="memory-count"
                  aria-invalid={over || undefined}
                  bind:value={draft}
                />
                <p id="memory-count" class={cn("text-sm text-muted-foreground", over && "text-coral")}>
                  {count(used)}
                  {#if file.limit != null}of {count(file.limit)} characters{:else}characters, no limit{/if}{over ? ". Over the limit: shorten it to save." : makesRoom ? ". Saving may move older lines to the archive." : ""}
                </p>
              </Tabs.Content>
            </Tabs.Root>
            {#if saveError}
              <div role="alert" class="rounded-lg border border-coral/45 bg-coral-tint px-3.5 py-3 text-sm text-coral">
                <p>{saveError}</p>
                {#if saveError.includes("changed since")}
                  <Button variant="outline" size="sm" class="mt-2" onclick={() => file && openFile(file.file)}>Discard my edit and reload</Button>
                {/if}
              </div>
            {/if}
          </Card.Content>
          {#if !locked && (view === "edit" || dirty)}
            <!-- Sticky on a phone, so Save stays in reach however long the file is. -->
            <Card.Footer class="sticky bottom-0 z-10 flex flex-wrap gap-2 border-t bg-card py-3 lg:static">
              <Button disabled={!canSave || saving} onclick={save}>{saving ? "Saving…" : !dirty && needsLook ? "Save unchanged" : "Save changes"}</Button>
              <Button variant="outline" disabled={!dirty || saving} onclick={() => ((draft = file?.content ?? ""), (saveError = ""))}>Discard</Button>
            </Card.Footer>
          {/if}
        </Card.Root>
      {:else}
        <Skeleton shape="panels" count={1} label="Loading the file…" class="[&>div]:min-h-96" />
      {/if}
    </div>
  </div>
  {/if}
  </PinnedWorkspace>
  {/if}

  <!-- Import: another assistant's answer, checked before it is filed; its facts wait above for review. -->
  <ImportSheet
    bind:open={importOpen}
    services={memory.services}
    exportPrompt={memory.export_prompt}
    limits={memory.import_limits}
    onimported={(result) => (waiting(result), shell.refresh())}
    onreview={reviewImport}
  />
{/if}

<AlertDialog.Root open={leaving !== null} onOpenChange={(value) => !value && (leaving = null)}>
  <AlertDialog.Content>
    <AlertDialog.Header>
      <AlertDialog.Title>Discard your changes?</AlertDialog.Title>
      <AlertDialog.Description>{file?.label} has edits you haven't saved. Leaving drops them.</AlertDialog.Description>
    </AlertDialog.Header>
    <AlertDialog.Footer>
      <AlertDialog.Cancel variant="outline">Keep editing</AlertDialog.Cancel>
      <AlertDialog.Action variant="destructive-solid" onclick={() => { const go = leaving; leaving = null; go?.(); }}>Discard changes</AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>

<AlertDialog.Root open={dropping !== null} onOpenChange={(value) => !value && (dropping = null)}>
  <AlertDialog.Content>
    <AlertDialog.Header>
      <AlertDialog.Title>Delete this core memory?</AlertDialog.Title>
      <AlertDialog.Description>
        “{dropping ? bullet(dropping.text) : ""}”. Unpin it to keep the line and let it age like the rest, or delete the line from {dropping ? labelOf(dropping.file) : ""}.
      </AlertDialog.Description>
    </AlertDialog.Header>
    <AlertDialog.Footer>
      <AlertDialog.Cancel variant="outline">Keep it</AlertDialog.Cancel>
      <AlertDialog.Action variant="secondary" onclick={() => { const item = dropping; dropping = null; item && dropCore(item, "unpin"); }}>Unpin, keep the line</AlertDialog.Action>
      <AlertDialog.Action variant="destructive-solid" onclick={() => { const item = dropping; dropping = null; item && dropCore(item, "delete"); }}>Delete the line</AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
