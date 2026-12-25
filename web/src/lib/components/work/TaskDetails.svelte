<script lang="ts">
  import CircleStop from "@lucide/svelte/icons/circle-stop";
  import Download from "@lucide/svelte/icons/download";
  import Globe from "@lucide/svelte/icons/globe";
  import Trash from "@lucide/svelte/icons/trash-2";
  import ResultText from "$lib/components/code/ResultText.svelte";
  import { Button } from "$lib/components/ui/button";
  import type { WorkItem } from "$lib/work-items";
  import { stepsLabel } from "./desk-tasks";

  // One task opened out: its facts, receipts, what it brought back, and cancel or delete. Each look words the task's
  // first line (`summary`) and sizes the two long boxes.
  let { item, summary, resultClass, errorClass, disabled, oncancel, ondelete }: {
    item: WorkItem; summary: string; resultClass: string; errorClass: string; disabled: boolean;
    oncancel: () => void; ondelete: () => void;
  } = $props();
</script>

<dl class="grid grid-cols-[auto_1fr] gap-x-4 gap-y-1.5 text-body">
  <dt class="text-muted-foreground">Task</dt>
  <dd class="tabular-nums">{summary}</dd>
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
    <ResultText text={item.task.result} class={resultClass} />
  </figure>
{/if}
{#if item.task.error && item.task.status !== "waiting_owner"}
  <p class={errorClass}>{item.task.error}</p>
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
    <Button size="sm" variant="outline" {disabled} onclick={oncancel}>
      <CircleStop data-icon="inline-start" aria-hidden="true" /> Cancel task
    </Button>
  {:else}
    <Button size="sm" variant="destructive" {disabled} onclick={ondelete}>
      <Trash data-icon="inline-start" aria-hidden="true" /> Delete task
    </Button>
  {/if}
</div>
