<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Bell from "@lucide/svelte/icons/bell";
  import CalendarCheck from "@lucide/svelte/icons/calendar-check";
  import CalendarClock from "@lucide/svelte/icons/calendar-clock";
  import CheckCheck from "@lucide/svelte/icons/check-check";
  import KeyRound from "@lucide/svelte/icons/key-round";
  import Lightbulb from "@lucide/svelte/icons/lightbulb";
  import MessageSquarePlus from "@lucide/svelte/icons/message-square-plus";
  import Monitor from "@lucide/svelte/icons/monitor";
  import Network from "@lucide/svelte/icons/network";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import Puzzle from "@lucide/svelte/icons/puzzle";
  import Radio from "@lucide/svelte/icons/radio";
  import Send from "@lucide/svelte/icons/send";
  import Sparkles from "@lucide/svelte/icons/sparkles";
  import WandSparkles from "@lucide/svelte/icons/wand-sparkles";
  import ListFilter from "@lucide/svelte/icons/list-filter";
  import { Popover } from "bits-ui";
  import { onMount, tick, type Component, type Snippet } from "svelte";
  import { MediaQuery } from "svelte/reactivity";
  import { invitesLabel, send, type ApproveAllResult, type WaitingCard, type WaitingData } from "$lib/api";
  import Code from "$lib/components/code/Code.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import GoneNote from "$lib/components/kit/GoneNote.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import ScrollRegion from "$lib/components/kit/ScrollRegion.svelte";
  import DiffLines from "$lib/components/memory/DiffLines.svelte";
  import Notices from "$lib/components/system/Notices.svelte";
  import TrialNote from "$lib/components/system/TrialNote.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button, buttonVariants } from "$lib/components/ui/button";
  import { Label } from "$lib/components/ui/label";
  import ApproveResults from "$lib/components/waiting/ApproveResults.svelte";
  import EditGroup from "$lib/components/waiting/EditGroup.svelte";
  import ImportReview from "$lib/components/waiting/ImportReview.svelte";
  import JobDetail from "$lib/components/waiting/JobDetail.svelte";
  import PendingSend from "$lib/components/waiting/PendingSend.svelte";
  import ReminderDetail from "$lib/components/waiting/ReminderDetail.svelte";
  import ReviewItem from "$lib/components/waiting/ReviewItem.svelte";
  import { approveAllMessage, approveInBatches, groupByNote, outcomes, problems, type Outcome } from "$lib/components/waiting/review";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import { deskTaskDeepLink } from "$lib/components/work/build-inspector";
  import { LINKED, linkedId, reveal } from "$lib/deep-link";
  import { queueSentence } from "$lib/queue";
  import { shell } from "$lib/shell.svelte";
  import * as Tooltip from "$lib/components/ui/tooltip";
  import { toast } from "$lib/toast.svelte";
  import { cn, tipTrigger } from "$lib/utils";
  import { WorkPage } from "$lib/work.svelte";

  // Everything that needs the owner's yes or no, in one column of cards whose action bars all start at the same
  // edge, grouped by what answering does: requests that hold up a task, strangers' chats, memory (edits and facts,
  // which Approve all covers, and imports) and the rest, which change how Dom works or act outside him and are
  // decided one at a time. Each write answers with the fresh list, so nothing shows stale.
  const KINDS: Record<string, string> = {
    soul_edit: "Soul edit",
    skill: "Skill",
    plugin: "Plugin",
    memory_fact: "Memory fact",
    memory_edit: "Memory edit",
    lan_address: "LAN address",
    cross_chat: "Message to another chat",
    chat_approval: "Chat approval",
    activity_draft: "New activity",
    activity_level: "Let a chat hear more",
    reminder: "Imported reminder",
    desktop_task: "Desktop task",
    job: "Scheduled job",
  };
  const ICONS: Record<string, Component> = {
    soul_edit: Sparkles,
    skill: WandSparkles,
    plugin: Puzzle,
    memory_fact: Lightbulb,
    memory_edit: NotebookPen,
    lan_address: Network,
    cross_chat: Send,
    activity_draft: Radio,
    activity_level: Lightbulb,
    reminder: Bell,
    desktop_task: Monitor,
    job: CalendarClock,
  };
  const MEMORY_KINDS = new Set(["memory_edit", "memory_fact"]);
  // What other chats may know (PAC): each is a sentence chats would hear, so each gets its own answer and Approve all
  // never takes one; the proposal decide route sends each through its own commit path.
  const ACTIVITY_KINDS = new Set(["activity_draft", "activity_level"]);

  /** Which Google service a pending approval belongs to, for its subtitle. */
  function googleService(action: string): string {
    if (action.startsWith("calendar_")) return "Google Calendar";
    if (action.startsWith("doc_")) return "Google Docs";
    if (action.startsWith("sheet_")) return "Google Sheets";
    if (action === "booking_confirm") return "Booking";
    return "Gmail";
  }

  type Proposal = Extract<WaitingCard, { type: "proposal" }>;
  type Imported = Extract<WaitingCard, { type: "import" }>;

  const page = new WorkPage<WaitingData>("/api/waiting");
  const wide = new MediaQuery("(min-width: 640px)");
  let filtering = $state(false); // the phone's filter popover is open
  let kind = $state("");
  let source = $state("");
  let deleting = $state<WaitingData["settled"][number] | null>(null);
  let confirmAll = $state(false);
  let results = $state<Outcome[] | null>(null);
  let pending = $state<Record<string, string>>({}); // what Approve all left pending, by id, with why
  let editingJob = $state<string | null>(null);

  // A link may name one proposal (?proposal=<id>, from a Telegram notice): select its card in place, or its line
  // under Settled once decided. An import's card answers for each of its facts.
  let linked = $state(linkedId("proposal")); // a link made before v0.9.2 names it by its number: the answer says its public id
  let gone = $state(false);
  let settledOpen = $state(false);
  const holds = (card: WaitingCard, id: string) => card.id === id || (card.type === "import" && card.facts.some((fact) => fact.id === id));
  onMount(async () => {
    await page.load(linked ? `?id=${linked}` : ""); // so a settled one older than the latest still comes
    if (linked === null || page.data === null) return;
    if (page.data.linked) linked = page.data.linked;
    const named = linked;
    const card = page.data.cards.find((item) => holds(item, named));
    if (card) reveal(`waiting-${card.type}-${card.id}`);
    else if (page.data.sending.some((item) => item.proposal_id === named)) {
      const sending = page.data.sending.find((item) => item.proposal_id === named)!;
      reveal(`waiting-send-${sending.id}`);
    } else if (page.data.settled.some((row) => row.id === named)) {
      settledOpen = true;
      reveal(`settled-${named}`);
    } else gone = true;
  });

  const filter = () => ({ kind, source });
  const reload = () => page.load(`?${new URLSearchParams({ kind, source })}`);

  const proposals = $derived((page.data?.cards ?? []).filter((card): card is Proposal => card.type === "proposal"));
  const imports = $derived((page.data?.cards ?? []).filter((card): card is Imported => card.type === "import"));
  const approvable = $derived(new Set(page.data?.approve_all_kinds ?? []));
  const memory = $derived(groupByNote(proposals.filter((card) => MEMORY_KINDS.has(card.kind)), (card) => approvable.has(card.kind)));
  const activity = $derived(proposals.filter((card) => ACTIVITY_KINDS.has(card.kind)));
  const others = $derived(proposals.filter((card) => !MEMORY_KINDS.has(card.kind) && !ACTIVITY_KINDS.has(card.kind)));
  const everyApprovable = $derived(proposals.filter((card) => approvable.has(card.kind)));
  // With every approvable item in one note's group, that group's own Approve all is the only one: the section's would
  // do the same thing from a second place.
  const soleGroup = $derived(memory.length === 1 && memory[0].group && memory[0].items.length === everyApprovable.length);
  const urgent = $derived((page.data?.desktop_permissions?.length ?? 0) + (page.data?.secret_requests?.length ?? 0));

  /** The revision each proposal on the page was shown with: a decision names that version (dom/review.py). */
  const revisionOf = (id: string) => proposals.find((card) => card.id === id)?.revision;

  /** Focus is nowhere in particular: on the page's body, as when the focused button left with its card. */
  const unplaced = () => document.activeElement === null || document.activeElement === document.body;
  /** Focus is in this card, or nowhere in particular. */
  const ours = (card: string) => unplaced() || !!document.getElementById(card)?.contains(document.activeElement);

  /** Before a decision on `card` is sent: the cards after it, in reading order, then those before it (nearest first),
   * for where focus goes once it leaves; and whether focus is the owner's to move (it is in this card, or nowhere). */
  function aim(card: string): { card: string; next: string[]; owned: boolean } {
    const cards = [...document.querySelectorAll<HTMLElement>("li[id^='waiting-']")].map((element) => element.id);
    const at = cards.indexOf(card);
    return { card, next: at < 0 ? cards : [...cards.slice(at + 1), ...cards.slice(0, at).reverse()], owned: ours(card) };
  }

  /**
   * Focus once a decision on a card is answered, so a keyboard or screen reader is never left on the page's body: the
   * card itself while it still waits (focus inside it stays put, unless it changed and needs reading again), its line
   * under Settled when it was settled some other way (in Telegram, or by a write whose answer was lost), else the card
   * that took its place, else the page's heading. Only when focus was in that card when it was sent and still is (or
   * left with it): an owner who moved on to something else while the answer was on its way keeps their place.
   */
  async function land({ card, next, owned }: ReturnType<typeof aim>, { settled = null, again = false }: { settled?: string | null; again?: boolean } = {}) {
    await tick();
    if (!owned || !ours(card)) return;
    const still = document.getElementById(card);
    if (still) return again || unplaced() ? reveal(card) : undefined;
    if (settled && page.data?.settled.some((row) => row.id === settled)) {
      settledOpen = true;
      return reveal(`settled-${settled}`);
    }
    const target = next.find((id) => document.getElementById(id));
    if (target) return reveal(target);
    document.querySelector<HTMLElement>("main h1")?.focus();
  }

  /**
   * Approve or reject the version on screen. Only the answer's records say what happened: `changed` decided nothing and
   * shows the current version, which needs its own review; one settled elsewhere shows how it was settled; a lost
   * answer reads the list again (WorkPage) rather than asking twice.
   */
  async function decide(id: string, approve: boolean) {
    if (editingJob === id) editingJob = null;
    const aimed = aim(`waiting-proposal-${id}`);
    const answer = await page.answer<{ approval?: string }>("/api/waiting/decide", { id, decision: approve ? "approve" : "reject", revision: revisionOf(id), ...filter() });
    const changed = answer?.approval === "changed";
    if (changed) pending[id] = "it changed since you looked. Review this version, then decide again.";
    else delete pending[id];
    await land(aimed, { settled: answer?.ok ? null : id, again: changed });
  }

  async function saveJob(id: string, fields: { title: string; instruction: string; queries: string[]; days: number; at: string }) {
    if (await page.write("/api/waiting/job/edit", { id, ...fields, ...filter() })) {
      editingJob = null;
    }
  }

  async function previewJob(id: string) {
    await page.write("/api/waiting/job/preview", { id, ...filter() });
  }

  async function makeJob(id: string) {
    const answer = await page.answer<{ job_id?: string }>("/api/waiting/reminder/to-job", { id, ...filter() });
    if (!answer?.job_id) return;
    if (kind === "reminder") kind = "";
    linked = answer.job_id;
    editingJob = answer.job_id;
    shell.refresh();
    reveal(`waiting-proposal-${answer.job_id}`);
  }

  /** Approve the named edits and facts, then name what became of each: approved ones leave the list. More than the
   * server takes at once go as several requests, oldest first, read as one answer. */
  async function approveAll(ids: string[]) {
    const titles = new Map(proposals.map((card) => [card.id, card.title]));
    const cap = page.data?.approve_all_max ?? ids.length;
    const answer = await page.batch((write) =>
      approveInBatches(ids, cap, (chunk) => write<ApproveAllResult>("/api/waiting/approve-all", { ids: chunk, revisions: Object.fromEntries(chunk.map((id) => [id, revisionOf(id)])), ...filter() })),
    );
    if (!answer) return;
    toast.show(answer.failed.length ? "error" : "ok", approveAllMessage(answer));
    results = outcomes(answer, titles);
    pending = problems(answer);
    shell.refresh();
  }

  function dismissResults() {
    results = null;
    pending = {};
  }

  /** Cancel a send. Only the answer says it was cancelled: one that went out meanwhile says so, and leaves the list. */
  async function cancelSend(id: number) {
    const aimed = aim(`waiting-send-${id}`);
    await page.write("/api/waiting/cancel-send", { id, ...filter() });
    await land(aimed);
  }

  async function decideDesktopPermission(id: number, decision: "once" | "always" | "session" | "invites" | "reject") {
    try {
      const revision = page.data?.desktop_permissions?.find((request) => request.id === id)?.revision;
      const res = await send<{ ok?: boolean; message: string }>("/api/access/decide", { id, decision, revision });
      // A refused decision (expired, already handled, always asked) comes back as ok: false.
      toast.show(res.ok === false ? "error" : "ok", res.message || "Saved.");
      await Promise.all([reload(), shell.refresh()]);
    } catch {
      // toast already shown
    }
  }

  async function cancelSecretRequest(id: string) {
    try {
      await send<{ ok: boolean }>("/api/secrets/request/cancel", { request_id: id });
      toast.show("ok", "Secret request cancelled.");
      await Promise.all([reload(), shell.refresh()]);
    } catch {
      // toast already shown
    }
  }
</script>

{#snippet heading(id: string, title: string, count: number, noun: string, info?: Snippet, action?: Snippet)}
  <div class="mb-3 flex flex-wrap items-end justify-between gap-x-4 gap-y-2">
    <div class="flex items-center gap-1.5">
      <h2 {id} class="text-lg font-semibold">{title}</h2>
      {#if info}{@render info()}{/if}
    </div>
    <div class="flex flex-wrap items-center gap-3">
      <p class="kicker">{String(count).padStart(2, "0")} {noun}</p>
      {#if action}{@render action()}{/if}
    </div>
  </div>
{/snippet}

{#snippet decideBar(id: string)}
  <Button disabled={page.busy} onclick={() => decide(id, true)}>Approve</Button>
  <Button variant="destructive" disabled={page.busy} onclick={() => decide(id, false)}>Reject</Button>
{/snippet}

{#snippet proposal(card: Proposal)}
  <li id={`waiting-proposal-${card.id}`} tabindex="-1" class={linked === card.id ? LINKED : "rounded-xl outline-none"}>
    <ReviewItem kind={KINDS[card.kind] ?? card.label} title={card.title} icon={ICONS[card.kind] ?? NotebookPen} id={card.id} problem={pending[card.id]}>
      {#if card.label !== KINDS[card.kind] && !ACTIVITY_KINDS.has(card.kind)}<p class="text-meta text-muted-foreground">{card.label}</p>{/if}
      {#if card.kind === "soul_edit" || card.kind === "memory_edit"}
        {#if card.diff?.length}<ScrollRegion label={`Changes in ${card.title}`}><DiffLines lines={card.diff} language="markdown" /></ScrollRegion>{/if}
      {:else if card.kind === "skill"}
        <p>{card.description}</p>
        <Code text={card.text ?? ""} language="markdown" focusable class="max-h-64 overflow-auto rounded-lg border bg-raised/50 p-3 text-[0.8rem] break-words whitespace-pre-wrap" />
        {#if card.diff?.length}<DiffLines lines={card.diff} language="markdown" />{/if}
      {:else if card.kind === "plugin"}
        <p>{card.description}</p>
        <Notices network={!!card.network} storage={!!card.storage} notices={page.data!.notices} storageOff />
        <TrialNote trial={card.test_run ?? null} pending />
      {:else if card.kind === "lan_address"}
        <p><code class="font-mono">{card.old}</code> → <code class="font-mono">{card.new}</code>{card.address_name ? ` (${card.address_name})` : ""}</p>
        {#if card.places?.length}<p>Used in {card.places.join(", ")}.</p>{/if}
        {#if card.macs?.length}<p class="text-muted-foreground">Device {card.macs.join(", ")}</p>{/if}
        <p class="text-muted-foreground">Dom uses the new address after his next restart.</p>
      {:else if card.kind === "desktop_task"}
        <pre class="max-h-64 overflow-auto rounded-lg border bg-raised/50 p-3 font-mono text-[0.8rem] break-words whitespace-pre-wrap">{card.text}</pre>
      {:else if card.kind === "cross_chat"}
        <pre class="max-h-64 overflow-auto rounded-lg border bg-raised/50 p-3 font-mono text-[0.8rem] break-words whitespace-pre-wrap">{card.text}</pre>
        <p>{card.reason}</p>
        <p class="text-muted-foreground">
          {#if card.opener}
            {card.opener.leak} · Expires in 2 h · Goes out only if nobody writes there first
          {:else}
            {card.leak_score == null ? "Leak check unavailable" : `Leak score ${card.leak_score}/3`} · Expires in 2 h
          {/if}
        </p>
      {:else if card.kind === "activity_draft"}
        <p class="break-words font-medium">{card.text}.</p>
        <p class="text-muted-foreground">
          {card.new_family
            ? "A new kind of activity: the chats you've turned on would hear it as soon as you approve it."
            : `Under "${(card.family ?? "").replace(/_/g, " ")}". No chat hears it until you allow it per chat; meanwhile they hear the general sentence.`}
        </p>
      {:else if card.kind === "activity_level"}
        <p class="text-muted-foreground">You told them yourself on 2 different days. Nothing loosens until you tap Allow; Not now keeps it away for 60 days.</p>
      {:else if card.kind === "reminder"}
        <ReminderDetail
          text={card.text}
          canApprove={card.can_approve !== false}
          unavailable={card.unavailable}
          held={card.held}
          canMakeJob={Boolean(card.can_make_job)}
          busy={page.busy}
          onmakejob={() => makeJob(card.id)}
        />
      {:else if card.kind === "job"}
        <JobDetail
          {card}
          editing={editingJob === card.id}
          busy={page.busy}
          sleepHours={page.data?.sleep_hours}
          onsave={(fields) => saveJob(card.id, fields)}
          oncancel={() => (editingJob = null)}
        />
      {:else}
        <p class="break-words">{card.text}</p>
      {/if}
      {#snippet actions()}
        {#if card.kind === "plugin"}
          <Button href={card.review} variant="secondary">Review code</Button>
        {:else if card.kind === "activity_draft"}
          <Button disabled={page.busy} onclick={() => decide(card.id, true)}>Approve</Button>
          <Button variant="outline" href="/app/memory/activities#activities-waiting">Edit wording</Button>
          <Button variant="destructive" disabled={page.busy} onclick={() => decide(card.id, false)}>Reject</Button>
        {:else if card.kind === "activity_level"}
          <Button disabled={page.busy} onclick={() => decide(card.id, true)}>Allow</Button>
          <Button variant="outline" disabled={page.busy} onclick={() => decide(card.id, false)}>Not now</Button>
        {:else if card.kind === "reminder" && !card.can_approve}
          <Button variant="outline" disabled={page.busy} onclick={() => decide(card.id, false)}>Dismiss</Button>
        {:else if card.kind === "reminder" && card.held}
          <Button disabled={page.busy} onclick={() => decide(card.id, true)}>Send as written</Button>
          <Button variant="destructive" disabled={page.busy} onclick={() => decide(card.id, false)}>Dismiss</Button>
        {:else if card.kind === "job"}
          {#if editingJob !== card.id}
            <Button disabled={page.busy || !card.can_approve} onclick={() => decide(card.id, true)}>Approve</Button>
            <Button variant="secondary" disabled={page.busy || !card.jobs_enabled} onclick={() => previewJob(card.id)}>Preview</Button>
            <Button variant="outline" disabled={page.busy} onclick={() => (editingJob = card.id)}>Edit</Button>
          {/if}
          <Button variant="destructive" disabled={page.busy} onclick={() => decide(card.id, false)}>Reject</Button>
        {:else}
          {@render decideBar(card.id)}
        {/if}
      {/snippet}
    </ReviewItem>
  </li>
{/snippet}

<!-- Kind and Source: side by side from a small tablet up; on a phone one filter glyph in the header's row, with a dot
     while either narrows the list, opening both. Only one of them is mounted, so their ids stay unique. -->
{#snippet filterFields(data: WaitingData)}
  <div class="grid gap-1.5">
    <Label for="waiting-kind">Kind</Label>
    <NativeSelect id="waiting-kind" bind:value={kind} onchange={reload}>
      <option value="">All kinds</option>
      {#each data.kinds as item (item)}<option value={item}>{KINDS[item] ?? item}</option>{/each}
    </NativeSelect>
  </div>
  <div class="grid gap-1.5">
    <Label for="waiting-source">Source</Label>
    <NativeSelect id="waiting-source" bind:value={source} onchange={reload}>
      <option value="">All sources</option>
      {#each data.sources as item (item)}<option value={item}>{data.source_labels?.[item] ?? item}</option>{/each}
    </NativeSelect>
  </div>
{/snippet}

<PageHeader kicker="For you" title="Waiting for you" subtitle="Everything Dom won't do until you say so.">
  {#snippet aside()}
    {#if page.data?.sources.length && !wide.current}
      {@const data = page.data}
      {@const label = kind || source ? "Filter what's waiting, filtered" : "Filter what's waiting"}
      <Popover.Root bind:open={filtering}>
        <Tooltip.Root disabled={filtering}>
          <Tooltip.Trigger>
            {#snippet child({ props: tip })}
              <Popover.Trigger>
                {#snippet child({ props })}
                  <button {...tipTrigger(tip, props)} type="button" aria-label={label} class={cn(buttonVariants({ variant: "outline", size: "icon" }), "relative")}>
                    <ListFilter aria-hidden="true" />
                    {#if kind || source}<span class="absolute -top-0.5 -right-0.5 size-2.5 rounded-full bg-signal ring-2 ring-background" aria-hidden="true"></span>{/if}
                  </button>
                {/snippet}
              </Popover.Trigger>
            {/snippet}
          </Tooltip.Trigger>
          <Tooltip.Content side="bottom">{label}</Tooltip.Content>
        </Tooltip.Root>
        <Popover.Portal>
          <Popover.Content
            side="bottom"
            align="end"
            sideOffset={6}
            collisionPadding={16}
            class="data-open:animate-in data-closed:animate-out data-closed:fade-out-0 data-open:fade-in-0 data-open:zoom-in-95 z-50 grid w-[min(20rem,calc(100vw-2rem))] gap-4 rounded-xl border bg-overlay p-4 text-foreground shadow-xl duration-(--motion-quick) outline-none motion-reduce:animate-none"
          >
            <div class="grid gap-4" role="group" aria-label="Filter what's waiting">{@render filterFields(data)}</div>
          </Popover.Content>
        </Popover.Portal>
      </Popover.Root>
    {/if}
  {/snippet}
</PageHeader>

{#if gone}<GoneNote text="That proposal is gone. It may have been deleted." ondismiss={() => (gone = false)} />{/if}

{#if page.data === null && page.failed}
  <StatusNote tone="error" title="Couldn't load what's waiting" detail={`Dom's dashboard answered: ${page.failed}.`}>
    <Button variant="outline" onclick={() => page.load()}>Try again</Button>
  </StatusNote>
{:else if page.data === null}
  <Skeleton shape="panels" />
{:else}
  {@const data = page.data}
  <div class="max-w-4xl">
    {#if data.sources.length && wide.current}
      <div class="mb-5 flex flex-wrap gap-4" role="group" aria-label="Filter what's waiting">{@render filterFields(data)}</div>
    {/if}

    {#if data.cards.length === 0 && data.chats.length === 0 && data.sending.length === 0 && urgent === 0}
      <StatusNote title="Nothing is waiting for you" detail="Proposals and approvals land here." />
      {#if results}<div class="mt-4"><ApproveResults outcomes={results} ondismiss={dismissResults} /></div>{/if}
    {:else}
      <p class="mb-6 text-sm text-muted-foreground" role="status">{queueSentence(data.decisions, data.automatic_sends)}.</p>

      {#if data.sending.length}
        <section aria-labelledby="waiting-sending" class="mb-8">
          {#snippet sendingInfo()}
            <InfoGlyph label="About sending soon">
              Dom drafted these while talking with you. Each goes out by itself when its time is up, unless you cancel it
              here or with the button in your DM.
            </InfoGlyph>
          {/snippet}
          {@render heading("waiting-sending", "Sending soon", data.sending.length, data.sending.length === 1 ? "message" : "messages", sendingInfo)}
          <ul class="grid gap-4" aria-labelledby="waiting-sending">
            {#each data.sending as item (item.id)}
              <li id={`waiting-send-${item.id}`} tabindex="-1" class="rounded-xl outline-none"><PendingSend {item} busy={page.busy} oncancel={cancelSend} ondue={reload} /></li>
            {/each}
          </ul>
        </section>
      {/if}

      {#if urgent}
        <section aria-labelledby="waiting-urgent" class="mb-8">
          {#snippet urgentInfo()}<InfoGlyph label="About requests">A desktop task or a Google action waits until you answer it.</InfoGlyph>{/snippet}
          {@render heading("waiting-urgent", "Holding up a task", urgent, urgent === 1 ? "request" : "requests", urgentInfo)}
          <ul class="grid gap-4" aria-labelledby="waiting-urgent">
            {#each data.desktop_permissions ?? [] as perm (perm.id)}
              <li>
                <ReviewItem
                  kind={perm.google ? "Google approval" : "Desktop permission"}
                  title={perm.action_label}
                  icon={perm.google ? CalendarCheck : Monitor}
                  tone="urgent"
                >
                  <p class="break-words text-muted-foreground">{perm.site || (perm.google ? googleService(perm.action) : perm.action === "guest_desktop" ? "Desktop for a chat" : "Desktop")}</p>
                  {#if perm.detail}
                    <ScrollRegion label={`Details of ${perm.action_label}`} class="max-h-48">
                      <p class="break-words whitespace-pre-line text-muted-foreground">{perm.detail}</p>
                    </ScrollRegion>
                  {/if}
                  {#if perm.task}
                    <p class="text-sm">
                      <a
                        href={deskTaskDeepLink(perm.task.id, perm.task.attempt)}
                        class="font-medium text-signal-strong underline underline-offset-2"
                      >
                        Inspect task #{perm.task.id}
                      </a>
                    </p>
                  {/if}
                  {#snippet actions()}
                    <Button disabled={page.busy} onclick={() => decideDesktopPermission(perm.id, "once")}>{perm.can_allow_session ? "Allow for today" : "Allow once"}</Button>
                    {#if perm.can_allow_session}
                      <Button variant="secondary" disabled={page.busy} onclick={() => decideDesktopPermission(perm.id, "session")}>Today + {perm.session_hours ?? 3}h screenshots</Button>
                    {:else if perm.action !== "guest_desktop" && perm.can_allow_always !== false}
                      <Button variant="secondary" disabled={page.busy} onclick={() => decideDesktopPermission(perm.id, "always")}>Allow always</Button>
                    {/if}
                    {#if perm.invitees?.length}
                      <Button variant="secondary" disabled={page.busy} onclick={() => decideDesktopPermission(perm.id, "invites")}>{invitesLabel(perm.invitees.length)}</Button>
                    {/if}
                    <Button variant="destructive" disabled={page.busy} onclick={() => decideDesktopPermission(perm.id, "reject")}>Reject</Button>
                  {/snippet}
                </ReviewItem>
              </li>
            {/each}
            {#each data.secret_requests ?? [] as sreq (sreq.id)}
              <li>
                <ReviewItem kind="Secret requested" title={sreq.label} icon={KeyRound} tone="urgent">
                  <p class="break-words">{sreq.reason}</p>
                  <p class="text-muted-foreground">
                    {sreq.target === "env" ? `Destination: .env variable ${sreq.target_key}` : sreq.target === "login" ? `Destination: saved login (${sreq.target_key || "site"})` : `Destination: encrypted store (${sreq.target_key})`}
                  </p>
                  {#snippet actions()}
                    <Button href={`/app/secret?id=${sreq.id}`}>Enter secret</Button>
                    <Button variant="destructive" disabled={page.busy} onclick={() => cancelSecretRequest(sreq.id)}>Cancel</Button>
                  {/snippet}
                </ReviewItem>
              </li>
            {/each}
          </ul>
        </section>
      {/if}

      {#if data.chats.length}
        <section aria-labelledby="waiting-chats" class="mb-8">
          {@render heading("waiting-chats", "New chats", data.chats.length, data.chats.length === 1 ? "chat" : "chats")}
          <ul class="grid gap-4" aria-labelledby="waiting-chats">
            {#each data.chats as chat (chat.id)}
              <li>
                <ReviewItem kind={chat.label} title={chat.title} icon={MessageSquarePlus}>
                  {#if chat.detail}<p class="text-muted-foreground">{chat.detail}</p>{/if}
                  {#if chat.first}<p class="text-muted-foreground">First message: {chat.first}</p>{/if}
                  {#snippet actions()}
                    <Button disabled={page.busy} onclick={() => page.write("/api/waiting/chat", { chat_id: chat.id, decision: "approve", ...filter() })}>Approve</Button>
                    <Button variant="destructive" disabled={page.busy} onclick={() => page.write("/api/waiting/chat", { chat_id: chat.id, decision: "ignore", ...filter() })}>Ignore</Button>
                  {/snippet}
                </ReviewItem>
              </li>
            {/each}
          </ul>
        </section>
      {/if}

      {#if memory.length || imports.length || results}
        {@const total = proposals.filter((card) => MEMORY_KINDS.has(card.kind)).length + imports.length}
        <section aria-labelledby="waiting-memory" class="mb-8">
          {#snippet memoryInfo()}
            <InfoGlyph label="About Approve all">
              Approve all covers the memory edits and facts on this page, oldest first, and merges each edit into its note
              as it is by then. Imports keep their own review below, and nothing that acts outside Dom is ever included.
            </InfoGlyph>
          {/snippet}
          {#snippet approveAllButton()}
            {#if everyApprovable.length > 1 && !soleGroup}
              <Button variant="secondary" size="sm" disabled={page.busy} onclick={() => (confirmAll = true)}>
                <CheckCheck data-icon="inline-start" aria-hidden="true" /> Approve all {everyApprovable.length} in Memory<span class="sr-only"> (every memory edit and fact)</span>
              </Button>
            {/if}
          {/snippet}
          {@render heading("waiting-memory", "Memory", total, "to review", memoryInfo, approveAllButton)}
          {#if results}<div class="mb-4"><ApproveResults outcomes={results} ondismiss={dismissResults} /></div>{/if}
          {#if total}
            <ul class="grid gap-4" aria-labelledby="waiting-memory">
              {#each memory as entry (entry.group ? `note:${entry.file}` : entry.item.id)}
                {#if entry.group}
                  <li><EditGroup file={entry.file} items={entry.items} busy={page.busy} problems={pending} {linked} ondecide={decide} onapproveall={approveAll} /></li>
                {:else}
                  {@render proposal(entry.item)}
                {/if}
              {/each}
              {#each imports as card (card.id)}
                <li id={`waiting-import-${card.id}`} tabindex="-1" class={linked !== null && holds(card, linked) ? LINKED : "rounded-xl outline-none"}>
                  <ImportReview
                    {card}
                    busy={page.busy}
                    ondecide={(decision, selected) => page.write("/api/waiting/import", { id: card.id, decision, selected, revisions: Object.fromEntries(card.facts.map((fact) => [fact.id, fact.revision])), ...filter() })}
                  />
                </li>
              {/each}
            </ul>
          {/if}
        </section>
      {/if}

      {#if activity.length}
        <section aria-labelledby="waiting-activity" class="mb-8">
          {#snippet activityInfo()}
            <InfoGlyph label="About activity sharing cards">
              Each is a sentence the chats you've turned on would hear, so each gets its own answer and Approve all never
              includes one. Allowing more is held behind its note in your DM, so you can still Undo it.
            </InfoGlyph>
          {/snippet}
          {#snippet activityLink()}
            <a href="/app/memory/activities" class="text-meta text-signal-strong underline underline-offset-2 hover:decoration-2">Activities</a>
          {/snippet}
          {@render heading("waiting-activity", "What other chats may know", activity.length, activity.length === 1 ? "to decide" : "to decide", activityInfo, activityLink)}
          <ul class="grid gap-4" aria-labelledby="waiting-activity">
            {#each activity as card (card.id)}{@render proposal(card)}{/each}
          </ul>
        </section>
      {/if}

      {#if others.length}
        <section aria-labelledby="waiting-others" class="mb-8">
          {#snippet othersInfo()}
            <InfoGlyph label="Why these are decided one at a time">
              Soul edits, skills, plugins, scheduled jobs, imported reminders, address changes and messages to other chats change how Dom works or act outside
              him, so each gets its own answer.
            </InfoGlyph>
          {/snippet}
          {@render heading("waiting-others", "One at a time", others.length, others.length === 1 ? "proposal" : "proposals", othersInfo)}
          <ul class="grid gap-4" aria-labelledby="waiting-others">
            {#each others as card (card.id)}{@render proposal(card)}{/each}
          </ul>
        </section>
      {/if}
    {/if}

    {#if data.settled.length}
      <details class="mt-8 rounded-xl border bg-surface px-4 py-3" bind:open={settledOpen}>
        <summary class="cursor-pointer font-medium">Settled ({data.settled.length})</summary>
        <ul class="mt-3 grid gap-2" aria-label="Settled proposals">
          {#each data.settled as row (row.id)}
            <li id={`settled-${row.id}`} tabindex="-1" class={cn("flex flex-wrap items-center gap-x-3 gap-y-2 border-t pt-2 outline-none first:border-t-0 first:pt-0", row.id === linked && "rounded-md ring-2 ring-signal/70")}>
              <div class="min-w-0 flex-1">
                <p class="flex flex-wrap items-center gap-2 text-sm font-medium">{row.label} <Badge variant={row.status === "approved" ? "secondary" : "outline"}>{row.outcome}</Badge></p>
                <p class="text-sm break-words text-muted-foreground">{row.title}</p>
              </div>
              <Button variant="destructive" size="sm" disabled={page.busy} aria-label={`Delete settled: ${row.title}`} onclick={() => (deleting = row)}>Delete</Button>
            </li>
          {/each}
        </ul>
      </details>
    {/if}
  </div>
{/if}

<Confirm
  bind:open={confirmAll}
  title={`Approve ${everyApprovable.length} memory edits and facts?`}
  description="Dom approves the ones on this page, oldest first, and merges each edit into its note as it is by then. Imports keep their own review. You'll see what became of each."
  keep="Not yet"
  action={`Approve ${everyApprovable.length}`}
  destructive={false}
  onconfirm={() => approveAll(everyApprovable.map((card) => card.id))}
/>
<Confirm
  bind:open={() => deleting !== null, (open) => !open && (deleting = null)}
  title="Delete this settled item?"
  description="A copy is saved to the deletion archive."
  keep="Keep it"
  action="Delete proposal"
  onconfirm={() => deleting && page.write("/api/waiting/delete", { id: deleting.id, expected: deleting.created_at, ...filter() })}
/>
