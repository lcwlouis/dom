<script lang="ts">
  import CircleAlert from "@lucide/svelte/icons/circle-alert";

  let {
    text = "",
    canApprove = true,
    unavailable = "",
  }: {
    text?: string;
    canApprove?: boolean;
    unavailable?: string;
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
  <p class="flex items-start gap-2 rounded-lg border border-status-waiting/45 bg-raised px-3 py-2 text-sm">
    <CircleAlert class="mt-0.5 size-4 shrink-0 text-status-waiting" aria-hidden="true" />
    <span class="whitespace-pre-line break-words">{note}</span>
  </p>
{/if}
