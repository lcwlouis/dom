<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import ResultText from "$lib/components/code/ResultText.svelte";
  import CircleStop from "@lucide/svelte/icons/circle-stop";
  import Download from "@lucide/svelte/icons/download";
  import ExternalLink from "@lucide/svelte/icons/external-link";
  import Eye from "@lucide/svelte/icons/eye";
  import Globe from "@lucide/svelte/icons/globe";
  import Monitor from "@lucide/svelte/icons/monitor";
  import ShieldAlert from "@lucide/svelte/icons/shield-alert";
  import Trash from "@lucide/svelte/icons/trash-2";
  import RowMenu from "$lib/components/kit/RowMenu.svelte";
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu";
  import { onMount, untrack } from "svelte";
  import type { DeskData, OwnData, StepBudget } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import GoneNote from "$lib/components/kit/GoneNote.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import StatusGlyph from "$lib/components/kit/StatusGlyph.svelte";
  import StripList from "$lib/components/kit/StripList.svelte";
  import type { Status } from "$lib/components/kit/status";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import BuildInspector from "$lib/components/work/BuildInspector.svelte";
  import {
    compactInspectLine,
    currentScreen,
    type InspectDesk,
    type InspectScreen,
    formatObservationAge,
    formatStepBudget,
    guardDeskData,
    lifecycleLabel,
    markDisconnected,
    parseAttemptParam,
    reconcileDeskSnapshot,
    type InspectSnapshot,
    type InspectTarget,
    type InspectorTabId,
  } from "$lib/components/work/build-inspector";
  import ComputerStartup from "$lib/components/work/ComputerStartup.svelte";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import { linkedId } from "$lib/deep-link";
  import type { Destination, Tab } from "$lib/nav";
  import { shell } from "$lib/shell.svelte";
  import { WorkPage } from "$lib/work.svelte";
  import { deskKey, ownKey, shortTitle, workItems, type WorkItem } from "$lib/work-items";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const REFRESH_MS = 4000;
  const desk = new WorkPage<InspectDesk>("/api/work/desk", 20_000);
  const own = new WorkPage<OwnData>("/api/work/own", 20_000);
  const params = new URLSearchParams(location.search);
  // The container being looked at; "" is the default one. It rides along on every read and write. A handoff link names it.
  let container = $state(params.get("container") ?? "");
  // A link may name one task (a Telegram notice, a search hit): ?task=<id> a desktop task, ?own=<id> one Dom set
  // himself. The page asks for it by name, so an older one than the first page still comes, and opens it.
  // An ID no row can have (empty, too long, not an id) is gone at once, without a query the API would refuse.
  const taskId = linkedId("task", params);
  const linkedAttempt = parseAttemptParam(params.get("attempt"));
  const ownId = taskId === null ? linkedId("own", params) : null;
  let linked = $state<string | null>(taskId ? deskKey(taskId) : ownId ? ownKey(ownId) : null); // a link made before v0.9.2 names the task by its number: the answer says its public id
  let resolvingLink = $state(true);
  let selected = $state<string | null>(null);
  let gone = $state(taskId === "" || ownId === "");
  let ending = $state<WorkItem | null>(null); // a cancel waiting on its confirm
  let deleting = $state<WorkItem | null>(null);

  let guardedDesk = $state<DeskData | null>(desk.data);
  let inspectTarget = $state<InspectTarget | null>(null);
  let inspectOpen = $state(false);
  let inspectTab = $state<InspectorTabId>("activity");
  let inspectSnapshot = $state<InspectSnapshot | null>(null);

  let screen = $state<InspectScreen>();

  function wantsScreen() {
    return inspectTab === "screen" && !inspectSnapshot?.headless && inspectSnapshot?.status === "running"
      && inspectSnapshot.activeAttempt === inspectTarget?.attempt;
  }

  function query() {
    const out = new URLSearchParams();
    if (container) out.set("container", container);
    if (inspectOpen && inspectTarget) {
      if (wantsScreen()) {
        out.set("screen", "true");
        if (screen?.key) out.set("screen_key", screen.key);
      }
      out.set("task", inspectTarget.taskId);
      out.set("attempt", String(inspectTarget.attempt));
    } else if (linked?.startsWith("task-") && (resolvingLink || selected === linked)) {
      out.set("task", linked.slice(5));
      if (linkedAttempt !== null) out.set("attempt", String(linkedAttempt));
    }
    const text = out.toString();
    return text ? `?${text}` : "";
  }
  const ownQuery = () => (linked?.startsWith("own-") ? `?own=${linked.slice(4)}&skills=false` : "?skills=false");
  // Both lists refresh: an Own work task starts, finishes or appears while the page is open, too.
  const refresh = () => {
    if (shell.expired) return;
    if (!desk.busy || starting) desk.poll(query());
    if (!own.busy) own.poll(ownQuery());
  };

  function openInspect(id: string, attempt: number, initialTab: InspectorTabId = "activity") {
    const sameTarget = inspectTarget?.taskId === id && inspectTarget?.attempt === attempt;
    if (!sameTarget) {
      inspectSnapshot = null;
      screen = undefined;
      inspectTab = initialTab;
    }
    inspectTarget = { taskId: id, attempt };
    selected = null;
    inspectOpen = true;
    let next: InspectSnapshot | null = null;
    if (activeDesk) {
      next = reconcileDeskSnapshot(sameTarget ? inspectSnapshot : null, activeDesk, inspectTarget);
      if (next) inspectSnapshot = next;
    }
    if (!next?.inspect && !desk.busy) {
      void desk.load(query());
    }
  }

  function closeInspect() {
    screen = undefined;
    inspectOpen = false;
    inspectTarget = null;
    inspectSnapshot = null;
    const url = new URL(location.href);
    if (url.searchParams.has("task") || url.searchParams.has("attempt")) {
      url.searchParams.delete("task");
      url.searchParams.delete("attempt");
      history.replaceState(history.state, "", url);
    }
  }

  $effect(() => {
    if (shell.expired) {
      screen = undefined;
      guardedDesk = null;
      inspectOpen = false;
      inspectTarget = null;
      inspectSnapshot = null;
      selected = null;
      desk.data = null;
      own.data = null;
      return;
    }
    const incoming = desk.data;
    const target = inspectTarget;
    if (!incoming) return;
    untrack(() => {
      const shot = incoming.screen;
      if (shot) delete incoming.screen;
      const previous = screen;
      screen = undefined;
      const nextDesk = guardDeskData(guardedDesk, incoming);
      guardedDesk = nextDesk;
      if (!target) return;
      const next = reconcileDeskSnapshot(inspectSnapshot, nextDesk, target);
      if (!next) return;
      inspectSnapshot = next;
      if (shot && nextDesk === incoming && document.visibilityState === "visible" && inspectTab === "screen") {
        screen = currentScreen({ ...incoming, screen: shot }, next, Date.now(), previous);
      }
    });
  });

  $effect(() => {
    if (desk.failed && inspectSnapshot && !inspectSnapshot.disconnected) {
      screen = undefined;
      inspectSnapshot = markDisconnected(untrack(() => inspectSnapshot));
    }
  });

  $effect(() => {
    if (!screen) return;
    const expiry = setTimeout(() => screen = undefined, Math.max(0, Date.parse(screen.at) + 60_000 - Date.now()));
    return () => clearTimeout(expiry);
  });

  function selectTab(tab: InspectorTabId) {
    if (tab === inspectTab) return;
    inspectTab = tab;
    screen = undefined;
    if (tab === "screen" && document.visibilityState === "visible" && !desk.busy && wantsScreen()) {
      void desk.load(query());
    }
  }

  onMount(() => {
    // A linked build already has its receipt in the desk response. Own work can finish independently.
    const deskReady = desk.load(query());
    const ownReady = own.load(ownQuery());
    void (taskId ? deskReady : Promise.all([deskReady, ownReady])).then(() => {
      resolvingLink = false;
      if (shell.expired || !linked || inspectOpen) return;
      if (taskId && desk.data?.linked) linked = deskKey(desk.data.linked);
      else if (ownId && own.data?.linked) linked = ownKey(own.data.linked);
      if (items.some((item) => item.key === linked)) {
        if (linked.startsWith("task-") && activeDesk) {
          const resolvedId = linked.slice(5);
          const active = activeDesk.task?.id === resolvedId ? activeDesk.task : null;
          const hist = activeDesk.history.find((row) => row.id === resolvedId) ?? null;
          if (active) {
            openInspect(active.id, linkedAttempt ?? active.attempt ?? 1, "activity");
          } else if (hist) {
            const attempt = linkedAttempt ?? hist.attempt ?? 1;
            openInspect(hist.id, attempt, attempt === (hist.attempt ?? 1) ? "receipt" : "activity");
          }
        } else selected = linked;
      } else if (desk.data && (taskId || own.data)) {
        selected = null;
        gone = true;
      }
    });
    const timer = setInterval(() => document.visibilityState === "visible" && refresh(), REFRESH_MS);
    const onVisible = () => {
      if (document.visibilityState === "visible") refresh();
      else screen = undefined;
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  });

  // Closing a linked item drops it from the address, so a reload doesn't open it again.
  $effect(() => {
    if (resolvingLink || selected !== null || inspectOpen || !linked) return;
    const url = new URL(location.href);
    if (!url.searchParams.has("task") && !url.searchParams.has("own") && !url.searchParams.has("attempt")) return;
    url.searchParams.delete("task");
    url.searchParams.delete("own");
    url.searchParams.delete("attempt");
    history.replaceState(history.state, "", url);
  });

  const activeDesk = $derived(guardedDesk ?? desk.data);
  const items = $derived(workItems(activeDesk?.task ?? null, activeDesk?.history ?? [], own.data?.tasks ?? []));
  let desktopOnly = $state(false);
  const desktopItems = $derived(items.filter(item => item.kind === "desk"));
  function filterDesktop(enabled: boolean) {
    selected = null;
    desktopOnly = enabled;
  }
  const statuses: Status[] = ["running", "waiting", "queued", "done", "partial", "held", "blocked", "failed", "cancelled"];
  const deskStatusMap: Record<string, Status> = {
    queued: "queued",
    running: "running",
    waiting_owner: "waiting",
  };

  function choose(name: string) {
    handoffNotice = "";
    container = name;
    desk.load(query());
  }

  // A start answers only once the computer is ready, a minute or more later. The page keeps reading meanwhile, so it
  // shows the start's stages.
  let starting = $state(false);
  async function computer(action: "start" | "stop") {
    if (desk.busy) return;
    starting = action === "start";
    const soon = starting ? setTimeout(refresh, 700) : undefined;
    await desk.write("/api/work/desk/computer", { action, container: activeDesk?.container ?? "" });
    clearTimeout(soon);
    starting = false;
  }
  // "12 of 50 steps", and who added steps: the task itself (its first extension) or the owner with Keep going. Tasks
  // from before v0.8.3 show only the count.
  const stepsLabel = (task: StepBudget & { steps: number }) => {
    if (task.steps_budget == null) return `${task.steps} steps`;
    const itself = task.auto_extra_steps ?? 0;
    const you = task.extra_steps - itself;
    return `${task.steps} of ${task.steps_budget + task.extra_steps} steps` + (itself ? `, ${itself} added by itself` : "") + (you ? `, ${you} added by you` : "");
  };
  let handoffNotice = $state("");
  let ended = $state<{ id: string; steps: number } | null>(null);
  async function resume(task: { id: string; steps: number }) {
    handoffNotice = "";
    const reply = await desk.answer("/api/work/desk/done", { task_id: task.id, steps: task.steps });
    if (reply && !reply.ok) {
      ended = { id: task.id, steps: task.steps };
      const current = reply.task?.id === task.id ? reply.task : reply.history.find(row => row.id === task.id);
      handoffNotice = "This handoff already ended." + (current ? ` Task is now: ${words(current.status)}.` : "");
    }
  }

  const words = (text: string) => text.replaceAll("_", " ");
  const tones = { waiting: "secondary", running: "secondary", starting: "outline", refused: "destructive", error: "destructive", off: "outline" } as const;
  const guest = (item: WorkItem) => item.kind === "desk" && item.task.guest_chat !== undefined;
  const kindOf = (item: WorkItem) => (item.kind === "own" ? "Own work" : guest(item) ? "Guest task" : "Desktop task");
  const nameOf = (item: WorkItem) => `${item.kind === "own" ? "own work task" : guest(item) ? "guest task" : "desktop task"} ${item.task.id}`;

  function cancel(item: WorkItem) {
    if (item.kind === "desk") desk.write("/api/work/desk/cancel", { id: item.task.id });
    else own.write("/api/work/own/cancel", { id: item.task.id });
  }
  async function remove(item: WorkItem) {
    if (selected === item.key) selected = null;
    if (inspectTarget?.taskId === item.task.id) closeInspect();
    if (item.kind === "desk") await desk.write("/api/work/desk/delete", { id: item.task.id, expected: item.task.created_at });
    else await own.write("/api/work/own/delete", { id: item.task.id, expected: item.task.announced_at });
  }
</script>

{#snippet mainDesk(data: DeskData)}
  {#if desk.failed}
    <p role="alert" class="mb-4 text-sm text-coral">Couldn't refresh: {desk.failed}. Showing what Dom last said.</p>
  {/if}
  {#if own.failed}
    <p role="alert" class="mb-4 text-sm text-coral">
      {own.data ? `Couldn't refresh Dom's own work: ${own.failed}. Showing what Dom last said.` : `Couldn't load Dom's own work: ${own.failed}.`}
    </p>
  {/if}
  {#if handoffNotice}<p class="mb-3 rounded-xl bg-tint p-3 text-sm" role="status">{handoffNotice}</p>{/if}
  {#if !data.enabled}
    <p class="mb-6 flex items-center gap-2 text-meta text-muted-foreground">
      <Monitor class="size-4" aria-hidden="true" /> The desktop is off.
      <InfoGlyph label="About the desktop">Dom has no computer to work on. Turn on desktop mode in his config to give him one.</InfoGlyph>
    </p>
  {:else}
    {@const handoff = data.task?.status === "waiting_owner" && !(ended?.id === data.task.id && ended.steps === data.task.steps)}
    {@const inlineComputer = data.task && data.status === "ready" && !data.error && data.containers.length <= 1}
    {#if data.task}
      {@const activeTask = data.task}
      {@const activeItem = items.find((i) => i.kind === "desk" && i.task.id === activeTask.id)}
      {@const age = formatObservationAge(activeTask.inspect)}
      <div
        data-active-build-row=""
        class="mb-3 flex flex-wrap items-center justify-between gap-3 rounded-xl border px-4 py-3 {handoff ? 'border-status-waiting/50 bg-tint' : 'bg-surface'}"
      >
        <div class="grid min-w-0 flex-[1_1_18rem] gap-1">
          <div class="grid grid-cols-[auto_minmax(0,1fr)_auto] items-start gap-2">
            <StatusGlyph status={deskStatusMap[activeTask.status] ?? "running"} />
            <span class="font-medium text-foreground [overflow-wrap:anywhere]" title={activeTask.brief}>{shortTitle(activeTask.brief)}</span>
            <Badge variant="outline" class="font-mono text-[0.75rem]">Attempt {activeTask.attempt ?? 1}</Badge>
          </div>
          {#if handoff}
            <p class="flex items-start gap-1 text-sm font-medium [overflow-wrap:anywhere]">
              <span>Dom needs you to log in{data.handoff_host ? ` on ${data.handoff_host}` : ""}. {activeTask.error}</span>
              <InfoGlyph label="About handoffs">Logins you make here are kept for later tasks.</InfoGlyph>
            </p>
          {:else}
            <p class="text-sm text-foreground [overflow-wrap:anywhere]">{compactInspectLine(activeTask)}</p>
          {/if}
          <p class="text-xs text-muted-foreground tabular-nums">
            {inlineComputer ? "Computer ready · " : ""}{lifecycleLabel(activeTask.status)}{age ? ` · ${age}` : ""} · {formatStepBudget(activeTask)}
          </p>
        </div>
        <div class="flex min-w-0 flex-wrap items-center gap-2">
          {#if handoff}
            <Button size="sm" href={data.viewer}>Open live viewer <ExternalLink data-icon="inline-end" aria-hidden="true" /></Button>
            <Button size="sm" variant="secondary" disabled={desk.busy} onclick={() => resume(activeTask)}>I'm done, resume Dom</Button>
          {:else if inlineComputer}
            <Button size="sm" href={data.viewer} variant="secondary">Full-screen viewer <ExternalLink data-icon="inline-end" aria-hidden="true" /></Button>
          {/if}
          <Button
            size="sm"
            variant={handoff ? "outline" : "default"}
            onclick={() => openInspect(activeTask.id, activeTask.attempt ?? 1, "activity")}
          >
            <Eye data-icon="inline-start" aria-hidden="true" /> Inspect
          </Button>
          {#if activeItem?.live}
            <Button size="sm" variant="outline" disabled={desk.busy} onclick={() => (ending = activeItem)}>
              <CircleStop data-icon="inline-start" aria-hidden="true" /> Cancel task
            </Button>
          {/if}
        </div>
      </div>
    {/if}

    {#if data.containers.length > 1}
      <section aria-labelledby="desk-containers" class="mb-6">
        <h2 id="desk-containers" class="mb-3 text-title font-semibold">Computers</h2>
        <ul class="grid gap-2 sm:grid-cols-2 lg:grid-cols-3">
          {#each data.containers as item (item.name)}
            <li>
              <button
                type="button"
                aria-pressed={item.selected}
                onclick={() => choose(item.name)}
                class="flex w-full flex-col gap-1 rounded-xl border bg-surface p-3 text-left outline-none transition-colors hover:border-signal/60 focus-visible:ring-3 focus-visible:ring-ring/50 aria-pressed:border-signal aria-pressed:bg-tint"
              >
                <span class="flex items-center gap-2 font-medium">
                  {item.name}
                  <Badge variant={tones[item.tone]}>{item.state}</Badge>
                </span>
                <span class="font-mono text-xs text-muted-foreground">{item.host}{item.task ? `, #${item.task.id} ${words(item.task.status)}` : ""}</span>
                {#if item.detail}<span class="text-sm break-words text-muted-foreground">{item.detail}</span>{/if}
              </button>
            </li>
          {/each}
        </ul>
        <ul aria-label="Host limits" class="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-sm text-muted-foreground">
          {#each data.hosts as host (host.name)}
            <li>
              {host.name}: <span class="font-mono">{host.running}/{host.max_containers}</span>
              {host.max_containers === 1 ? "container" : "containers"}{#if host.memory_floor}, <span class="font-mono">{host.memory_floor}</span> free floor{/if}
            </li>
          {/each}
        </ul>
      </section>
    {/if}

    <!-- Computer state is independent of the active task. -->
    {#if !inlineComputer}
      <Card.Root class="mt-3 mb-5 py-3" aria-labelledby="desk-computer">
        <Card.Content class="grid gap-3">
          <div class="flex flex-wrap items-center gap-x-3 gap-y-2">
            <Monitor class="size-5 text-signal" aria-hidden="true" />
            <h2 id="desk-computer" class="text-title font-semibold">{data.containers.length > 1 ? data.container : "Computer"} {data.status}</h2>
            <div class="ml-auto flex flex-wrap gap-2">
              {#if data.status === "stopped" || data.status === "error"}
                <Button size="sm" disabled={desk.busy} onclick={() => computer("start")}>{data.on_this_machine ? "Start computer" : "Connect to computer"}</Button>
              {/if}
              {#if data.status === "ready" && !handoff}
                <Button size="sm" href={data.viewer} variant="secondary">Full-screen viewer <ExternalLink data-icon="inline-end" aria-hidden="true" /></Button>
              {/if}
              {#if data.on_this_machine && (data.status === "ready" || data.status === "error") && !data.task}
                <Button size="sm" variant="outline" disabled={desk.busy} onclick={() => computer("stop")}>Stop computer</Button>
              {/if}
            </div>
          </div>
          {#if data.status === "starting" && data.startup}
            <ComputerStartup startup={data.startup} stale={!!desk.failed} />
          {/if}
          {#if data.error}
            <p role="alert" class="rounded-lg border border-coral/45 bg-coral-tint p-3 text-sm break-words text-coral">{data.error}</p>
          {/if}

        </Card.Content>
      </Card.Root>
    {/if}
  {/if}

  <section aria-labelledby="work-tasks" class="grid gap-3">
    <div class="flex flex-wrap items-center gap-1.5">
      <h2 id="work-tasks" class="text-title font-semibold">Task history</h2>
      <InfoGlyph label="About tasks">Desktop tasks you gave Dom and work he set himself, newest first. Open a desktop task for its Inspect activity and receipt.</InfoGlyph>
      {#if desktopOnly || items.length > desktopItems.length}
        <Button size="sm" class="ml-auto min-h-11" variant={desktopOnly ? "secondary" : "ghost"} aria-pressed={desktopOnly}
          onclick={() => filterDesktop(!desktopOnly)}>Desktop only</Button>
      {/if}
    </div>
    {#if own.data?.guard && !own.data.guard.ok}
      <!-- A warning the owner must act on stays as words. -->
      <p role="alert" class="flex items-center gap-2 text-sm text-coral">
        <ShieldAlert class="size-4 shrink-0" aria-hidden="true" /> Dom's last own task was held back ({own.data.guard.at}): he couldn't confirm his sandbox is cut off from your home network. He checks again before each task.
        <InfoGlyph label="Why Dom's last own task was held back">The check from inside the sandbox said: {own.data.guard.detail}. To fix it, run sudo dom desktop-setup &lt;home&gt; --yes on the machine Dom runs on.</InfoGlyph>
      </p>
    {/if}
    <StripList
      items={desktopOnly ? desktopItems : items}
      key={(item) => item.key}
      strip={(item) => ({
        status: item.status,
        title: item.title,
        at: item.at,
        line: item.kind === "desk" && item.live && "inspect" in item.task
          ? compactInspectLine(item.task)
          : item.outcome,
        chip: true,
      })}
      label="Tasks, newest first"
      class={selected && !inspectOpen ? "lg:grid-cols-[minmax(0,1fr)_minmax(21rem,45%)]" : ""}
      bind:selected
      search="Filter tasks"
      {statuses}
      compactStatuses
      level={3}
      name="Tasks"
      contained={false}
      preview={false}
    >
      {#snippet actions(item)}
        {#if item.live}
          {#if item.kind === "desk"}
            <Button
              size="sm"
              variant="ghost"
              onclick={(event) => {
                event.stopPropagation();
                openInspect(item.task.id, item.task.attempt ?? 1, "activity");
              }}
            >
              Inspect
            </Button>
          {:else}
            <span class="size-8" aria-hidden="true"></span>
          {/if}
        {:else}
          <RowMenu label={`Actions for ${nameOf(item)}`} disabled={desk.busy || own.busy}>
            {#if item.kind === "desk"}
              <DropdownMenu.Item onSelect={() => openInspect(item.task.id, item.task.attempt ?? 1, "activity")}>
                <Eye aria-hidden="true" /> Inspect activity
              </DropdownMenu.Item>
              <DropdownMenu.Item onSelect={() => openInspect(item.task.id, item.task.attempt ?? 1, "receipt")}>
                <Eye aria-hidden="true" /> View receipt
              </DropdownMenu.Item>
            {/if}
            <DropdownMenu.Item variant="destructive" onSelect={() => (deleting = item)}>
              <Trash aria-hidden="true" /> Delete task
            </DropdownMenu.Item>
          </RowMenu>
        {/if}
      {/snippet}
      {#snippet details(item)}
        {#if item.kind === "desk"}
          {@const hasReceipt = "receipt_lines" in item.task && !!item.task.receipt_lines?.length}
          <Button class="mb-3" variant="secondary" onclick={() => openInspect(item.task.id, item.task.attempt ?? 1, hasReceipt ? "receipt" : "activity")}>
            <Eye data-icon="inline-start" aria-hidden="true" /> {hasReceipt ? "Inspect build" : "Inspect activity"}
          </Button>
        {:else}
          <div class="mb-3 rounded-lg bg-raised px-3 py-2 text-sm">
            <p class="text-muted-foreground">Dom’s own work has no Inspect trace here. Open a desktop task to inspect its activity.</p>
            {#if desktopItems.length}
              <button class="min-h-11 font-medium text-signal-strong" onclick={() => filterDesktop(true)}>Show desktop tasks →</button>
            {/if}
          </div>
        {/if}
        <dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-body">
          <dt class="text-muted-foreground">Task</dt>
          <dd class="tabular-nums">#{item.task.id} · {kindOf(item)}</dd>
          {#if item.brief.replace(/\.$/, "") !== item.title}
            <dt class="text-muted-foreground">Brief</dt>
            <dd class="break-words">{item.brief}</dd>
          {/if}
          {#if item.kind === "desk"}
            {@const task = item.task}
            <dt class="text-muted-foreground">Steps</dt>
            <dd class="tabular-nums">{stepsLabel(task)}</dd>
            {#if task.guest_chat !== undefined}<dt class="text-muted-foreground">Guest task</dt><dd class="break-words">From {task.guest_chat || "a chat"}{#if task.guest_asker}, asked by {task.guest_asker}{/if}. It ran with none of your logins.</dd>{/if}
            {#if "container" in task && task.container && task.container !== "default"}<dt class="text-muted-foreground">Computer</dt><dd>{task.container}</dd>{/if}
            {#if "finished" in task && task.finished}<dt class="text-muted-foreground">Ended</dt><dd>{task.finished}</dd>{/if}
          {:else}
            {@const task = item.task}
            <dt class="text-muted-foreground">Why</dt>
            <dd class="break-words">{task.why}</dd>
            {#if task.build}
              <dt class="text-muted-foreground">Build</dt>
              <dd class="break-words"><span class="font-mono">{task.build.project}</span>{task.build.new ? " (new)" : ""}, must {task.build.checks}. No internet, no packages.</dd>
            {:else}
              <dt class="text-muted-foreground">Uses</dt>
              <dd>{task.tools.join(", ")}</dd>
              <dt class="text-muted-foreground">Sites</dt>
              <dd class="break-words">{task.sites.length ? task.sites.join(", ") : "None named: found by searching"}</dd>
            {/if}
            <dt class="text-muted-foreground">Steps</dt>
            <dd class="tabular-nums">{task.steps ? `${task.steps} of ${task.steps_budget}` : `Up to ${task.steps_budget}`}, within {task.minutes} min</dd>
            <dt class="text-muted-foreground">Announced</dt>
            <dd>{task.announced}</dd>
            {#if task.status === "planned"}<dt class="text-muted-foreground">Starts</dt><dd>{task.starts ? `After ${task.starts}` : "Not announced yet, so it won't start"}</dd>{/if}
            {#if task.finished}<dt class="text-muted-foreground">Ended</dt><dd>{task.finished}</dd>{/if}
          {/if}
        </dl>

        {#if item.kind === "desk" && item.task.status === "waiting_owner"}
          <p class="mt-4 rounded-lg border border-status-waiting/50 bg-raised px-3 py-2 text-body">Dom is waiting for you to log in. The handoff is above the list.</p>
        {/if}
        {#if item.kind === "own" && item.task.build?.lines.length}
          <!-- A build night's receipt: what Dom's own code checked, never the engine's words. -->
          <h3 class="mt-4 text-meta font-medium text-muted-foreground">Receipt, checked by Dom's code</h3>
          <ul class="mt-1.5 grid gap-0.5 text-sm" aria-label={`Receipt for task ${item.task.id}`}>
            {#each item.task.build.lines as line, index (index)}<li class="break-words">{line}</li>{/each}
          </ul>
        {/if}
        {#if "receipt_lines" in item.task && item.task.receipt_lines?.length}
          <h3 class="mt-4 text-meta font-medium text-muted-foreground">Receipt, checked by Dom's code</h3>
          <ul class="mt-1.5 grid gap-0.5 text-sm" aria-label={`Receipt for task ${item.task.id}`}>
            {#each item.task.receipt_lines as line, index (index)}<li class="break-words">{line}</li>{/each}
          </ul>
        {/if}
        {#if "result" in item.task && item.task.result}
          <!-- What a task brings back is text from the web (or a build's own account): it stays marked as unchecked. -->
          <figure class="mt-4 grid gap-1.5">
            <figcaption class="flex items-center gap-1.5 text-meta text-muted-foreground">
              <Globe class="size-3.5" aria-hidden="true" /> {item.kind === "own" && item.task.build ? "In his own words (not checked)" : "Result, as the web gave it (not checked)"}
            </figcaption>
            <ResultText text={item.task.result} class="rounded-lg border border-dashed bg-canvas/50 p-3 text-sm" />
          </figure>
        {/if}
        {#if item.task.error && item.task.status !== "waiting_owner"}
          <p class="mt-4 rounded-lg border border-coral/45 bg-coral-tint p-3 text-sm wrap-anywhere whitespace-pre-wrap text-coral">{item.task.error}</p>
        {/if}
        {#if item.kind === "own" && item.task.build?.piece}
          {@const archive = item.task.build.piece.archive}
          <p class="mt-3 text-sm">
            <a href={`/api/work/own/${item.task.id}/files/${encodeURIComponent(archive)}`} download class="inline-flex items-center gap-1.5 font-medium text-signal-strong underline underline-offset-2">
              <Download class="size-3.5" aria-hidden="true" /> Download the finished piece <span class="font-mono">{archive}</span>
            </a>
          </p>
        {/if}
        {#if item.kind === "own" && item.task.files.some((name) => name.endsWith(".png"))}
          {@const task = item.task}
          <h3 class="mt-4 text-meta font-medium text-muted-foreground">Screenshots</h3>
          <ul class="mt-1.5 flex flex-wrap gap-2" aria-label={`Screenshots from task ${task.id}`}>
            {#each task.files.filter((name) => name.endsWith(".png")) as name (name)}
              <li>
                <a href={`/api/work/own/${task.id}/files/${name}`} target="_blank" rel="noopener" class="block rounded-lg outline-none focus-visible:ring-3 focus-visible:ring-ring/50">
                  <img src={`/api/work/own/${task.id}/files/${name}`} alt={`Screenshot ${name} from task ${task.id}`} loading="lazy" class="h-24 w-auto rounded-lg border" />
                </a>
              </li>
            {/each}
          </ul>
        {/if}

        <div class="mt-5 flex flex-wrap gap-2">
          {#if item.live}
            <Button size="sm" variant="outline" disabled={desk.busy || own.busy} onclick={() => (ending = item)}>
              <CircleStop data-icon="inline-start" aria-hidden="true" /> Cancel task
            </Button>
          {:else}
            <Button size="sm" variant="destructive" disabled={desk.busy || own.busy} onclick={() => (deleting = item)}>
              <Trash data-icon="inline-start" aria-hidden="true" /> Delete task
            </Button>
          {/if}
        </div>
      {/snippet}
      {#snippet empty()}<StatusNote title="No tasks yet" detail="Ask Dom to do something on the desktop, or let him plan his own work." />{/snippet}
    </StripList>
  </section>
{/snippet}

<LookScope class="max-lg:pb-24 [&_[data-page-head]_button]:min-h-11 [&_[data-page-head]_button]:min-w-11 [overflow-wrap:anywhere]">
<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb} />
<PageTabs {destination} {tab} />

{#if gone}<GoneNote text="That task is gone. It may have been deleted." ondismiss={() => (gone = false)} />{/if}

{#if activeDesk === null && desk.failed}
  <StatusNote tone="error" title="Couldn't load the desk" detail={`Dom's dashboard answered: ${desk.failed}.`}>
    <Button variant="outline" onclick={() => desk.load(query())}>Try again</Button>
  </StatusNote>
{:else if activeDesk === null}
  <Skeleton shape="rows" count={5} />
{:else}
    <div class={inspectOpen && inspectSnapshot ? "grid items-start gap-6 lg:grid-cols-[minmax(0,1fr)_24rem] xl:grid-cols-[minmax(0,1fr)_26rem]" : ""}>
      <div class="min-w-0 [&_button]:min-h-11 [&_button]:min-w-11 [&_a]:min-h-11">
        {@render mainDesk(activeDesk)}
      </div>
      {#if inspectOpen && inspectSnapshot}
        <BuildInspector
          snapshot={{ ...inspectSnapshot, screen }}
          bind:open={inspectOpen}
          bind:activeTab={() => inspectTab, selectTab}
          refreshError={desk.failed}
          oninspect={openInspect}
          onclose={closeInspect}
        />
      {/if}
    </div>
{/if}

<Confirm
  bind:open={() => ending !== null, (open) => !open && (ending = null)}
  title={`Cancel task #${ending?.task.id}?`}
  description="Dom stops it if it is running and won't start it later."
  keep="Keep it"
  action="Cancel task"
  onconfirm={() => ending && cancel(ending)}
/>
<Confirm
  bind:open={() => deleting !== null, (open) => !open && (deleting = null)}
  title={`Delete task #${deleting?.task.id}?`}
  description={deleting?.kind === "own" ? "It and its screenshots are moved to the deletion archive." : "Its files are moved to the deletion archive."}
  keep="Keep it"
  action="Delete task"
  onconfirm={() => deleting && remove(deleting)}
/>
</LookScope>
