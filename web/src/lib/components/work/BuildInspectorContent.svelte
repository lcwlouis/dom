<script lang="ts">
  import Clock from "@lucide/svelte/icons/clock";
  import ShieldCheck from "@lucide/svelte/icons/shield-check";
  import { ago, moment } from "$lib/components/kit/status";
  import { Button } from "$lib/components/ui/button";
  import { Badge } from "$lib/components/ui/badge";
  import type { InspectOutcome, TaskInspect } from "$lib/api";
  import { cn } from "$lib/utils";
  import {
    formatObservationAge,
    formatStepBudget,
    inspectHeadlineSentence,
    inspectorTabs,
    lifecycleLabel,
    NO_ACTIVITY_COPY,
    outcomeBadgeLabel,
    selectScopedObservations,
    type InspectSnapshot,
    type InspectorTabId,
  } from "./build-inspector";

  let {
    snapshot,
    title,
    activeTab = $bindable<InspectorTabId>("activity"),
    refreshError = "",
    oncurrent,
    now,
  }: {
    snapshot: InspectSnapshot;
    title: string;
    activeTab?: InspectorTabId;
    refreshError?: string;
    oncurrent: () => void;
    now?: Date;
  } = $props();

  // Decode locally without making a URL, embedding a viewer or relaxing the dashboard CSP.
  let unavailable = $state(false);
  function drawCapture(canvas: HTMLCanvasElement, png: string) {
    let cancelled = false;
    unavailable = false;
    async function draw() {
      const bytes = Uint8Array.from(atob(png), c => c.charCodeAt(0));
      const bitmap = await createImageBitmap(new Blob([bytes], { type: "image/png" }));
      try {
        if (cancelled) return;
        canvas.width = bitmap.width;
        canvas.height = bitmap.height;
        canvas.getContext("2d")!.drawImage(bitmap, 0, 0);
      } finally {
        bitmap.close();
      }
    }
    draw().catch(() => { if (!cancelled) unavailable = true; });
    return { destroy() { cancelled = true; } };
  }

  const uid = $props.id();
  const scopedInspect = $derived(
    snapshot.inspect && snapshot.inspect.attempt === snapshot.attempt ? snapshot.inspect : null,
  );
  const observations = $derived(
    selectScopedObservations(scopedInspect, { taskId: snapshot.taskId, attempt: snapshot.attempt }),
  );
  const failures = $derived((scopedInspect?.prior_failures ?? []).filter((obs) =>
    obs.attempt < snapshot.attempt && obs.outcome === "failed"));
  const revisions = $derived((scopedInspect?.revisions ?? []).filter((revision) => revision.attempt === snapshot.attempt));
  const pendingChange = $derived(revisions.find((revision) => revision.state === "queued"));
  const changeHistory = $derived(revisions.filter((revision) => revision !== pendingChange));
  const currentAttempt = $derived(snapshot.attempt === snapshot.activeAttempt);
  const tabs = $derived(inspectorTabs(snapshot));
  const currentTab = $derived(tabs.some((t) => t.id === activeTab) ? activeTab : tabs[0].id);
  const featuredChange = $derived(currentTab === "receipt" ? changeHistory.at(-1) : undefined);
  const otherChanges = $derived(featuredChange ? changeHistory.slice(0, -1) : changeHistory);
  const ageLabel = $derived(formatObservationAge(scopedInspect, now));
  const headlineSentence = $derived(inspectHeadlineSentence(scopedInspect));
  const budgetSummary = $derived(formatStepBudget({ ...snapshot.budget, steps: snapshot.steps }));

  const lifecycleTone: Record<string, string> = {
    running: "bg-look-selected text-signal-strong",
    queued: "bg-raised text-muted-foreground",
    waiting_owner: "bg-look-attention-tint text-look-attention-ink",
    done: "bg-look-selected text-signal-strong",
    partial: "bg-look-attention-tint text-look-attention-ink",
    blocked: "bg-coral-tint text-coral",
    failed: "bg-coral-tint text-coral",
    cancelled: "bg-raised text-muted-foreground",
  };

  const outcomeTone: Record<InspectOutcome, string> = {
    ok: "bg-look-selected text-signal-strong",
    changed: "bg-look-selected text-signal-strong",
    no_change: "bg-raised text-muted-foreground",
    failed: "bg-coral-tint text-coral",
    blocked: "bg-coral-tint text-coral",
    waiting_owner: "bg-look-attention-tint text-look-attention-ink",
    unknown: "bg-raised text-muted-foreground",
  };
</script>

{#snippet revisionDetails(revision: NonNullable<TaskInspect["revisions"]>[number])}
  <p class="text-xs text-muted-foreground">
    Revision {revision.number} · {revision.state}
    <time datetime={revision.applied_at ?? revision.at}>{moment(revision.applied_at ?? revision.at)}</time>
  </p>
  <p class="[overflow-wrap:anywhere]">{revision.delta}</p>
{/snippet}

<div class="grid gap-3">
  <header class="grid gap-2">
    <div class="flex flex-wrap items-center gap-1.5">
      <Badge variant="secondary" class={cn("font-medium", lifecycleTone[snapshot.status] ?? "")}>
        {currentAttempt ? lifecycleLabel(snapshot.status) : "Previous attempt"}
      </Badge>
      <Badge variant="outline" class="font-mono text-[0.75rem]">Attempt {snapshot.attempt}</Badge>
      {#if !currentAttempt}
        <Button variant="secondary" class="min-h-11" onclick={oncurrent}>
          View current attempt {snapshot.activeAttempt}
        </Button>
      {/if}
    </div>

    {#if currentTab === "receipt" && snapshot.receiptLines.length}
      <section class="grid gap-1 rounded-xl bg-raised px-3 py-2 text-sm" aria-label="Final checks">
        <h3 class="font-medium">Final checks · {snapshot.steps} steps</h3>
        {#if snapshot.finalChecks?.length}
          <ul class="flex flex-wrap gap-x-3 gap-y-1 text-sm">
            {#each snapshot.finalChecks as check}
              <li>{check}</li>
            {/each}
          </ul>
        {/if}
        <p class="text-xs text-muted-foreground">Recorded at build time. Approval and sharing may have changed since.</p>
      </section>
    {:else}
      <div class="grid gap-1 rounded-xl bg-raised px-3 py-2 [overflow-wrap:anywhere]">
        <p class="text-sm font-medium text-foreground">{headlineSentence}</p>
        {#if scopedInspect?.last_at}
          <p class="text-xs text-muted-foreground">
            Last observed <time datetime={scopedInspect.last_at}>{moment(scopedInspect.last_at)}</time>{ageLabel ? ` · ${ageLabel}` : ""}
          </p>
        {/if}
      </div>
    {/if}

    {#if refreshError || snapshot.disconnected}
      <p role="status" class="flex items-start gap-2 rounded-xl bg-look-attention-tint px-3 py-2 text-xs text-look-attention-ink">
        <Clock class="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />
        <span>
          Disconnected{refreshError ? `: ${refreshError}` : ""}. Keeping saved observations{scopedInspect?.last_at ? ` from ${moment(scopedInspect.last_at)}` : ""}.
        </span>
      </p>
    {/if}
  </header>

  <div role="tablist" aria-label="Inspector sections" class="flex flex-wrap items-center gap-1 border-b pb-2">
    {#each tabs as item (item.id)}
      <button
        id={`${uid}-tab-${item.id}`}
        type="button"
        role="tab"
        aria-selected={currentTab === item.id}
        aria-controls={`${uid}-panel-${item.id}`}
        tabindex={currentTab === item.id ? 0 : -1}
        onclick={() => (activeTab = item.id)}
        onkeydown={(event) => {
          const index = tabs.indexOf(item);
          const next = { ArrowRight: (index + 1) % tabs.length, ArrowLeft: (index + tabs.length - 1) % tabs.length,
            Home: 0, End: tabs.length - 1 }[event.key];
          if (next === undefined) return;
          event.preventDefault();
          activeTab = tabs[next].id;
          document.getElementById(`${uid}-tab-${activeTab}`)?.focus();
        }}
        class={cn(
          "min-h-11 rounded-lg px-2 text-sm font-medium transition-colors outline-none focus-visible:ring-3 focus-visible:ring-ring/50",
          currentTab === item.id
            ? "bg-look-selected text-signal-strong"
            : "text-muted-foreground look-hover:bg-look-hover hover:text-foreground",
        )}
      >
        {item.label}
      </button>
    {/each}
  </div>

  {#if pendingChange}
    <section aria-label="Pending change" class="grid gap-1 rounded-xl border border-signal-strong bg-raised px-3 py-2 text-sm">
      <h3 class="font-medium">Pending change</h3>
      {@render revisionDetails(pendingChange)}
    </section>
  {/if}
  {#if !scopedInspect && !refreshError && !snapshot.disconnected && currentTab === "receipt"}
    <p role="status" class="text-sm text-muted-foreground">Loading revision history…</p>
  {/if}
  {#if featuredChange}
    <section class="grid gap-1 rounded-xl border px-3 py-2 text-sm" aria-label="Requested change">
      {@render revisionDetails(featuredChange)}
    </section>
  {/if}
  {#if otherChanges.length}
    <details class="rounded-xl border px-3 text-sm">
      <summary class="cursor-pointer py-2 font-medium">{otherChanges.length} {featuredChange ? "earlier " : ""}{otherChanges.length === 1 ? "change" : "changes"}</summary>
      <ol class="grid gap-3 pb-3">
        {#each otherChanges as revision (revision.number)}
          <li class="grid gap-1 border-l-2 pl-3">
            {@render revisionDetails(revision)}
          </li>
        {/each}
      </ol>
    </details>
  {/if}

  {#if currentTab === "activity"}
    <div id={`${uid}-panel-activity`} role="tabpanel" aria-labelledby={`${uid}-tab-activity`} class="grid gap-2">
      {#if observations.length === 0}
        <p class="rounded-xl border border-dashed px-3.5 py-4 text-sm text-muted-foreground">{NO_ACTIVITY_COPY}</p>
      {/if}
      {#if observations.length || failures.length}
        <ol class="grid gap-2" aria-label="Observed build activity, newest first">
          {#each [...observations, ...failures] as obs (`${snapshot.taskId}-${obs.attempt}-${obs.seq}`)}
            <li
              class={cn(
                "grid gap-1 rounded-xl border px-3 py-2.5 text-sm",
                obs.outcome === "failed" || obs.outcome === "blocked"
                  ? "border-coral/40 bg-coral-tint/35"
                  : "bg-surface",
              )}
            >
              {#if obs.attempt !== snapshot.attempt}
                <p class="text-xs text-muted-foreground">Earlier failure · Attempt {obs.attempt}</p>
              {/if}
              <div class="flex flex-wrap items-center justify-between gap-2">
                <span class="font-medium text-foreground">{obs.action_label}</span>
                <Badge variant="secondary" class={cn("text-[0.75rem]", outcomeTone[obs.outcome])}>
                  {outcomeBadgeLabel(obs.outcome)}
                </Badge>
              </div>
              <p class="text-xs text-muted-foreground">
                {obs.outcome_label} · <time datetime={obs.at}>{moment(obs.at)}</time> ({ago(obs.at, now)})
              </p>
              {#if obs.reason_label}
                <p class="text-xs font-medium text-foreground/90">Reason: {obs.reason_label}</p>
              {/if}
            </li>
          {/each}
        </ol>
      {/if}
    </div>
  {:else if currentTab === "screen"}
    <div id={`${uid}-panel-screen`} role="tabpanel" aria-labelledby={`${uid}-tab-screen`} class="grid min-w-0 gap-2 text-sm">
      {#if snapshot.screen && !refreshError && !snapshot.disconnected}
        {@const shot = snapshot.screen}
        <figure class="grid min-w-0 gap-2">
          <figcaption class="text-xs text-muted-foreground [overflow-wrap:anywhere]">
            Read-only · {shot.host} · <time datetime={shot.at}>{moment(shot.at)}</time>
          </figcaption>
          {#key shot.at}
            <div role="img" aria-label="Last permitted page capture" hidden={unavailable}>
              <canvas use:drawCapture={shot.png} class="w-full rounded-xl border"></canvas>
            </div>
          {/key}
          {#if unavailable}<p>Screen capture unavailable.</p>{/if}
        </figure>
      {:else}
        <p class="rounded-xl border border-dashed px-3 py-4 text-muted-foreground">
          {snapshot.headless ? "This build runs without a screen." : "No current screen capture available."}
        </p>
      {/if}
    </div>
  {:else if currentTab === "changes"}
    <div id={`${uid}-panel-changes`} role="tabpanel" aria-labelledby={`${uid}-tab-changes`} class="grid gap-2 text-sm">
      {#each scopedInspect?.changes ?? [] as change (change.name)}
        <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border px-3 py-2">
          <span>{change.name}</span>
          <Badge variant="outline">{change.state}</Badge>
        </div>
      {:else}
        <p class="rounded-xl border border-dashed px-3 py-4 text-muted-foreground">No draft changes reported yet.</p>
      {/each}
    </div>
  {:else if currentTab === "receipt"}
    <div id={`${uid}-panel-receipt`} role="tabpanel" aria-labelledby={`${uid}-tab-receipt`} class="grid gap-3">
      {#if snapshot.receiptLines.length}
        <section class="grid gap-1.5">
          <h3 class="flex items-center gap-1.5 text-xs font-medium text-muted-foreground">
            <ShieldCheck class="size-3.5 text-signal" aria-hidden="true" /> Receipt, checked by Dom's code
          </h3>
          <ul class="grid gap-1 rounded-xl border bg-surface px-3 py-2.5 text-sm" aria-label={`Receipt for task ${snapshot.taskId}`}>
            {#each snapshot.receiptLines as line, index (index)}
              <li class="break-words">{line}</li>
            {/each}
          </ul>
        </section>
      {:else}
        <p class="rounded-xl border border-dashed px-3.5 py-4 text-sm text-muted-foreground">
          No receipt recorded for attempt {snapshot.attempt} yet.
        </p>
      {/if}
    </div>
  {/if}

  <footer class="grid gap-1 border-t pt-2 text-xs text-muted-foreground [overflow-wrap:anywhere]">
    <p>
      Task #{snapshot.taskId}{snapshot.project ? ` · ${snapshot.project}` : ""}{snapshot.headless ? " · Headless" : ""}
    </p>
    {#if currentAttempt}<p class="tabular-nums">Budget: {budgetSummary}</p>{/if}
    {#if snapshot.brief.trim().replace(/\.$/, "") !== title}
      <details>
        <summary class="cursor-pointer py-1 font-medium">Full brief</summary>
        <p class="mt-1 text-sm whitespace-pre-wrap text-foreground">{snapshot.brief}</p>
      </details>
    {/if}
  </footer>
</div>
