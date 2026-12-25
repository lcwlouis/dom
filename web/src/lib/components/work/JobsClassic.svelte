<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import CalendarClock from "@lucide/svelte/icons/calendar-clock";
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import ChevronUp from "@lucide/svelte/icons/chevron-up";
  import Eye from "@lucide/svelte/icons/eye";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import Moon from "@lucide/svelte/icons/moon";
  import Pause from "@lucide/svelte/icons/pause";
  import Pencil from "@lucide/svelte/icons/pencil";
  import Play from "@lucide/svelte/icons/play";
  import Plus from "@lucide/svelte/icons/plus";
  import Search from "@lucide/svelte/icons/search";
  import ShieldAlert from "@lucide/svelte/icons/shield-alert";
  import Trash from "@lucide/svelte/icons/trash";
  import { onMount } from "svelte";
  import {
    send,
    type JobPreviewAnswer,
    type JobRun,
    type JobsData,
    type ScheduledJob,
  } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import GoneNote from "$lib/components/kit/GoneNote.svelte";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import { money, pauseTooltip, runStateLabel, runTone, scheduleLabel } from "$lib/components/work/job-labels";
  import { JobRunHistory } from "$lib/components/work/job-runs.svelte";
  import JobForm, { type JobDraft } from "$lib/components/work/JobForm.svelte";
  import JobPreview from "$lib/components/work/JobPreview.svelte";
  import JobRunsPanel from "$lib/components/work/JobRunsPanel.svelte";
  import { LINKED, linkedId, reveal } from "$lib/deep-link";
  import type { Destination, Tab } from "$lib/nav";
  import { toast } from "$lib/toast.svelte";
  import { WorkPage } from "$lib/work.svelte";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const page = new WorkPage<JobsData>("/api/work/jobs");
  let linked = $state(linkedId("id"));
  let gone = $state(false);
  let creating = $state(false);
  let editing = $state<ScheduledJob | null>(null);
  let editError = $state("");
  let loadingLatest = $state(false);
  let deleting = $state<ScheduledJob | null>(null);
  let previewingId = $state<string | null>(null);
  let previews = $state<Record<string, { revision: string; state: string; text: string | null; cost: number; detail: string }>>({});
  let expanded = $state<Record<string, boolean>>({});
  const runs = new JobRunHistory();

  onMount(async () => {
    await page.load(linked ? `?id=${encodeURIComponent(linked)}` : "");
    if (linked === null || page.data === null) return;
    if (page.data.linked) linked = page.data.linked;
    const match = page.data.jobs.find((job) => job.id === linked);
    if (match) {
      reveal(`job-row-${match.id}`);
      if (match.last_run?.state === "held" || match.last_run?.state === "failed") {
        void toggleExpand(match.id, true);
      }
    } else {
      gone = true;
    }
  });

  const data = $derived(page.data);
  const jobs = $derived(data?.jobs ?? []);
  const atActiveLimit = $derived(
    data !== null && data.budget.active_limit !== "unlimited" && data.budget.active_count >= data.budget.active_limit,
  );

  async function toggleExpand(jobId: string, forceOpen?: boolean) {
    const next = forceOpen ?? !expanded[jobId];
    expanded = { ...expanded, [jobId]: next };
    if (next) await runs.load(jobId);
  }

  async function openHeldMessage(job: ScheduledJob) {
    await toggleExpand(job.id, true);
    if (job.last_run) {
      runs.revealed = { ...runs.revealed, [job.last_run.id]: true };
    }
  }

  async function createJob(draft: JobDraft) {
    const answer = await page.answer<{ job_id?: string }>("/api/work/jobs/create", draft);
    if (answer?.ok) creating = false;
  }

  async function latest(original: ScheduledJob) {
    if (loadingLatest || page.busy) return;
    loadingLatest = true;
    const loaded = await page.load();
    loadingLatest = false;
    if (editing !== original) return;
    if (!loaded) {
      editError = "Couldn't load the latest job. Your draft is still here.";
      return;
    }
    const fresh = page.data?.jobs.find((item) => item.id === original.id) ?? null;
    editing = fresh;
    editError = "";
    if (!fresh) gone = true;
  }

  async function updateJob(job: ScheduledJob, draft: JobDraft) {
    const ok = await page.write("/api/work/jobs/update", {
      id: job.id,
      expected: job.updated_at,
      ...draft,
    });
    if (editing?.id !== job.id) return;
    if (ok) {
      editing = null;
      editError = "";
      if (expanded[job.id]) void runs.load(job.id);
    } else {
      editError = page.lastError?.message ?? "Unable to save this revision.";
    }
  }

  async function toggleStatus(job: ScheduledJob) {
    const path = job.status === "active" ? "/api/work/jobs/pause" : "/api/work/jobs/resume";
    const ok = await page.write(path, { id: job.id, expected: job.updated_at });
    if (!ok) await page.load();
    if (ok && expanded[job.id]) void runs.load(job.id);
  }

  async function deleteJob(job: ScheduledJob) {
    const ok = await page.write("/api/work/jobs/delete", { id: job.id, expected: job.updated_at });
    if (ok) {
      if (editing?.id === job.id) {
        editing = null;
        editError = "";
      }
      const { [job.id]: _, ...rest } = previews;
      previews = rest;
    } else await page.load();
  }

  async function previewJob(job: ScheduledJob) {
    if (previewingId !== null || page.busy) return;
    previewingId = job.id;
    try {
      const answer = await send<JobPreviewAnswer>("/api/work/jobs/preview", { id: job.id, expected: job.updated_at });
      const { ok, state, text, cost, detail, ...fresh } = answer;
      page.data = fresh;
      previews = { ...previews, [job.id]: { revision: job.updated_at, state, text, cost, detail } };
      const label = runStateLabel(state as JobRun["state"]);
      if (ok) toast.show("ok", `Preview ready (${money(cost)}).`);
      else if (state === "nothing") toast.show("ok", detail ? `${label}: ${detail}.` : `${label}.`);
      else toast.show("error", detail ? `Preview ${label.toLowerCase()}: ${detail}.` : `Preview ${label.toLowerCase()}.`);
      if (expanded[job.id]) void runs.load(job.id);
    } catch {
      // send() already toasted why
    } finally {
      previewingId = null;
    }
  }
</script>

<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb} />
<PageTabs {destination} {tab} />

{#if gone}
  <GoneNote text="That scheduled job is gone. It may have been deleted." ondismiss={() => (gone = false)} />
{/if}

{#if data === null && page.failed}
  <StatusNote tone="error" title="Couldn't load scheduled jobs" detail={`Dom's dashboard answered: ${page.failed}.`}>
    <Button variant="outline" onclick={() => page.load()}>Try again</Button>
  </StatusNote>
{:else if data === null}
  <Skeleton shape="rows" />
{:else}
  {#if !data.enabled}
    <StatusNote
      title="Scheduled jobs are off"
      detail="Turn on Scheduled jobs under Settings → What Dom may do to run or create jobs. Existing jobs stay saved here."
      class="mb-4"
    >
      <Button variant="outline" size="sm" href="/app/system?section=permissions">Open Settings</Button>
    </StatusNote>
  {:else if !data.setup.jev}
    <StatusNote
      tone="error"
      title="Jev screen is not configured"
      detail="Scheduled jobs fail closed without the triage (Jev) model. Set up Triage under Settings → Models first."
      class="mb-4"
    >
      <Button variant="outline" size="sm" href="/app/system">Open Models</Button>
    </StatusNote>
  {/if}

  <div class="mb-4 flex flex-wrap items-center justify-between gap-3 rounded-xl border bg-surface px-4 py-3">
    <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-sm">
      <span class="flex items-center gap-1">
        <span class="font-mono font-medium">{money(data.budget.spent_today)}</span>
        {#if data.budget.day_usd === "unlimited"}
          <span class="text-muted-foreground">today · No daily job limit</span>
        {:else if data.budget.day_usd === 0}
          <span class="text-coral">today · Daily budget $0.00 (paused)</span>
        {:else}
          <span class="text-muted-foreground">of {money(data.budget.day_usd)} today</span>
        {/if}
        <InfoGlyph label="About job budgets">
          Per-run cap: {data.budget.run_usd === "unlimited" ? "No limit" : money(data.budget.run_usd)}.
          Previews count toward today's spend. Dom's overall spend cap always applies. Change limits in Settings → What Dom may do.
        </InfoGlyph>
      </span>
      <span class="text-muted-foreground">
        {#if data.enabled}
          {data.budget.active_count}{data.budget.active_limit === "unlimited" ? " active" : ` of ${data.budget.active_limit} active`}
        {:else}
          {jobs.length} saved
        {/if}
      </span>
    </div>
    <div class="flex items-center gap-2">
      {#if !creating}
        <Button
          size="sm"
          disabled={!data.enabled || !data.setup.jev || atActiveLimit || page.busy}
          onclick={() => { creating = true; editing = null; editError = ""; }}
        >
          <Plus data-icon="inline-start" aria-hidden="true" /> New job
        </Button>
      {/if}
    </div>
  </div>

  {#if creating}
    <div class="mb-4">
      <JobForm
        timezone={data.timezone}
        sleep={data.sleep}
        nowLocalTime={data.now_local_time}
        nowWeekday={data.now_weekday}
        searchAvailable={data.setup.search}
        busy={page.busy}
        onsubmit={createJob}
        oncancel={() => (creating = false)}
      />
    </div>
  {/if}

  {#if jobs.length === 0 && !creating}
    <StatusNote
      title="No scheduled jobs yet"
      detail={data.enabled
        ? "Create one here, or ask Dom in your DM to set up a scheduled brief or check."
        : "Turn on Scheduled jobs in Settings, then create one here or in your DM."}
    />
  {:else if jobs.length > 0}
    <ul class="grid gap-3" aria-label="Scheduled jobs">
      {#each jobs as job (job.id)}
        {@const isEditing = editing?.id === job.id}
        {@const isExpanded = Boolean(expanded[job.id])}
        {@const isPreviewing = previewingId === job.id}
        {@const preview = previews[job.id]?.revision === job.updated_at ? previews[job.id] : undefined}
        <li id={`job-row-${job.id}`} tabindex="-1" class={job.id === linked ? LINKED : "rounded-xl outline-none"}>
          {#if isEditing && editing}
            {@const original = editing}
            <div class="grid gap-2">
              {#if editError}
                <div class="flex flex-wrap items-center gap-2">
                  <p role="alert" class="text-sm text-coral">{editError}</p>
                  <Button variant="outline" size="sm" disabled={loadingLatest || page.busy} onclick={() => latest(original)}>Load latest</Button>
                </div>
              {/if}
              {#key original.updated_at}
                <JobForm
                  initial={original}
                  timezone={data.timezone}
                  sleep={data.sleep}
                  nowLocalTime={data.now_local_time}
                  nowWeekday={data.now_weekday}
                  searchAvailable={data.setup.search}
                  busy={page.busy || loadingLatest}
                  onsubmit={(draft) => updateJob(original, draft)}
                  oncancel={() => { editing = null; editError = ""; }}
                />
              {/key}
            </div>
          {:else}
            <Card.Root>
              <Card.Content class="grid gap-3">
                <div class="flex flex-wrap items-start gap-x-4 gap-y-3">
                  <span class="hidden size-9 shrink-0 place-items-center rounded-lg border bg-raised text-signal sm:grid" aria-hidden="true">
                    <CalendarClock class="size-4" />
                  </span>
                  <div class="min-w-0 flex-1">
                    <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
                      <h3 class="font-medium break-words">{job.title}</h3>
                      <span class="inline-flex items-center gap-0.5">
                        <Badge
                          variant={data.enabled && job.status === "active"
                            ? "secondary"
                            : job.paused_reason === "failures" || job.paused_reason === "setup"
                              ? "destructive"
                              : "outline"}
                        >
                          {job.status === "paused" ? "paused" : data.enabled ? "active" : "saved"}
                        </Badge>
                        {#if job.status === "paused"}
                          <InfoGlyph label={`Why ${job.title} is paused`}>{pauseTooltip(job)}</InfoGlyph>
                        {/if}
                      </span>
                      {#if job.queries.length > 0}
                        <InfoGlyph icon={Search} label={`Search queries for ${job.title}`}>
                          Searches: {job.queries.join(" · ")}
                        </InfoGlyph>
                      {/if}
                      {#if data.enabled && job.in_sleep}
                        <InfoGlyph icon={Moon} label={`${job.title} is during sleep hours`} class="text-amber">
                          Inside Dom's sleep hours ({data.sleep.start}–{data.sleep.end}); waits until he wakes, up to 3 hours late.
                        </InfoGlyph>
                      {/if}
                    </div>

                    <p class="mt-1 flex flex-wrap items-center gap-x-2.5 gap-y-1 text-sm text-muted-foreground">
                      <span class="font-mono">{scheduleLabel(job.days, job.at)}</span>
                      {#if data.enabled && job.next_run}
                        <span>Next: <span class="text-foreground">{job.next_run}</span></span>
                      {/if}
                      {#if job.avg_cost !== null}
                        <span class="font-mono">≈ {money(job.avg_cost)}/run</span>
                      {/if}
                    </p>

                    {#if data.enabled && job.waits_for_tomorrow}
                      <p class="mt-1.5 text-xs text-signal-strong">
                        Today's slot already ran — moved time starts {job.next_run}.
                        <InfoGlyph label="Why this waits for the next scheduled day">
                          Each job has at most one slot per local date. Because today's slot already ran, moving it to a later time today waits for the next scheduled day.
                        </InfoGlyph>
                      </p>
                    {/if}

                    {#if job.last_run}
                      <div class="mt-2 flex flex-wrap items-center gap-x-2 gap-y-1 text-xs text-muted-foreground">
                        <span>Last run:</span>
                        <Badge variant={runTone(job.last_run.state)}>{runStateLabel(job.last_run.state)}</Badge>
                        <span>{job.last_run.time}</span>
                        {#if job.last_run.cost_usd > 0}
                          <span class="font-mono">{money(job.last_run.cost_usd)}</span>
                        {/if}
                        {#if job.last_run.detail}
                          <span class="break-words">· {job.last_run.detail}</span>
                        {/if}
                        {#if job.last_run.state === "held" && job.last_run.output}
                          <Button variant="ghost" size="xs" class="h-6 px-2 text-xs text-coral" onclick={() => openHeldMessage(job)}>
                            <ShieldAlert data-icon="inline-start" aria-hidden="true" /> Read held message
                          </Button>
                        {/if}
                      </div>
                    {:else}
                      <p class="mt-2 text-xs text-muted-foreground">Hasn't run yet.</p>
                    {/if}
                  </div>

                  <div class="flex flex-wrap items-center gap-1 max-sm:basis-full max-sm:justify-end">
                    <Button
                      variant="outline"
                      size="sm"
                      disabled={page.busy || isPreviewing}
                      aria-label={job.status === "active" ? `Pause ${job.title}` : `Resume ${job.title}`}
                      onclick={() => toggleStatus(job)}
                    >
                      {#if job.status === "active"}
                        <Pause data-icon="inline-start" aria-hidden="true" /> Pause
                      {:else}
                        <Play data-icon="inline-start" aria-hidden="true" /> Resume
                      {/if}
                    </Button>
                    <IconButton
                      icon={Pencil}
                      label={`Edit ${job.title}`}
                      disabled={page.busy || isPreviewing}
                      onclick={() => { editing = job; editError = ""; creating = false; }}
                    />
                    <IconButton
                      icon={isPreviewing ? LoaderCircle : Eye}
                      label={`Preview ${job.title}`}
                      class={isPreviewing ? "[&_svg]:animate-spin motion-reduce:[&_svg]:animate-none" : ""}
                      disabled={!data.enabled || page.busy || previewingId !== null}
                      onclick={() => previewJob(job)}
                    />
                    <IconButton
                      icon={Trash}
                      label={`Delete ${job.title}`}
                      disabled={page.busy || isPreviewing}
                      onclick={() => (deleting = job)}
                    />
                    <IconButton
                      icon={isExpanded ? ChevronUp : ChevronDown}
                      label={isExpanded ? `Hide runs for ${job.title}` : `Show runs for ${job.title}`}
                      aria-expanded={isExpanded}
                      onclick={() => toggleExpand(job.id)}
                    />
                  </div>
                </div>

                <JobPreview {preview} ondismiss={() => { const { [job.id]: _, ...rest } = previews; previews = rest; }} />

                {#if isExpanded}
                  <JobRunsPanel {job} {runs} traceClass="text-signal-strong underline underline-offset-2" />
                {/if}
              </Card.Content>
            </Card.Root>
          {/if}
        </li>
      {/each}
    </ul>
  {/if}
{/if}

<Confirm
  bind:open={() => deleting !== null, (open) => !open && (deleting = null)}
  title={deleting ? `Delete “${deleting.title}”?` : "Delete this scheduled job?"}
  description="This job stops running and its run history is removed. A copy is saved to the deletion archive."
  keep="Keep it"
  action="Delete job"
  onconfirm={() => deleting && deleteJob(deleting)}
/>
