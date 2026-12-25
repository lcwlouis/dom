<script lang="ts">
  import Eye from "@lucide/svelte/icons/eye";
  import EyeOff from "@lucide/svelte/icons/eye-off";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import ShieldAlert from "@lucide/svelte/icons/shield-alert";
  import type { ScheduledJob } from "$lib/api";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import { money, runStateLabel, runTone, sourceLabel } from "./job-labels";
  import type { JobRunHistory } from "./job-runs.svelte";

  // A job's instruction and its recent runs. Each look sizes the Trace link its own way.
  let { job, runs, traceClass }: { job: ScheduledJob; runs: JobRunHistory; traceClass: string } = $props();

  const allRuns = $derived(runs.byJob[job.id] ?? []);
  const visibleRuns = $derived(runs.showAll[job.id] ? allRuns : allRuns.slice(0, 10));
</script>

<div class="grid gap-3 border-t pt-3">
  <div class="grid gap-2 text-sm">
    <div>
      <p class="kicker">Instruction</p>
      <p class="mt-1 whitespace-pre-wrap break-words text-sm">{job.instruction}</p>
    </div>
    <div class="flex flex-wrap items-center gap-x-4 gap-y-1 text-xs text-muted-foreground">
      <span>
        {#if job.queries.length > 0}
          Searches:
          {#each job.queries as query, idx (idx)}
            <code class="ml-1 rounded bg-raised px-1.5 py-0.5 font-mono text-foreground">{query}</code>
          {/each}
        {:else}
          No web search
        {/if}
      </span>
      <span>{sourceLabel(job)}</span>
    </div>
  </div>

  <div class="grid gap-2">
    <div class="flex items-center justify-between gap-2">
      <p class="kicker">Recent runs</p>
      {#if runs.loading[job.id]}
        <span class="flex items-center gap-1 text-xs text-muted-foreground">
          <LoaderCircle class="size-3 animate-spin motion-reduce:animate-none" aria-hidden="true" /> Loading…
        </span>
      {/if}
    </div>

    {#if runs.error[job.id]}
      <p class="text-xs text-coral">{runs.error[job.id]}</p>
    {:else if !runs.loading[job.id] && allRuns.length === 0}
      <p class="text-xs text-muted-foreground">No runs recorded yet.</p>
    {:else if visibleRuns.length > 0}
      <ul class="divide-y rounded-lg border bg-raised/25">
        {#each visibleRuns as run (run.id)}
          {@const isOpen = Boolean(runs.revealed[run.id])}
          <li class="grid gap-2 px-3 py-2.5 text-xs">
            <div class="flex flex-wrap items-center justify-between gap-2">
              <div class="flex flex-wrap items-center gap-2">
                <Badge variant={runTone(run.state)}>{runStateLabel(run.state)}</Badge>
                {#if run.is_preview}<Badge variant="outline">preview</Badge>{/if}
                <span class="text-muted-foreground">{run.time}</span>
                {#if run.cost_usd > 0}
                  <span class="font-mono text-muted-foreground">{money(run.cost_usd)}</span>
                {/if}
                {#if run.retry_at && run.state === "deferred"}
                  <span class="text-muted-foreground">· retry at {run.retry_at}</span>
                {/if}
              </div>
              <div class="flex flex-wrap items-center gap-2">
                {#if run.turn_id}
                  <a class={traceClass} href={`/app/system/turns/${run.turn_id}`}>
                    Trace
                  </a>
                {/if}
                {#if run.output}
                  <Button
                    variant="ghost"
                    size="xs"
                    class="h-6 px-2 text-xs"
                    onclick={() => (runs.revealed = { ...runs.revealed, [run.id]: !isOpen })}
                  >
                    {#if isOpen}
                      <EyeOff data-icon="inline-start" aria-hidden="true" /> Hide message
                    {:else if run.state === "held"}
                      <ShieldAlert data-icon="inline-start" aria-hidden="true" /> Read held message
                    {:else}
                      <Eye data-icon="inline-start" aria-hidden="true" /> Show message
                    {/if}
                  </Button>
                {/if}
              </div>
            </div>
            {#if run.detail}
              <p class={["first-letter:uppercase", run.state === "held" || run.state === "failed" ? "text-coral" : "text-muted-foreground"]}>
                {run.detail}
              </p>
            {/if}
            {#if isOpen && run.output}
              <div class="rounded-md border bg-background/80 p-2.5 text-sm text-foreground">
                {#if run.state === "held"}
                  <p class="mb-1.5 text-xs font-medium text-coral">
                    Held and not sent to Telegram. Read-only view:
                  </p>
                {/if}
                <p class="whitespace-pre-wrap break-words">{run.output}</p>
              </div>
            {/if}
          </li>
        {/each}
      </ul>
      {#if allRuns.length > 10}
        <div>
          <Button
            variant="ghost"
            size="xs"
            onclick={() => (runs.showAll = { ...runs.showAll, [job.id]: !runs.showAll[job.id] })}
          >
            {runs.showAll[job.id] ? "Show latest 10" : `Show all ${allRuns.length} runs`}
          </Button>
        </div>
      {/if}
    {/if}
  </div>
</div>
