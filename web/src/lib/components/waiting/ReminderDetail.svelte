<script lang="ts">
  import CircleAlert from "@lucide/svelte/icons/circle-alert";
  import { Button } from "$lib/components/ui/button";

  let {
    text = "",
    canApprove = true,
    unavailable = "",
    canMakeJob = false,
    busy = false,
    onmakejob,
  }: {
    text?: string;
    canApprove?: boolean;
    unavailable?: string;
    canMakeJob?: boolean;
    busy?: boolean;
    onmakejob?: () => void;
  } = $props();

  const note = $derived(canApprove ? "" : unavailable || text);
  const schedule = $derived(
    canApprove
      ? text
      : unavailable && text.endsWith(unavailable)
        ? text.slice(0, -unavailable.length).trim()
        : "",
  );
</script>

{#if schedule}
  <p class="whitespace-pre-line break-words">{schedule}</p>
{/if}
{#if note}
  <div class="flex flex-wrap items-center justify-between gap-2 rounded-lg border border-status-waiting/45 bg-raised px-3 py-2 text-sm">
    <p class="flex min-w-0 flex-1 items-start gap-2">
      <CircleAlert class="mt-0.5 size-4 shrink-0 text-status-waiting" aria-hidden="true" />
      <span class="whitespace-pre-line break-words">{note}</span>
    </p>
    {#if canMakeJob && onmakejob}
      <Button variant="secondary" size="sm" disabled={busy} onclick={onmakejob}>Make it a job</Button>
    {/if}
  </div>
{/if}
