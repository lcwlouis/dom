<script lang="ts">
  import Bell from "@lucide/svelte/icons/bell";
  import CalendarCheck from "@lucide/svelte/icons/calendar-check";
  import CalendarClock from "@lucide/svelte/icons/calendar-clock";
  import CheckCheck from "@lucide/svelte/icons/check-check";
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import ChevronUp from "@lucide/svelte/icons/chevron-up";
  import Clock from "@lucide/svelte/icons/clock";
  import KeyRound from "@lucide/svelte/icons/key-round";
  import Lightbulb from "@lucide/svelte/icons/lightbulb";
  import ListFilter from "@lucide/svelte/icons/list-filter";
  import MessageSquarePlus from "@lucide/svelte/icons/message-square-plus";
  import Monitor from "@lucide/svelte/icons/monitor";
  import Network from "@lucide/svelte/icons/network";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import Puzzle from "@lucide/svelte/icons/puzzle";
  import Radio from "@lucide/svelte/icons/radio";
  import Send from "@lucide/svelte/icons/send";
  import Sparkles from "@lucide/svelte/icons/sparkles";
  import Trash2 from "@lucide/svelte/icons/trash-2";
  import TriangleAlert from "@lucide/svelte/icons/triangle-alert";
  import WandSparkles from "@lucide/svelte/icons/wand-sparkles";
  import { Popover } from "bits-ui";
  import { onMount, tick, type Component } from "svelte";
  import { MediaQuery } from "svelte/reactivity";
  import {
    invitesLabel,
    send,
    type ApproveAllResult,
    type PendingPermission,
    type PendingSecretRequest,
    type PendingSend,
    type WaitingCard,
    type WaitingData,
  } from "$lib/api";
  import Code from "$lib/components/code/Code.svelte";
  import GoneNote from "$lib/components/kit/GoneNote.svelte";
  import Inspect, { type InspectResult } from "$lib/components/kit/Inspect.svelte";
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import Panel from "$lib/components/kit/Panel.svelte";
  import Row, { type RowItem } from "$lib/components/kit/Row.svelte";
  import ScrollRegion from "$lib/components/kit/ScrollRegion.svelte";
  import StatusGlyph from "$lib/components/kit/StatusGlyph.svelte";
  import DiffLines from "$lib/components/memory/DiffLines.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import Notices from "$lib/components/system/Notices.svelte";
  import TrialNote from "$lib/components/system/TrialNote.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button, buttonVariants } from "$lib/components/ui/button";
  import { Label } from "$lib/components/ui/label";
  import ApproveResults from "$lib/components/waiting/ApproveResults.svelte";
  import {
    crossChatDecideOutcome,
    crossChatInspectEffect,
    crossChatInspectOrigin,
    crossChatRiskWarning,
    crossChatRowContext,
    destinationChat,
    holdReasonLines,
    messageKindLabel,
    previewText,
    settledOutcomeLabel,
    settledStatusOf,
  } from "$lib/components/waiting/cross-chat";
  import EditGroup from "$lib/components/waiting/EditGroup.svelte";
  import ImportReview from "$lib/components/waiting/ImportReview.svelte";
  import JobDetail from "$lib/components/waiting/JobDetail.svelte";
  import ReminderDetail from "$lib/components/waiting/ReminderDetail.svelte";
  import {
    approveAllMessage,
    approveInBatches,
    groupByNote,
    outcomes,
    problems,
    type Outcome,
  } from "$lib/components/waiting/review";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import { deskTaskDeepLink } from "$lib/components/work/build-inspector";
  import { linkedId, reveal } from "$lib/deep-link";
  import { queueSentence } from "$lib/queue";
  import { route } from "$lib/router.svelte";
  import { shell } from "$lib/shell.svelte";
  import { toast } from "$lib/toast.svelte";
  import { cn } from "$lib/utils";
  import { WorkPage } from "$lib/work.svelte";

  type Proposal = Extract<WaitingCard, { type: "proposal" }>;
  type Imported = Extract<WaitingCard, { type: "import" }>;
  type ChatRequest = WaitingData["chats"][number];
  type SettledRow = WaitingData["settled"][number];

  type Inspected =
    | { kind: "proposal"; id: string }
    | { kind: "import"; id: string }
    | { kind: "sending"; id: number }
    | { kind: "chat"; id: number }
    | { kind: "permission"; id: number }
    | { kind: "secret"; id: string };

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
  const ACTIVITY_KINDS = new Set(["activity_draft", "activity_level"]);

  function googleService(action: string): string {
    if (action.startsWith("calendar_")) return "Google Calendar";
    if (action.startsWith("doc_")) return "Google Docs";
    if (action.startsWith("sheet_")) return "Google Sheets";
    if (action === "booking_confirm") return "Booking";
    return "Gmail";
  }

  const page = new WorkPage<WaitingData>("/api/waiting");
  const wide = new MediaQuery("(min-width: 640px)");

  let filtering = $state(false);
  let kind = $state("");
  let source = $state("");
  let deleting = $state<SettledRow | null>(null);
  let confirmAll = $state(false);
  let results = $state<Outcome[] | null>(null);
  let pending = $state<Record<string, string>>({});
  let editingJob = $state<string | null>(null);

  let linked = $state<string | null>(linkedId("proposal", new URLSearchParams(route.search)));
  let gone = $state(false);
  let settledOpen = $state(false);
  let liveAnnouncement = $state("");
  let deliveryNotes = $state<Record<string, string>>({});

  // Inspect state
  let inspected = $state<Inspected | null>(null);
  let inspectOpen = $state(false);
  let inspectResult = $state<InspectResult | undefined>(undefined);
  let inspectProblem = $state("");
  let settledProposalId = $state<string | null>(null);
  let lastSettledId = $state<string | null>(null);
  let triggerRowId = $state<string | null>(null);

  // Snapshots keep the exact reviewed version (including revision) so a background refresh never approves unseen edits.
  let inspectedSnapshot = $state<{
    kind: string;
    title: string;
    origin?: string;
    quote?: string;
    effect?: string;
    revision?: string;
    proposal?: Proposal;
  } | null>(null);

  const holds = (card: WaitingCard, id: string) =>
    card.id === id || (card.type === "import" && card.facts.some((fact) => fact.id === id));

  const proposals = $derived((page.data?.cards ?? []).filter((card): card is Proposal => card.type === "proposal"));
  const imports = $derived((page.data?.cards ?? []).filter((card): card is Imported => card.type === "import"));
  const crossChat = $derived(proposals.filter((card) => card.kind === "cross_chat"));
  const otherProposals = $derived(proposals.filter((card) => card.kind !== "cross_chat"));
  const approvable = $derived(new Set(page.data?.approve_all_kinds ?? []));
  const memory = $derived(
    groupByNote(
      otherProposals.filter((card) => MEMORY_KINDS.has(card.kind)),
      (card) => approvable.has(card.kind),
    ),
  );
  const activity = $derived(otherProposals.filter((card) => ACTIVITY_KINDS.has(card.kind)));
  const others = $derived(
    otherProposals.filter((card) => !MEMORY_KINDS.has(card.kind) && !ACTIVITY_KINDS.has(card.kind)),
  );
  const everyApprovable = $derived(proposals.filter((card) => approvable.has(card.kind)));
  const soleGroup = $derived(
    memory.length === 1 && memory[0].group && memory[0].items.length === everyApprovable.length,
  );
  const activeBuilds = $derived(page.data?.active_builds ?? []);
  const urgent = $derived(
    (page.data?.desktop_permissions?.length ?? 0) + (page.data?.secret_requests?.length ?? 0),
  );
  const totalPending = $derived(
    (page.data?.cards.length ?? 0) +
      (page.data?.chats.length ?? 0) +
      (page.data?.sending.length ?? 0) +
      urgent,
  );

  const asOfClock = $derived.by(() => {
    if (!page.data?.as_of) return "earlier";
    const date = new Date(page.data.as_of);
    if (Number.isNaN(date.getTime())) return "earlier";
    return date.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  });

  /** Focus the interactive Row button inside a list item wrapper so Escape returns focus directly to that row. */
  async function revealRow(liId: string): Promise<void> {
    await tick();
    const wrapper = document.getElementById(liId);
    if (!wrapper) return;
    wrapper.scrollIntoView({
      block: "center",
      behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth",
    });
    const button = wrapper.querySelector<HTMLElement>("button, a[href]");
    (button ?? wrapper).focus({ preventScroll: true });
  }

  async function applyDeepLink(
    target: string | null,
    { fetchIfMissing = false, loadedOk = true }: { fetchIfMissing?: boolean; loadedOk?: boolean } = {},
  ) {
    gone = false;
    inspectOpen = false;
    inspected = null;
    inspectedSnapshot = null;
    inspectResult = undefined;
    inspectProblem = "";
    if (target === null) return;
    if (target === "") {
      gone = true;
      return;
    }
    if (fetchIfMissing) {
      kind = "";
      source = "";
      loadedOk = await page.load(`?id=${encodeURIComponent(target)}`);
    }
    if (!loadedOk || page.failed || !page.data) return;
    if (page.data.linked) {
      linked = page.data.linked;
    }
    const named = linked ?? target;
    const card = page.data.cards.find((item) => holds(item, named));
    if (card) {
      const liId = `waiting-${card.type}-${card.id}`;
      await revealRow(liId);
      if (card.type === "proposal") openProposal(card, liId);
      else openImport(card, liId);
      return;
    }
    const sending = page.data.sending.find((item) => item.proposal_id === named);
    if (sending) {
      const liId = `waiting-send-${sending.id}`;
      await revealRow(liId);
      openSending(sending, liId);
      return;
    }
    if (page.data.settled.some((row) => row.id === named)) {
      settledOpen = true;
      await reveal(`settled-${named}`);
      return;
    }
    gone = true;
  }

  let initialized = false;
  let lastSearch = route.search;

  onMount(async () => {
    const initial = linkedId("proposal", new URLSearchParams(route.search));
    linked = initial;
    if (initial) {
      kind = "";
      source = "";
    }
    const loadedOk = await page.load(initial ? `?id=${encodeURIComponent(initial)}` : "");
    initialized = true;
    if (initial !== null) await applyDeepLink(initial, { loadedOk });
  });

  // Keep deep-link selection working if the user navigates to another ?proposal= while already on Waiting.
  $effect(() => {
    const search = route.search;
    if (!initialized || search === lastSearch) return;
    lastSearch = search;
    const nextLinked = linkedId("proposal", new URLSearchParams(search));
    linked = nextLinked;
    void applyDeepLink(nextLinked, { fetchIfMissing: !!nextLinked });
  });

  // Restore focus cleanly if the trigger row left the DOM after settling while Inspect was open.
  let wasInspectOpen = false;
  $effect(() => {
    const nowOpen = inspectOpen;
    if (wasInspectOpen && !nowOpen) {
      const settledId = settledProposalId;
      const rowId = triggerRowId;
      settledProposalId = null;
      void (async () => {
        // Wait for the closing dialog's motion-calm transition (~220 ms) to finish unmounting before checking focus.
        const deadline = performance.now() + 500;
        while (performance.now() < deadline) {
          await new Promise((resolve) => requestAnimationFrame(resolve));
          if (!document.activeElement?.closest?.('[role="dialog"]')) break;
        }
        await tick();
        if (document.activeElement && document.activeElement !== document.body) return;
        if (settledId && document.getElementById(`settled-${settledId}`)) {
          await reveal(`settled-${settledId}`);
          return;
        }
        if (rowId) {
          const button = document.getElementById(rowId)?.querySelector<HTMLElement>("button, a[href]");
          if (button) {
            button.focus();
            return;
          }
        }
        const nextButton = document.querySelector<HTMLElement>("[data-waiting-row] button, [data-waiting-row] a[href]");
        if (nextButton) {
          nextButton.focus();
          return;
        }
        document.querySelector<HTMLElement>("main h1")?.focus();
      })();
    }
    wasInspectOpen = nowOpen;
  });

  const filter = () => ({ kind, source });
  const reload = () => page.load(`?${new URLSearchParams({ kind, source })}`);

  const revisionOf = (id: string) => proposals.find((card) => card.id === id)?.revision;

  function beginInspect(target: Inspected, liId: string, snapshot: typeof inspectedSnapshot) {
    inspected = target;
    triggerRowId = liId;
    inspectResult = undefined;
    inspectProblem = "";
    settledProposalId = null;
    inspectedSnapshot = snapshot;
    inspectOpen = true;
  }

  function snapshotForProposal(card: Proposal): NonNullable<typeof inspectedSnapshot> {
    if (card.kind === "cross_chat") {
      return {
        kind: card.opener ? "Held opener" : "Held message",
        title: card.title,
        origin: crossChatInspectOrigin(card),
        quote: card.text,
        effect: undefined,
        revision: card.revision,
        proposal: card,
      };
    }
    return {
      kind: KINDS[card.kind] ?? card.label,
      title: card.title,
      origin: card.label !== KINDS[card.kind] && !ACTIVITY_KINDS.has(card.kind) ? card.label : undefined,
      quote: card.kind === "memory_fact" ? card.text : undefined,
      effect: undefined,
      revision: card.revision,
      proposal: card,
    };
  }

  function openProposal(card: Proposal, liId = `waiting-proposal-${card.id}`) {
    editingJob = null;
    beginInspect({ kind: "proposal", id: card.id }, liId, snapshotForProposal(card));
  }

  function openImport(card: Imported, liId = `waiting-import-${card.id}`) {
    beginInspect({ kind: "import", id: card.id }, liId, {
      kind: "Imported memory",
      title: `Memory imported from ${card.service}`,
      origin: `${card.facts.length} ${card.facts.length === 1 ? "fact" : "facts"} waiting for your review`,
    });
  }

  function openSending(item: PendingSend, liId = `waiting-send-${item.id}`) {
    beginInspect({ kind: "sending", id: item.id }, liId, {
      kind: "Sending soon",
      title: `To ${item.title}`,
      origin: item.reason,
      quote: item.text,
      effect: "Goes out by itself when its undo window finishes, unless you cancel it first.",
    });
  }

  function openChat(chat: ChatRequest, liId = `waiting-chat-${chat.id}`) {
    beginInspect({ kind: "chat", id: chat.id }, liId, {
      kind: chat.label,
      title: chat.title,
      origin: chat.detail || undefined,
      quote: chat.first || undefined,
    });
  }

  function openPermission(perm: PendingPermission, liId = `waiting-perm-${perm.id}`) {
    beginInspect({ kind: "permission", id: perm.id }, liId, {
      kind: perm.google ? "Google approval" : "Desktop permission",
      title: perm.action_label,
      origin: perm.site || (perm.google ? googleService(perm.action) : perm.action === "guest_desktop" ? "Desktop for a chat" : "Desktop"),
    });
  }

  function openSecret(sreq: PendingSecretRequest, liId = `waiting-secret-${sreq.id}`) {
    beginInspect({ kind: "secret", id: sreq.id }, liId, {
      kind: "Secret requested",
      title: sreq.label,
      origin: sreq.reason,
    });
  }

  function announce(message: string) {
    liveAnnouncement = "";
    queueMicrotask(() => {
      liveAnnouncement = message;
    });
  }

  async function decideProposal(card: Proposal, approve: boolean) {
    if (editingJob === card.id) editingJob = null;
    const shownRevision = inspectedSnapshot?.proposal?.id === card.id ? inspectedSnapshot.revision : card.revision;
    const answer = await page.answer<{ approval?: string; delivery?: string | null; current?: Proposal | null }>(
      "/api/waiting/decide",
      {
        id: card.id,
        decision: approve ? "approve" : "reject",
        revision: shownRevision ?? card.revision,
        ...filter(),
      },
    );

    const settledRow = page.data?.settled.find((row) => row.id === card.id);
    const freshCard = answer?.current ?? proposals.find((item) => item.id === card.id);
    const stillPending = Boolean(freshCard);
    const reconcileFailed = Boolean(page.failed);
    const refusal = page.lastError && !page.lastError.lost ? page.lastError.message : null;

    if (card.kind === "cross_chat") {
      const outcome = crossChatDecideOutcome(answer, {
        settledRow,
        stillPending,
        reconcileFailed,
        refusal,
      });
      if (outcome.kind === "changed") {
        inspectProblem = outcome.message;
        pending[card.id] = outcome.message;
        if (freshCard) {
          inspectedSnapshot = snapshotForProposal(freshCard);
        }
        announce(`${card.title}: ${outcome.announcement}`);
        return;
      }
      if (outcome.kind === "problem") {
        inspectProblem = outcome.message;
        inspectResult = undefined;
        if (freshCard && answer === null && !refusal) {
          inspectedSnapshot = snapshotForProposal(freshCard);
        }
        announce(`${card.title}: ${outcome.announcement}`);
        return;
      }
      delete pending[card.id];
      inspectProblem = "";
      inspectResult = outcome.result;
      if (outcome.deliveryNote) {
        deliveryNotes = { ...deliveryNotes, [card.id]: outcome.deliveryNote };
      }
      if (settledRow) {
        settledOpen = true;
        settledProposalId = card.id;
        lastSettledId = card.id;
      }
      announce(`${card.title}: ${outcome.announcement}`);
      return;
    }

    const changed = answer?.approval === "changed";
    if (changed) {
      inspectProblem = "Changed since you looked. Review this version, then decide again.";
      pending[card.id] = "it changed since you looked. Review this version, then decide again.";
      if (freshCard) {
        inspectedSnapshot = snapshotForProposal(freshCard);
      }
      announce(`Changed since you looked: ${card.title}. Review again before deciding.`);
      return;
    }
    if (answer?.approval === "pending" || refusal) {
      const message = answer?.message || refusal || "Could not decide this item. It is still pending.";
      inspectProblem = message;
      inspectResult = undefined;
      announce(`${card.title}: ${message}`);
      return;
    }
    delete pending[card.id];
    inspectProblem = "";
    if (answer?.ok) {
      const text = answer.message || (approve ? "Approved." : "Rejected.");
      inspectResult = { tone: approve ? "ok" : "refused", text };
      if (settledRow) {
        settledOpen = true;
        settledProposalId = card.id;
        lastSettledId = card.id;
      }
      announce(`${card.title}: ${text}`);
    } else if (answer === null) {
      if (!reconcileFailed && settledRow) {
        const text = `Connection dropped. Dom's records show this was settled: ${settledOutcomeLabel(settledRow)}.`;
        inspectResult = { tone: "unknown", text };
        settledOpen = true;
        settledProposalId = card.id;
        lastSettledId = card.id;
        announce(text);
      } else if (!reconcileFailed && stillPending) {
        if (freshCard) inspectedSnapshot = snapshotForProposal(freshCard);
        const text = "No answer came back, and Dom's records show this item is still waiting. Decide again.";
        inspectProblem = text;
        inspectResult = undefined;
        announce(text);
      } else {
        const text = "Couldn't confirm what happened. Reload to check.";
        inspectResult = { tone: "unknown", text };
        announce(text);
      }
    } else if (settledRow) {
      const text = `Already settled: ${settledOutcomeLabel(settledRow)}.`;
      inspectResult = { tone: "unknown", text };
      settledOpen = true;
      settledProposalId = card.id;
      lastSettledId = card.id;
      announce(text);
    } else if (stillPending) {
      const text = answer.message || "Could not decide this item. It is still pending.";
      inspectProblem = text;
      inspectResult = undefined;
      announce(text);
    } else {
      inspectResult = { tone: "unknown", text: answer.message || "Already handled." };
      announce(inspectResult.text);
    }
  }

  async function saveJob(id: string, fields: { title: string; instruction: string; queries: string[]; days: number; at: string }) {
    if (await page.write("/api/waiting/job/edit", { id, ...fields, ...filter() })) {
      editingJob = null;
      const freshCard = proposals.find((item) => item.id === id);
      if (freshCard && inspected?.kind === "proposal" && inspected.id === id) {
        inspectedSnapshot = snapshotForProposal(freshCard);
      }
    }
  }

  async function previewJob(id: string) {
    if (await page.write("/api/waiting/job/preview", { id, ...filter() })) {
      const freshCard = proposals.find((item) => item.id === id);
      if (freshCard && inspected?.kind === "proposal" && inspected.id === id) {
        inspectedSnapshot = snapshotForProposal(freshCard);
      }
    }
  }

  async function makeJob(id: string) {
    const answer = await page.answer<{ job_id?: string }>("/api/waiting/reminder/to-job", { id, ...filter() });
    if (!answer?.job_id) return;
    if (kind === "reminder") kind = "";
    linked = answer.job_id;
    shell.refresh();
    const job = proposals.find((item) => item.id === answer.job_id);
    if (job) {
      openProposal(job, `waiting-proposal-${job.id}`);
    }
    editingJob = answer.job_id;
  }

  async function decideImport(card: Imported, decision: "all" | "selected" | "reject", selected: string[]) {
    const ok = await page.write("/api/waiting/import", {
      id: card.id,
      decision,
      selected,
      revisions: Object.fromEntries(card.facts.map((fact) => [fact.id, fact.revision])),
      ...filter(),
    });
    if (ok) {
      const text = decision === "reject" ? "Import rejected." : "Import saved.";
      inspectResult = { tone: decision === "reject" ? "refused" : "ok", text };
      announce(text);
    }
  }

  async function approveAll(ids: string[]) {
    const titles = new Map(proposals.map((card) => [card.id, card.title]));
    const cap = page.data?.approve_all_max ?? ids.length;
    const answer = await page.batch((write) =>
      approveInBatches(ids, cap, (chunk) =>
        write<ApproveAllResult>("/api/waiting/approve-all", {
          ids: chunk,
          revisions: Object.fromEntries(chunk.map((id) => [id, revisionOf(id)])),
          ...filter(),
        }),
      ),
    );
    if (!answer) return;
    const message = approveAllMessage(answer);
    toast.show(answer.failed.length ? "error" : "ok", message);
    results = outcomes(answer, titles);
    pending = problems(answer);
    announce(message);
    shell.refresh();
  }

  function dismissResults() {
    results = null;
    pending = {};
  }

  async function cancelSend(item: PendingSend) {
    const answer = await page.answer("/api/waiting/cancel-send", { id: item.id, ...filter() });
    if (answer === null) {
      const still = page.data?.sending.some((row) => row.id === item.id);
      const text = still ? "No answer came back from Dom. This send is still queued." : "No answer came back from Dom. It is no longer in Sending soon.";
      inspectResult = { tone: "unknown", text };
      announce(text);
      return;
    }
    const text = answer.message || (answer.ok ? "Cancelled. Nothing was sent." : "Too late: it was already sent.");
    inspectResult = { tone: answer.ok ? "ok" : "unknown", text };
    announce(text);
  }

  async function decideChat(chat: ChatRequest, decision: "approve" | "ignore") {
    const answer = await page.answer("/api/waiting/chat", { chat_id: chat.id, decision, ...filter() });
    if (answer?.ok) {
      const text = answer.message || (decision === "approve" ? "Chat approved." : "Chat ignored.");
      inspectResult = { tone: decision === "approve" ? "ok" : "refused", text };
      announce(text);
    } else if (answer === null) {
      inspectResult = { tone: "unknown", text: "No answer came back from Dom." };
      announce("No answer came back from Dom.");
    }
  }

  async function decideDesktopPermission(
    perm: PendingPermission,
    decision: "once" | "always" | "session" | "invites" | "reject",
  ) {
    try {
      const res = await send<{ ok?: boolean; message: string }>("/api/access/decide", {
        id: perm.id,
        decision,
        revision: perm.revision,
      });
      const ok = res.ok !== false;
      const text = res.message || "Saved.";
      toast.show(ok ? "ok" : "error", text);
      inspectResult = { tone: decision === "reject" ? "refused" : ok ? "ok" : "unknown", text };
      announce(text);
      await Promise.all([reload(), shell.refresh()]);
    } catch {
      // toast already shown
    }
  }

  async function cancelSecretRequest(sreq: PendingSecretRequest) {
    try {
      await send<{ ok: boolean }>("/api/secrets/request/cancel", { request_id: sreq.id });
      const text = "Secret request cancelled.";
      toast.show("ok", text);
      inspectResult = { tone: "refused", text };
      announce(text);
      await Promise.all([reload(), shell.refresh()]);
    } catch {
      // toast already shown
    }
  }

  const activeProposal = $derived(
    inspected?.kind === "proposal"
      ? (inspectedSnapshot?.proposal ?? proposals.find((card) => card.id === inspected!.id))
      : undefined,
  );
  const crossChatWarning = $derived(
    activeProposal?.kind === "cross_chat" ? crossChatRiskWarning(activeProposal) : null,
  );
  const activeImport = $derived(
    inspected?.kind === "import" ? imports.find((card) => card.id === inspected!.id) : undefined,
  );
  const activeSending = $derived(
    inspected?.kind === "sending" ? page.data?.sending.find((item) => item.id === inspected!.id) : undefined,
  );
  const activeChat = $derived(
    inspected?.kind === "chat" ? page.data?.chats.find((item) => item.id === inspected!.id) : undefined,
  );
  const activePerm = $derived(
    inspected?.kind === "permission"
      ? page.data?.desktop_permissions?.find((item) => item.id === inspected!.id)
      : undefined,
  );
  const activeSecret = $derived(
    inspected?.kind === "secret"
      ? page.data?.secret_requests?.find((item) => item.id === inspected!.id)
      : undefined,
  );

  function crossChatRowItem(card: Proposal): RowItem {
    return {
      ref: card.id,
      title: card.title,
      context: crossChatRowContext(card),
      icon: Send,
      tone: "attention",
    };
  }

  function proposalRowItem(card: Proposal): RowItem {
    let context = card.label !== KINDS[card.kind] && !ACTIVITY_KINDS.has(card.kind) ? card.label : undefined;
    if (!context && card.text) context = previewText(card.text, 76);
    if (card.kind === "lan_address" && card.old && card.new) context = `${card.old} → ${card.new}`;
    if (card.kind === "job" && card.schedule) context = card.schedule;
    return {
      ref: card.id,
      title: card.title,
      context,
      icon: ICONS[card.kind] ?? NotebookPen,
      tone: card.kind === "memory_edit" || card.kind === "memory_fact" ? "green" : "attention",
    };
  }

  const panelState = $derived.by(() => {
    if (page.data !== null && page.failed) {
      return { kind: "stale" as const, asOf: asOfClock, detail: "Refresh before approving." };
    }
    return undefined;
  });
</script>

{#snippet filterFields(data: WaitingData)}
  <div class="grid gap-1.5">
    <Label for="waiting-kind">Kind</Label>
    <NativeSelect id="waiting-kind" class="min-h-11" bind:value={kind} onchange={reload}>
      <option value="">All kinds</option>
      {#each data.kinds as item (item)}<option value={item}>{KINDS[item] ?? item}</option>{/each}
    </NativeSelect>
  </div>
  <div class="grid gap-1.5">
    <Label for="waiting-source">Source</Label>
    <NativeSelect id="waiting-source" class="min-h-11" bind:value={source} onchange={reload}>
      <option value="">All sources</option>
      {#each data.sources as item (item)}<option value={item}>{data.source_labels?.[item] ?? item}</option>{/each}
    </NativeSelect>
  </div>
{/snippet}

<PageHeader kicker="For you" title="Waiting for you" subtitle="Everything Dom won't do until you say so." />

<LookScope class="@container grid min-w-0 gap-4 pb-[calc(2rem+env(safe-area-inset-bottom))]">
  <p data-waiting-live="" class="sr-only" aria-live="polite">{liveAnnouncement}</p>

  {#if gone}
    <GoneNote text="That proposal is gone. It may have been deleted." ondismiss={() => (gone = false)} />
  {/if}

  {#if page.data === null && page.failed}
    <Panel
      id="waiting-error"
      title="Waiting for you"
      state={{
        kind: "error",
        title: "Couldn't load what's waiting",
        detail: `Dom's dashboard answered: ${page.failed}.`,
        retry: () => page.load(),
      }}
    />
  {:else if page.data === null}
    <Panel id="waiting-loading" title="Waiting for you" state={{ kind: "loading" }} />
  {:else}
    {@const data = page.data}

    {#if totalPending || kind || source || page.failed}
      <div class="flex flex-wrap items-end justify-between gap-4">
        <div class="flex flex-wrap items-center gap-3">
          {#if totalPending}
            <p class="text-sm text-muted-foreground" role="status">{queueSentence(data.decisions, data.automatic_sends)}.</p>
          {/if}
          {#if page.failed}
            <Button variant="outline" class="min-h-11 shrink-0" disabled={page.busy} onclick={reload}>Refresh</Button>
          {/if}
        </div>

        {#if data.sources.length || kind || source}
          {#if wide.current}
            <div class="flex flex-wrap gap-3" role="group" aria-label="Filter what's waiting">
              {@render filterFields(data)}
            </div>
          {:else}
            {@const label = kind || source ? "Filter what's waiting, filtered" : "Filter what's waiting"}
            <Popover.Root bind:open={filtering}>
              <Popover.Trigger>
                {#snippet child({ props })}
                  <button
                    {...props}
                    type="button"
                    aria-label={label}
                    class={cn(buttonVariants({ variant: "outline", size: "icon" }), "relative size-11")}
                  >
                    <ListFilter aria-hidden="true" />
                    {#if kind || source}
                      <span class="absolute -top-0.5 -right-0.5 size-2.5 rounded-full bg-look-attention ring-2 ring-surface" aria-hidden="true"></span>
                    {/if}
                  </button>
                {/snippet}
              </Popover.Trigger>
              <Popover.Portal>
                <Popover.Content
                  data-look="new"
                  side="bottom"
                  align="end"
                  sideOffset={6}
                  collisionPadding={16}
                  class="z-50 grid w-[min(20rem,calc(100vw-2rem))] gap-4 rounded-xl border bg-overlay p-4 text-foreground shadow-xl outline-none"
                >
                  <div class="grid gap-4" role="group" aria-label="Filter what's waiting">{@render filterFields(data)}</div>
                </Popover.Content>
              </Popover.Portal>
            </Popover.Root>
          {/if}
        {/if}
      </div>
    {/if}
    {#if totalPending === 0 && activeBuilds.length === 0}
      <div id="waiting-empty" class="rounded-xl border bg-surface px-4 py-5" role="status">
        <p class="font-medium">{kind || source ? "Nothing matches these filters" : "Nothing is waiting for you"}</p>
        {#if kind || source}
          <Button variant="outline" size="sm" class="mt-2" onclick={() => { kind = source = ""; reload(); }}>Clear filters</Button>
        {:else}
          <p class="mt-1 text-sm text-muted-foreground">Proposals and approvals land here.</p>
        {/if}
      </div>
      {#if results}<ApproveResults outcomes={results} ondismiss={dismissResults} />{/if}
    {:else}
      {#if activeBuilds.length}
        <Panel id="waiting-active-builds" title="Running builds" count={activeBuilds.length} what="running" state={panelState}>
          <ul class="divide-y" aria-labelledby="waiting-active-builds">
            {#each activeBuilds as build (build.id)}
              <li id={`waiting-build-${build.id}`} data-waiting-row="">
                <Row
                  item={{
                    ref: `build-${build.id}`,
                    title: build.brief,
                    context: `${build.headline} · Attempt ${build.attempt}`,
                    icon: Monitor,
                    tone: build.status === "waiting_owner" ? "attention" : undefined,
                    href: deskTaskDeepLink(build.id, build.attempt),
                  }}
                />
              </li>
            {/each}
          </ul>
        </Panel>
      {/if}
      {#if crossChat.length}
        <Panel id="waiting-cross-chat" title="Messages to other chats" count={crossChat.length} what="held" state={panelState}>
          <ul class="divide-y" aria-labelledby="waiting-cross-chat">
            {#each crossChat as card (card.id)}
              <li id={`waiting-proposal-${card.id}`} data-waiting-row="">
                <Row
                  item={crossChatRowItem(card)}
                  selected={linked === card.id}
                  disabled={page.busy}
                  onopen={() => openProposal(card)}
                />
              </li>
            {/each}
          </ul>
        </Panel>
      {/if}

      {#if data.sending.length}
        <Panel id="waiting-sending" title="Sending soon" count={data.sending.length} what="sending soon" state={panelState}>
          <ul class="divide-y" aria-labelledby="waiting-sending">
            {#each data.sending as item (item.id)}
              <li id={`waiting-send-${item.id}`} data-waiting-row="">
                <Row
                  item={{
                    ref: `send-${item.id}`,
                    title: `To ${item.title}`,
                    context: `“${previewText(item.text, 76)}” · ${item.seconds_left === null ? "Waiting for preview" : `Sends in ${item.seconds_left} s`}`,
                    icon: Clock,
                    tone: "attention",
                  }}
                  selected={linked === item.proposal_id}
                  disabled={page.busy}
                  onopen={() => openSending(item)}
                />
              </li>
            {/each}
          </ul>
        </Panel>
      {/if}

      {#if urgent}
        <Panel id="waiting-urgent" title="Holding up a task" count={urgent} what="urgent" state={panelState}>
          <ul class="divide-y" aria-labelledby="waiting-urgent">
            {#each data.desktop_permissions ?? [] as perm (perm.id)}
              <li id={`waiting-perm-${perm.id}`} data-waiting-row="">
                <Row
                  item={{
                    ref: `perm-${perm.id}`,
                    title: perm.action_label,
                    context: perm.site || (perm.google ? googleService(perm.action) : "Desktop"),
                    icon: perm.google ? CalendarCheck : Monitor,
                    tone: "attention",
                  }}
                  disabled={page.busy}
                  onopen={() => openPermission(perm)}
                />
              </li>
            {/each}
            {#each data.secret_requests ?? [] as sreq (sreq.id)}
              <li id={`waiting-secret-${sreq.id}`} data-waiting-row="">
                <Row
                  item={{
                    ref: `secret-${sreq.id}`,
                    title: sreq.label,
                    context: sreq.reason,
                    icon: KeyRound,
                    tone: "attention",
                  }}
                  disabled={page.busy}
                  onopen={() => openSecret(sreq)}
                />
              </li>
            {/each}
          </ul>
        </Panel>
      {/if}

      {#if data.chats.length}
        <Panel id="waiting-chats" title="New chats" count={data.chats.length} what="pending" state={panelState}>
          <ul class="divide-y" aria-labelledby="waiting-chats">
            {#each data.chats as chat (chat.id)}
              <li id={`waiting-chat-${chat.id}`} data-waiting-row="">
                <Row
                  item={{
                    ref: `chat-${chat.id}`,
                    title: chat.title,
                    context: [chat.label, chat.detail].filter(Boolean).join(" · "),
                    icon: MessageSquarePlus,
                    tone: "access",
                  }}
                  disabled={page.busy}
                  onopen={() => openChat(chat)}
                />
              </li>
            {/each}
          </ul>
        </Panel>
      {/if}

      {#if memory.length || imports.length || results}
        {@const total = otherProposals.filter((card) => MEMORY_KINDS.has(card.kind)).length + imports.length}
        <Panel id="waiting-memory" title="Memory" count={total} what="to review" state={panelState}>
          {#if everyApprovable.length > 1 && !soleGroup}
            <div class="flex justify-end border-b py-3">
              <Button variant="secondary" class="min-h-11" disabled={page.busy} onclick={() => (confirmAll = true)}>
                <CheckCheck class="size-4" aria-hidden="true" /> Approve all {everyApprovable.length} in Memory
              </Button>
            </div>
          {/if}
          {#if results}<div class="py-3"><ApproveResults outcomes={results} ondismiss={dismissResults} /></div>{/if}
          {#if total}
            <ul class="divide-y" aria-labelledby="waiting-memory">
              {#each memory as entry (entry.group ? `note:${entry.file}` : entry.item.id)}
                {#if entry.group}
                  <li class="py-3">
                    <EditGroup
                      file={entry.file}
                      items={entry.items}
                      busy={page.busy}
                      problems={pending}
                      {linked}
                      ondecide={async (id, approve) => {
                        const card = proposals.find((item) => item.id === id);
                        if (card) await decideProposal(card, approve);
                      }}
                      onapproveall={approveAll}
                    />
                  </li>
                {:else}
                  <li id={`waiting-proposal-${entry.item.id}`} data-waiting-row="">
                    <Row
                      item={proposalRowItem(entry.item)}
                      selected={linked === entry.item.id}
                      disabled={page.busy}
                      onopen={() => openProposal(entry.item)}
                    />
                  </li>
                {/if}
              {/each}
              {#each imports as card (card.id)}
                <li id={`waiting-import-${card.id}`} data-waiting-row="">
                  <Row
                    item={{
                      ref: card.id,
                      title: `Memory imported from ${card.service}`,
                      context: `${card.facts.length} ${card.facts.length === 1 ? "fact" : "facts"} to review`,
                      icon: Lightbulb,
                      tone: "green",
                    }}
                    selected={linked !== null && holds(card, linked)}
                    disabled={page.busy}
                    onopen={() => openImport(card)}
                  />
                </li>
              {/each}
            </ul>
          {/if}
        </Panel>
      {/if}

      {#if activity.length}
        <Panel id="waiting-activity" title="What other chats may know" count={activity.length} what="to decide" action={{ label: "Activities", href: "/app/memory/activities" }} state={panelState}>
          <ul class="divide-y" aria-labelledby="waiting-activity">
            {#each activity as card (card.id)}
              <li id={`waiting-proposal-${card.id}`} data-waiting-row="">
                <Row
                  item={proposalRowItem(card)}
                  selected={linked === card.id}
                  disabled={page.busy}
                  onopen={() => openProposal(card)}
                />
              </li>
            {/each}
          </ul>
        </Panel>
      {/if}

      {#if others.length}
        <Panel id="waiting-others" title="One at a time" count={others.length} what="proposals" state={panelState}>
          <ul class="divide-y" aria-labelledby="waiting-others">
            {#each others as card (card.id)}
              <li id={`waiting-proposal-${card.id}`} data-waiting-row="">
                <Row
                  item={proposalRowItem(card)}
                  selected={linked === card.id}
                  disabled={page.busy}
                  onopen={() => openProposal(card)}
                />
              </li>
            {/each}
          </ul>
        </Panel>
      {/if}
    {/if}

    {#if data.settled.length}
      <section class="rounded-xl border bg-surface px-3" aria-label="Settled">
        <div class="py-2">
          <Button
            variant="ghost"
            class="min-h-11 w-full justify-between"
            aria-expanded={settledOpen}
            aria-controls="waiting-settled-list"
            onclick={() => (settledOpen = !settledOpen)}
          >
            <span id="waiting-settled">Settled ({data.settled.length})</span>
            {#if settledOpen}<ChevronUp class="size-4" aria-hidden="true" />{:else}<ChevronDown class="size-4" aria-hidden="true" />{/if}
          </Button>
        </div>
        {#if settledOpen}
          <ul id="waiting-settled-list" class="divide-y border-t" aria-label="Settled proposals">
            {#each data.settled as row (row.id)}
              {@const deliveryNote = deliveryNotes[row.id]}
              <li
                id={`settled-${row.id}`}
                tabindex="-1"
                class={cn(
                  "flex flex-wrap items-center justify-between gap-3 py-3 outline-none",
                  (row.id === linked || row.id === lastSettledId) && "rounded-xl bg-look-selected/45 px-3",
                )}
              >
                <div class="min-w-0 flex-1 space-y-1">
                  <div class="flex flex-wrap items-center gap-2 text-sm font-medium">
                    <StatusGlyph status={settledStatusOf(row, deliveryNote)} />
                    <span>{row.label}</span>
                    <Badge variant={row.status === "approved" ? "secondary" : "outline"}>{settledOutcomeLabel(row, deliveryNote)}</Badge>
                  </div>
                  <p class="text-sm break-words text-muted-foreground">{row.title}</p>
                </div>
                <Button
                  variant="outline"
                  class="min-h-11 min-w-11 shrink-0"
                  disabled={page.busy}
                  aria-label={`Delete settled: ${row.title}`}
                  onclick={() => (deleting = row)}
                >
                  <Trash2 class="size-4" aria-hidden="true" /> Delete
                </Button>
              </li>
            {/each}
          </ul>
        {/if}
      </section>
    {/if}
  {/if}

  {#if inspected && inspectedSnapshot}
    {#snippet inspectActions({ blocked }: { blocked: boolean })}
      {#if activeProposal?.kind === "cross_chat"}
        <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, false)}>Refuse</Button>
        <Button class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, true)}>Approve</Button>
      {:else if activeProposal?.kind === "plugin"}
        <Button href={activeProposal.review} variant="secondary" class="min-h-11">Review code</Button>
        <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, false)}>Reject</Button>
        <Button class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, true)}>Approve</Button>
      {:else if activeProposal?.kind === "activity_draft"}
        <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, false)}>Reject</Button>
        <Button variant="outline" class="min-h-11" href="/app/memory/activities#activities-waiting">Edit wording</Button>
        <Button class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, true)}>Approve</Button>
      {:else if activeProposal?.kind === "activity_level"}
        <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, false)}>Not now</Button>
        <Button class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, true)}>Allow</Button>
      {:else if activeProposal?.kind === "reminder" && !activeProposal.can_approve}
        <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, false)}>Dismiss</Button>
      {:else if activeProposal?.kind === "reminder" && activeProposal.held}
        <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, false)}>Dismiss</Button>
        <Button class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, true)}>Send as written</Button>
      {:else if activeProposal?.kind === "job"}
        <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, false)}>Reject</Button>
        {#if editingJob !== activeProposal.id}
          <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => (editingJob = activeProposal.id)}>Edit</Button>
          <Button variant="secondary" class="min-h-11" disabled={blocked || page.busy || !activeProposal.jobs_enabled} onclick={() => previewJob(activeProposal.id)}>Preview</Button>
          <Button class="min-h-11" disabled={blocked || page.busy || !activeProposal.can_approve} onclick={() => decideProposal(activeProposal, true)}>Approve</Button>
        {/if}
      {:else if activeProposal}
        <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, false)}>Reject</Button>
        <Button class="min-h-11" disabled={blocked || page.busy} onclick={() => decideProposal(activeProposal, true)}>Approve</Button>
      {:else if activeSending}
        <!-- Cancelling a scheduled send stays askable even when stale, since it can only stop a send. -->
        <Button variant="outline" class="min-h-11" disabled={page.busy || activeSending.seconds_left === 0} onclick={() => cancelSend(activeSending)}>Cancel send</Button>
      {:else if activeChat}
        <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideChat(activeChat, "ignore")}>Ignore</Button>
        <Button class="min-h-11" disabled={blocked || page.busy} onclick={() => decideChat(activeChat, "approve")}>Approve</Button>
      {:else if activePerm}
        <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideDesktopPermission(activePerm, "reject")}>Reject</Button>
        {#if activePerm.invitees?.length}
          <Button variant="secondary" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideDesktopPermission(activePerm, "invites")}>{invitesLabel(activePerm.invitees.length)}</Button>
        {/if}
        {#if activePerm.can_allow_session}
          <Button variant="secondary" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideDesktopPermission(activePerm, "session")}>Today + {activePerm.session_hours ?? 3}h screenshots</Button>
        {:else if activePerm.action !== "guest_desktop" && activePerm.can_allow_always !== false}
          <Button variant="secondary" class="min-h-11" disabled={blocked || page.busy} onclick={() => decideDesktopPermission(activePerm, "always")}>Allow always</Button>
        {/if}
        <Button class="min-h-11" disabled={blocked || page.busy} onclick={() => decideDesktopPermission(activePerm, "once")}>{activePerm.can_allow_session ? "Allow for today" : "Allow once"}</Button>
      {:else if activeSecret}
        <Button variant="outline" class="min-h-11" disabled={blocked || page.busy} onclick={() => cancelSecretRequest(activeSecret)}>Cancel</Button>
        <Button href={`/app/secret?id=${activeSecret.id}`} class="min-h-11">Enter secret</Button>
      {/if}
    {/snippet}

    <Inspect
      bind:open={inspectOpen}
      variant="dialog"
      status={page.failed && page.data ? "stale" : undefined}
      result={inspectResult}
      kind={inspectedSnapshot.kind}
      title={inspectedSnapshot.title}
      origin={inspectedSnapshot.origin}
      quote={crossChatWarning ? undefined : inspectedSnapshot.quote}
      effect={inspectedSnapshot.effect}
      actions={inspected.kind === "import" ? undefined : inspectActions}
    >
      {#snippet children()}
        {#if page.failed && page.data && !inspectResult}
          <div class="mb-3 flex justify-end">
            <Button variant="outline" class="min-h-11" disabled={page.busy} onclick={reload}>Refresh</Button>
          </div>
        {/if}
        {#if inspectProblem}
          <p role="alert" class="mb-3 flex items-start gap-2 rounded-2xl bg-look-attention-tint p-3.5 text-sm text-look-attention-ink">
            <TriangleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <span>{inspectProblem}</span>
          </p>
        {/if}

        {#if activeProposal?.kind === "cross_chat"}
          {@const dest = destinationChat(activeProposal)}
          {#if crossChatWarning}
            {#if !inspectResult}
              <p role="alert" class="flex items-start gap-2 rounded-2xl bg-look-attention-tint p-3.5 text-sm text-look-attention-ink">
                <TriangleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
                <span>{crossChatWarning}</span>
              </p>
            {/if}
            <blockquote class={cn("rounded-2xl bg-raised p-4 font-serif text-[1.25rem] leading-snug [overflow-wrap:anywhere]", !inspectResult && "mt-4")}>
              {activeProposal.text}
            </blockquote>
          {/if}
          {#if !inspectResult}
            <p data-inspect-effect="" class={cn("text-sm [overflow-wrap:anywhere]", crossChatWarning && "mt-4")}>{crossChatInspectEffect(activeProposal)}</p>
          {/if}
          {#if activeProposal.opener && !inspectResult}
            <p class="mt-2 text-meta text-muted-foreground">{activeProposal.opener.leak} · Goes out only if nobody writes there first.</p>
          {/if}
          <details class="mt-3 rounded-2xl border bg-surface px-3.5 py-0.5">
            <summary class="flex min-h-11 cursor-pointer items-center justify-between text-sm font-medium select-none">
              <span>Details</span>
              <ChevronDown class="size-4 text-muted-foreground" aria-hidden="true" />
            </summary>
            <dl class="grid gap-2.5 border-t py-3 text-sm">
              <div class="grid gap-0.5">
                <dt class="text-caption font-medium tracking-wide text-muted-foreground uppercase">Destination chat</dt>
                <dd class="font-medium [overflow-wrap:anywhere]">{dest ?? activeProposal.title}</dd>
              </div>
              <div class="grid gap-0.5">
                <dt class="text-caption font-medium tracking-wide text-muted-foreground uppercase">Kind</dt>
                <dd>{messageKindLabel(activeProposal)}</dd>
              </div>
              <div class="grid gap-0.5">
                <dt class="text-caption font-medium tracking-wide text-muted-foreground uppercase">Why it is held</dt>
                <dd class="space-y-1 text-muted-foreground">
                  {#each holdReasonLines(activeProposal) as line, index (index)}
                    <p>{line}</p>
                  {/each}
                </dd>
              </div>
              <div class="grid gap-0.5">
                <dt class="text-caption font-medium tracking-wide text-muted-foreground uppercase">Triggered by</dt>
                <dd class="text-muted-foreground [overflow-wrap:anywhere]">{activeProposal.reason || activeProposal.label}</dd>
              </div>
            </dl>
          </details>
        {:else if activeProposal?.kind === "soul_edit" || activeProposal?.kind === "memory_edit"}
          {#if activeProposal.diff?.length}
            <ScrollRegion label={`Changes in ${activeProposal.title}`}>
              <DiffLines lines={activeProposal.diff} language="markdown" />
            </ScrollRegion>
          {/if}
        {:else if activeProposal?.kind === "skill"}
          <p class="mb-2 text-sm">{activeProposal.description}</p>
          <Code text={activeProposal.text ?? ""} language="markdown" focusable class="max-h-64 overflow-auto rounded-lg border bg-raised/50 p-3 text-[0.8rem] break-words whitespace-pre-wrap" />
          {#if activeProposal.diff?.length}<div class="mt-2"><DiffLines lines={activeProposal.diff} language="markdown" /></div>{/if}
        {:else if activeProposal?.kind === "plugin"}
          <p class="mb-2 text-sm">{activeProposal.description}</p>
          <Notices network={!!activeProposal.network} storage={!!activeProposal.storage} notices={page.data!.notices} storageOff />
          <TrialNote trial={activeProposal.test_run ?? null} pending />
        {:else if activeProposal?.kind === "lan_address"}
          <p class="text-sm"><code class="font-mono">{activeProposal.old}</code> → <code class="font-mono">{activeProposal.new}</code>{activeProposal.address_name ? ` (${activeProposal.address_name})` : ""}</p>
          {#if activeProposal.places?.length}<p class="mt-1 text-sm">Used in {activeProposal.places.join(", ")}.</p>{/if}
          {#if activeProposal.macs?.length}<p class="mt-1 text-sm text-muted-foreground">Device {activeProposal.macs.join(", ")}</p>{/if}
        {:else if activeProposal?.kind === "desktop_task"}
          <pre class="max-h-64 overflow-auto rounded-lg border bg-raised/50 p-3 font-mono text-[0.8rem] break-words whitespace-pre-wrap">{activeProposal.text}</pre>
        {:else if activeProposal?.kind === "activity_draft"}
          <p class="text-sm font-medium break-words">{activeProposal.text}.</p>
        {:else if activeProposal?.kind === "activity_level"}
          <p class="text-sm text-muted-foreground">You told them yourself on 2 different days. Nothing loosens until you tap Allow; Not now keeps it away for 60 days.</p>
        {:else if activeProposal?.kind === "reminder"}
          <ReminderDetail
            text={activeProposal.text}
            canApprove={activeProposal.can_approve !== false}
            unavailable={activeProposal.unavailable}
            held={activeProposal.held}
            canMakeJob={Boolean(activeProposal.can_make_job)}
            busy={page.busy}
            onmakejob={() => makeJob(activeProposal.id)}
          />
        {:else if activeProposal?.kind === "job"}
          <JobDetail
            card={activeProposal}
            editing={editingJob === activeProposal.id}
            busy={page.busy}
            sleepHours={page.data?.sleep_hours}
            onsave={(fields) => saveJob(activeProposal.id, fields)}
            oncancel={() => (editingJob = null)}
          />
        {:else if activeImport}
          <ImportReview
            card={activeImport}
            busy={page.busy}
            ondecide={(decision, selected) => decideImport(activeImport, decision, selected)}
          />
        {:else if activeSending}
          <p class="text-sm text-muted-foreground">
            {activeSending.seconds_left === null
              ? "Being shown to you in your DM first, then it goes out by itself."
              : `Goes out by itself in ${activeSending.seconds_left} s.`}
          </p>
        {:else if activePerm}
          {#if activePerm.detail}
            <ScrollRegion label={`Details of ${activePerm.action_label}`} class="max-h-48">
              <p class="text-sm break-words whitespace-pre-line text-muted-foreground">{activePerm.detail}</p>
            </ScrollRegion>
          {/if}
          {#if activePerm.task}
            <p class="mt-3 text-sm">
              <a
                href={deskTaskDeepLink(activePerm.task.id, activePerm.task.attempt)}
                class="font-medium text-signal-strong underline underline-offset-2"
              >
                Inspect task #{activePerm.task.id}
              </a>
            </p>
          {/if}
        {:else if activeSecret}
          <p class="text-sm text-muted-foreground">
            {activeSecret.target === "env"
              ? `Destination: .env variable ${activeSecret.target_key}`
              : activeSecret.target === "login"
                ? `Destination: saved login (${activeSecret.target_key || "site"})`
                : `Destination: encrypted store (${activeSecret.target_key})`}
          </p>
        {/if}
      {/snippet}
    </Inspect>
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
</LookScope>
