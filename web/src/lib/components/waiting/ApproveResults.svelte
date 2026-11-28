<script lang="ts">
  import X from "@lucide/svelte/icons/x";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import StatusGlyph from "$lib/components/kit/StatusGlyph.svelte";
  import { cn } from "$lib/utils";
  import type { Outcome } from "./review";

  // What Approve all did, item by item: approved, still pending (and why) or skipped (and why). The approved ones
  // have left the list, so this is where they are named; it stays until dismissed.
  let { outcomes, ondismiss }: { outcomes: Outcome[]; ondismiss: () => void } = $props();
  const uid = $props.id();
  const count = (status: Outcome["status"]) => outcomes.filter((outcome) => outcome.status === status).length;
  const summary = $derived(
    [
      `${count("approved")} approved`,
      count("failed") ? `${count("failed")} still pending` : "",
      count("skipped") ? `${count("skipped")} skipped` : "",
    ].filter(Boolean).join(" · "),
  );
  const GLYPH = { approved: "done", failed: "failed", skipped: "cancelled" } as const;
  const why = (outcome: Outcome) =>
    outcome.status === "approved" ? "Approved" : outcome.status === "failed" ? `Still pending: ${outcome.why}` : `Skipped: ${outcome.why}`;
</script>

<section aria-labelledby={`${uid}-title`} class="rounded-xl border bg-surface p-4 shadow-[0_18px_40px_-28px_var(--shadow)]">
  <div class="flex items-start gap-3">
    <div class="min-w-0 flex-1">
      <h3 id={`${uid}-title`} class="font-medium">Approve all</h3>
      <p role="status" class="text-sm text-muted-foreground">{summary}</p>
    </div>
    <IconButton label="Dismiss these results" icon={X} onclick={ondismiss} />
  </div>
  <ul class="mt-3 grid gap-2.5 border-t pt-3" aria-label="What Approve all did">
    {#each outcomes as outcome (outcome.id)}
      <li class="flex items-start gap-2.5 text-sm">
        <StatusGlyph status={GLYPH[outcome.status]} class="mt-0.5" />
        <div class="min-w-0 flex-1">
          <p class="[overflow-wrap:anywhere]"><span class="font-mono text-muted-foreground">#{outcome.id}</span> {outcome.title}</p>
          <p class={cn("text-meta [overflow-wrap:anywhere]", outcome.status === "failed" ? "text-coral" : "text-muted-foreground")}>{why(outcome)}</p>
        </div>
      </li>
    {/each}
  </ul>
</section>
