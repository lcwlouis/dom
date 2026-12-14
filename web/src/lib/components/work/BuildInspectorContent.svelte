<script lang="ts">
  import Clock from "@lucide/svelte/icons/clock";
  import Globe from "@lucide/svelte/icons/globe";
  import ShieldCheck from "@lucide/svelte/icons/shield-check";
  import ResultText from "$lib/components/code/ResultText.svelte";
  import { ago, moment } from "$lib/components/kit/status";
  import { Badge } from "$lib/components/ui/badge";
  import type { InspectOutcome } from "$lib/api";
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
    activeTab = $bindable<InspectorTabId>("activity"),
    refreshError = "",
    now,
  }: {
    snapshot: InspectSnapshot;
    activeTab?: InspectorTabId;
    refreshError?: string;
    now?: Date;
  } = $props();

  const uid = $props.id();
  const scopedInspect = $derived(
    snapshot.inspect && snapshot.inspect.attempt === snapshot.attempt ? snapshot.inspect : null,
  );
  const observations = $derived(
    selectScopedObservations(scopedInspect, { taskId: snapshot.taskId, attempt: snapshot.attempt }),
  );
  const tabs = $derived(inspectorTabs(snapshot));
  const currentTab = $derived(tabs.some((t) => t.id === activeTab) ? activeTab : tabs[0].id);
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

<div class="grid gap-4">
  <header class="grid gap-2 border-b pb-4">
    <div class="flex flex-wrap items-center gap-1.5">
      <Badge variant="secondary" class={cn("font-medium", lifecycleTone[snapshot.status] ?? "")}>
        {lifecycleLabel(snapshot.status)}
      </Badge>
      <Badge variant="outline" class="font-mono text-[0.75rem]">Attempt {snapshot.attempt}</Badge>
      {#if snapshot.project}
        <Badge variant="outline" class="font-mono text-[0.75rem]">{snapshot.project}</Badge>
      {/if}
      {#if snapshot.headless}
        <Badge variant="outline" class="text-[0.75rem] text-muted-foreground">Headless</Badge>
      {/if}
    </div>

    <p class="text-sm leading-snug font-medium text-foreground [overflow-wrap:anywhere]">{snapshot.brief}</p>

    <p class="rounded-xl bg-raised px-3 py-2 text-sm text-foreground [overflow-wrap:anywhere]">
      {headlineSentence}
    </p>

    <div class="flex flex-wrap items-center justify-between gap-2 text-xs text-muted-foreground">
      <span>
        {#if scopedInspect?.last_at}
          Last observed <time datetime={scopedInspect.last_at}>{moment(scopedInspect.last_at)}</time>{ageLabel ? ` · ${ageLabel}` : ""}
        {:else}
          Waiting for first observation
        {/if}
      </span>
      <span class="tabular-nums">Budget: {budgetSummary}</span>
    </div>

    {#if snapshot.attempt !== snapshot.activeAttempt}
      <p class="rounded-xl bg-look-attention-tint px-3 py-2 text-xs text-look-attention-ink">
        Showing attempt {snapshot.attempt} only (current attempt is {snapshot.activeAttempt}).
      </p>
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

  <!-- Future seam: Screen previews and the Changes tab plug into `tabs` when available; not built in first cut. -->
  <div role="tablist" aria-label="Inspector sections" class="flex items-center gap-1 border-b pb-2">
    {#each tabs as item (item.id)}
      <button
        id={`${uid}-tab-${item.id}`}
        type="button"
        role="tab"
        aria-selected={currentTab === item.id}
        aria-controls={`${uid}-panel-${item.id}`}
        onclick={() => (activeTab = item.id)}
        class={cn(
          "min-h-9 rounded-lg px-3 text-sm font-medium transition-colors outline-none focus-visible:ring-3 focus-visible:ring-ring/50",
          currentTab === item.id
            ? "bg-look-selected text-signal-strong"
            : "text-muted-foreground look-hover:bg-look-hover hover:text-foreground",
        )}
      >
        {item.label}
      </button>
    {/each}
  </div>

  {#if currentTab === "activity"}
    <div id={`${uid}-panel-activity`} role="tabpanel" aria-labelledby={`${uid}-tab-activity`} class="grid gap-2">
      {#if observations.length === 0}
        <p class="rounded-xl border border-dashed px-3.5 py-4 text-sm text-muted-foreground">{NO_ACTIVITY_COPY}</p>
      {:else}
        <ol class="grid gap-2" aria-label="Observed build activity, newest first">
          {#each observations as obs (`${obs.task_id}-${obs.attempt}-${obs.seq}`)}
            <li
              class={cn(
                "grid gap-1 rounded-xl border px-3 py-2.5 text-sm",
                obs.outcome === "failed" || obs.outcome === "blocked"
                  ? "border-coral/40 bg-coral-tint/35"
                  : "bg-surface",
              )}
            >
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
      {/if}

      {#if snapshot.result}
        <figure class="grid gap-1.5">
          <figcaption class="flex items-center gap-1.5 text-xs text-muted-foreground">
            <Globe class="size-3.5" aria-hidden="true" />
            {snapshot.isBuild ? "In his own words (not checked)" : "Result, as the web gave it (not checked)"}
          </figcaption>
          <ResultText text={snapshot.result} class="max-h-72 overflow-auto rounded-xl border border-dashed bg-canvas/50 p-3 text-sm" />
        </figure>
      {/if}

      {#if snapshot.error && snapshot.status !== "waiting_owner"}
        <p class="max-h-60 overflow-auto rounded-xl border border-coral/45 bg-coral-tint p-3 text-sm wrap-anywhere whitespace-pre-wrap text-coral">
          {snapshot.error}
        </p>
      {/if}

      {#if !snapshot.receiptLines.length && !snapshot.result && (!snapshot.error || snapshot.status === "waiting_owner")}
        <p class="rounded-xl border border-dashed px-3.5 py-4 text-sm text-muted-foreground">
          No receipt recorded for attempt {snapshot.attempt} yet.
        </p>
      {/if}
    </div>
  {/if}
</div>
