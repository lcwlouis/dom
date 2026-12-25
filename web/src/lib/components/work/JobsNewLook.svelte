<script lang="ts">
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import Inspect from "$lib/components/kit/Inspect.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import CalendarClock from "@lucide/svelte/icons/calendar-clock";
  import Eye from "@lucide/svelte/icons/eye";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import Pause from "@lucide/svelte/icons/pause";
  import Pencil from "@lucide/svelte/icons/pencil";
  import Play from "@lucide/svelte/icons/play";
  import Plus from "@lucide/svelte/icons/plus";
  import Trash from "@lucide/svelte/icons/trash";
  import { onMount, tick } from "svelte";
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
  import Confirm from "$lib/components/work/Confirm.svelte";
  import { money, pauseTooltip, runStateLabel, scheduleLabel } from "$lib/components/work/job-labels";
  import { JobRunHistory } from "$lib/components/work/job-runs.svelte";
  import JobForm, { type JobDraft } from "$lib/components/work/JobForm.svelte";
  import JobPreview from "$lib/components/work/JobPreview.svelte";
  import JobRunsPanel from "$lib/components/work/JobRunsPanel.svelte";
  import { linkedId } from "$lib/deep-link";
  import type { Destination, Tab } from "$lib/nav";
  import { toast } from "$lib/toast.svelte";
  import { WorkPage } from "$lib/work.svelte";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const page = new WorkPage<JobsData>("/api/work/jobs");
  let linked = $state(linkedId("id"));
  let gone = $state(false);
  let creating = $state(false);
  let inspecting = $state<string | null>(null);
  let editing = $state<ScheduledJob | null>(null);
  let editError = $state("");
  let opener: HTMLElement | null = null;

  function inspect(job: ScheduledJob, target: HTMLElement) {
    opener = target;
    inspecting = job.id;
    void runs.load(job.id);
  }

  function close() {
    deleting = null;
    inspecting = null;
    editing = null;
    editError = "";
    opener?.focus();
    opener = null;
  }

  async function latest(id: string) {
    const loaded = await page.load();
    if (inspecting !== id) return;
    if (!loaded) {
      editError = "Couldn't load the latest job. Your draft is still here.";
      return;
    }
    editing = page.data?.jobs.find(item => item.id === id) ?? null;
    editError = "";
    if (!editing) {
      close();
      gone = true;
    }
  }
  let deleting = $state<ScheduledJob | null>(null);
  let previewingId = $state<string | null>(null);
  let previews = $state<Record<string, { revision: string; state: string; text: string | null; cost: number; detail: string }>>({});
  const runs = new JobRunHistory();

  onMount(async () => {
    await page.load(linked ? `?id=${encodeURIComponent(linked)}` : "");
    if (linked === null || page.data === null) return;
    if (page.data.linked) linked = page.data.linked;
    const match = page.data.jobs.find((job) => job.id === linked);
    if (match) {
      await tick();
      const target = document.getElementById(`job-row-${match.id}`);
      if (target) inspect(match, target);
    } else {
      gone = true;
    }
  });

  const data = $derived(page.data);
  const jobs = $derived(data?.jobs ?? []);
  const atActiveLimit = $derived(
    data !== null && data.budget.active_limit !== "unlimited" && data.budget.active_count >= data.budget.active_limit,
  );

  async function createJob(draft: JobDraft) {
    const answer = await page.answer<{ job_id?: string }>("/api/work/jobs/create", draft);
    if (answer?.ok) creating = false;
  }

  async function updateJob(job: ScheduledJob, draft: JobDraft) {
    const ok = await page.write("/api/work/jobs/update", {
      id: job.id,
      expected: job.updated_at,
      ...draft,
    });
    if (inspecting !== job.id) return;
    if (ok) {
      editing = null;
      editError = "";
      void runs.load(job.id);
    } else {
      editError = page.lastError?.message ?? "Unable to save this revision.";
    }
  }

  async function toggleStatus(job: ScheduledJob) {
    const path = job.status === "active" ? "/api/work/jobs/pause" : "/api/work/jobs/resume";
    const ok = await page.write(path, { id: job.id, expected: job.updated_at });
    if (!ok) await page.load();
    if (inspecting !== job.id) return;
    if (ok) void runs.load(job.id);
    if (!jobs.some(item => item.id === job.id)) { close(); gone = true; }
  }

  async function deleteJob(job: ScheduledJob) {
    const ok = await page.write("/api/work/jobs/delete", { id: job.id, expected: job.updated_at });
    if (ok) {
      close();
      const { [job.id]: _, ...rest } = previews;
      previews = rest;
    } else {
      await page.load();
      if (!jobs.some(item => item.id === job.id)) { close(); gone = true; }
    }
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
      if (inspecting === job.id) void runs.load(job.id);
    } catch {
      // send() already toasted why
    } finally {
      previewingId = null;
    }
  }
</script>

<LookScope class="pb-24 [&_a]:min-h-11 [overflow-wrap:anywhere] [&_button]:min-h-11 [&_button]:min-w-11">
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
      detail="Turn on Scheduled jobs under Settings → Permissions to run or create jobs. Existing jobs stay saved here."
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
          Previews count toward today's spend. Dom's overall spend cap always applies. Change limits in Settings → Permissions.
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
          onclick={() => { creating = true; editing = null; }}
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
    <ul class="divide-y rounded-2xl border bg-surface" aria-label="Scheduled jobs">
      {#each jobs as job (job.id)}
        <li>
          <button id={`job-row-${job.id}`} aria-haspopup="dialog" onclick={(event) => inspect(job, event.currentTarget)}
            class="flex w-full items-center gap-3 rounded-xl px-4 py-3 text-left hover:bg-tint focus-visible:ring-2">
            <CalendarClock class="size-5 shrink-0 text-signal" aria-hidden="true" />
            <span class="min-w-0 flex-1">
              <span class="block font-medium">{job.title}</span>
              <span class="block text-sm text-muted-foreground">{data.enabled && job.next_run ? `Next · ${job.next_run}` : scheduleLabel(job.days, job.at)} · {data.timezone}</span>
            </span>
            <span class="grid justify-items-end gap-1 text-xs">
              <Badge variant={data.enabled && job.status === "active" ? "secondary" : "outline"}>{job.status === "paused" ? "Paused" : data.enabled ? "Active" : "Saved"}</Badge>
              {#if job.last_run}<span>{runStateLabel(job.last_run.state)}</span>{/if}
            </span>
          </button>
        </li>
      {/each}
    </ul>
    {#each jobs.filter(item => item.id === inspecting) as job (job.id)}
        {@const isPreviewing = previewingId === job.id}
        {@const preview = previews[job.id]?.revision === job.updated_at ? previews[job.id] : undefined}
        <Inspect bind:open={() => inspecting === job.id, (open) => !open && close()} kind="Scheduled job" title={job.title}
          origin={`${scheduleLabel(job.days, job.at)} · ${data.timezone}`}>
          <div class="mt-4 grid min-w-0 gap-3 [overflow-wrap:anywhere] [&_button]:min-h-11 [&_button]:min-w-11">
          {#if editing}
            {@const original = editing}
            {#if editError}
              <p role="alert" class="text-sm text-coral">{editError}</p>
              <Button variant="outline" onclick={() => latest(job.id)}>Load latest</Button>
            {/if}
            {#key original.updated_at}
            <JobForm
              initial={original}
              timezone={data.timezone}
              sleep={data.sleep}
              nowLocalTime={data.now_local_time}
              nowWeekday={data.now_weekday}
              searchAvailable={data.setup.search}
              busy={page.busy}
              onsubmit={(draft) => updateJob(original, draft)}
              oncancel={() => { editing = null; editError = ""; }}
            />
            {/key}
          {:else}
            {#if data.enabled && job.next_run}<p class="font-medium">Next · {job.next_run} · {data.timezone}</p>{/if}
            {#if data.enabled && job.waits_for_tomorrow}<p>Today's slot already ran. The change starts on the next scheduled day.</p>{/if}
            {#if data.enabled && job.in_sleep}<p>During sleep hours. Dom waits until he wakes to send it.</p>{/if}
            <p class="text-sm text-muted-foreground">{job.status === "paused" ? pauseTooltip(job) : !data.enabled ? "Scheduled jobs are off. This schedule is saved." : "Pausing stops future runs. Work already started may still incur costs."}</p>
            <div class="flex flex-wrap gap-2">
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
            </div>
                <JobPreview {preview} ondismiss={() => { const { [job.id]: _, ...rest } = previews; previews = rest; }} />

                  <JobRunsPanel {job} {runs} traceClass="inline-flex min-h-11 min-w-11 items-center text-signal-strong underline underline-offset-2" />
          {/if}
          </div>
          <Confirm
            bind:open={() => deleting !== null, (open) => !open && (deleting = null)}
            title={deleting ? `Delete “${deleting.title}”?` : "Delete this scheduled job?"}
            description="This job stops running and its run history is removed. A copy is saved to the deletion archive."
            keep="Keep it"
            action="Delete job"
            onconfirm={() => deleting && deleteJob(deleting)}
          />
        </Inspect>
    {/each}
  {/if}
{/if}
</LookScope>
