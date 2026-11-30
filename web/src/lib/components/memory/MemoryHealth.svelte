<script lang="ts">
  import CircleX from "@lucide/svelte/icons/circle-x";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import Stethoscope from "@lucide/svelte/icons/stethoscope";
  import type { MemoryHealth } from "$lib/api";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { ago } from "$lib/components/kit/status";
  import { Button } from "$lib/components/ui/button";
  import { cn } from "$lib/utils";

  // The Memory page's health line (dom/memory_doctor.py): when Dom last checked his notes, what that left for the
  // owner (fixes in Waiting for you above, questions in the DM), a last attempt that failed, the notes almost full,
  // and Run now.
  let {
    health,
    busy = false,
    onrun,
    onopen,
    class: className,
  }: {
    health: MemoryHealth;
    busy?: boolean;
    onrun: () => void;
    onopen: (file: string) => void;
    class?: string;
  } = $props();

  const plural = (n: number, one: string, many: string) => `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;
  const short = (file: string) => file.replace(/^(private|memory)\//, "");
  const cut = $derived(health.status === "partial" || health.status === "held" || health.status === "unanswered");
  // What the last check left, after "Checked 2 hr. ago": each part after a middle dot.
  const left = $derived(
    [
      // Named as memory health's own, so it never reads as the whole of Waiting for you.
      health.fixes
        ? `${plural(health.fixes, "memory-health fix", "memory-health fixes")} in ${plural(health.fix_notes, "note", "notes")} ${health.fixes === 1 ? "waits" : "wait"} for you`
        : "no memory-health fixes pending",
      health.questions ? `${plural(health.questions, "question", "questions")} for you in your DM` : "",
      cut ? "the rest at his next downtime" : health.status === "no-jev" ? "simple checks only, with no decisions model set up" : "",
    ].filter(Boolean),
  );
</script>

<section
  aria-labelledby="memory-health-title"
  class={cn("flex flex-wrap items-start gap-x-2.5 gap-y-2 rounded-xl border bg-surface px-4 py-3 text-sm", className)}
>
  <Stethoscope class="mt-0.5 size-4 shrink-0 text-muted-foreground" aria-hidden="true" />
  <div class="grid min-w-0 flex-1 basis-64 gap-1">
    <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
      <h2 id="memory-health-title" class="font-medium">Memory health</h2>
      <InfoGlyph label="About memory health">
        While he's offline or asleep, Dom reads his notes for lines that disagree, repeat, have run out of date, claim
        what he can do, or were left by another assistant. Each fix waits for you in Waiting for you, grouped by note;
        nothing changes until you approve. When two lines disagree he asks you in your DM instead.
      </InfoGlyph>
    </div>
    <p role="status" class="text-muted-foreground">
      {#if !health.enabled}
        Off. Dom checks his notes once <a href="/app/system?section=permissions" class="text-foreground underline decoration-border underline-offset-4 hover:decoration-current">Let Dom edit his own memory</a> is on.
      {:else if health.running}
        Checking his notes now…
      {:else if !health.last_run}
        Not checked yet. Dom looks while he's offline or asleep.
      {:else}
        <span class="text-foreground">Checked <time datetime={health.last_run}>{ago(health.last_run)}</time></span>{#each left as part (part)}{" · "}{part}{/each}
      {/if}
    </p>
    {#if health.enabled && !health.running && health.failed_at}
      <p class="flex items-start gap-1.5">
        <CircleX class="mt-0.5 size-4 shrink-0 text-status-failed" aria-hidden="true" />
        <span>
          <span class="text-foreground">Last attempt failed <time datetime={health.failed_at}>{ago(health.failed_at)}</time></span><!--
          --><span class="text-muted-foreground">{#if health.failure}: <span class="break-words">{health.failure}</span>{/if}. He tries again at his next downtime.</span>
        </span>
      </p>
    {/if}
    {#if health.full.length}
      <p>
        Almost full:
        {#each health.full as note, i (note.file)}<!--
          --><button type="button" class="font-mono text-[0.8125rem] break-all underline decoration-border underline-offset-4 hover:decoration-current" onclick={() => onopen(note.file)}>{short(note.file)}</button><!--
          --> <span class="text-muted-foreground">({note.used.toLocaleString("en-US")} of {note.limit.toLocaleString("en-US")})</span>{i < health.full.length - 1 ? ", " : ""}<!--
        -->{/each}.
        <span class="text-muted-foreground">New facts wait for room once a note is full.</span>
      </p>
    {/if}
  </div>
  <Button
    variant="outline"
    size="sm"
    class="ml-auto"
    disabled={busy || health.running || !health.enabled}
    title="Dom checks his notes now instead of at his next downtime"
    onclick={onrun}
  >
    {#if health.running}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" />{/if}
    Run now
  </Button>
</section>
