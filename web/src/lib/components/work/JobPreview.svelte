<script lang="ts">
  import type { JobRun } from "$lib/api";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import { money, runStateLabel, runTone } from "./job-labels";

  // A preview's outcome, until it is dismissed or the job changes.
  let { preview, ondismiss }: {
    preview: { state: string; text: string | null; cost: number; detail: string } | undefined;
    ondismiss: () => void;
  } = $props();
</script>

{#if preview}
  <div class="rounded-lg border bg-raised/40 p-3 text-sm" role="status" aria-live="polite">
    <div class="flex flex-wrap items-center justify-between gap-2">
      <div class="flex flex-wrap items-center gap-2">
        <Badge variant={runTone(preview.state as JobRun["state"])}>
          Preview · {runStateLabel(preview.state as JobRun["state"])}
        </Badge>
        {#if preview.cost > 0}<span class="font-mono text-xs text-muted-foreground">{money(preview.cost)}</span>{/if}
        {#if preview.detail}<span class="inline-block text-xs text-muted-foreground first-letter:uppercase">{preview.detail}</span>{/if}
      </div>
      <Button variant="ghost" size="xs" onclick={ondismiss}>
        Dismiss
      </Button>
    </div>
    {#if preview.text}
      <p class="mt-2 whitespace-pre-wrap break-words text-sm">{preview.text}</p>
    {:else}
      <p class="mt-2 text-xs text-muted-foreground">No message produced.</p>
    {/if}
  </div>
{/if}
