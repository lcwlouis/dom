<script lang="ts">
  import Timer from "@lucide/svelte/icons/timer";
  import { onMount } from "svelte";
  import type { PendingSend } from "$lib/api";
  import { Button } from "$lib/components/ui/button";
  import ReviewItem from "./ReviewItem.svelte";

  // A message Dom drafted that goes out by itself when the time is up. The countdown is read from the clock against
  // the moment it is due, so a tab left open never shows a stale number; at zero the page asks for the list again.
  let { item, busy, oncancel, ondue }: { item: PendingSend; busy: boolean; oncancel: (id: number) => void; ondue: () => void } = $props();
  // svelte-ignore state_referenced_locally: the due moment is fixed when the card appears; a list reload keeps this card (keyed by id) and its time
  const dueAt = Date.now() + item.seconds_left * 1000;
  let now = $state(Date.now());
  const left = $derived(Math.max(0, Math.ceil((dueAt - now) / 1000)));
  const words = $derived(left >= 60 ? `${Math.floor(left / 60)} min ${String(left % 60).padStart(2, "0")} s` : `${left} s`);

  onMount(() => {
    const timer = setInterval(() => {
      now = Date.now();
      if (dueAt - now <= 0) {
        clearInterval(timer);
        setTimeout(ondue, 1500); // the worker has had a moment to send it
      }
    }, 1000);
    return () => clearInterval(timer);
  });
</script>

<ReviewItem kind="Sending soon" title={`To ${item.title}`} icon={Timer} id={item.proposal_id}>
  <pre class="max-h-64 overflow-auto rounded-lg border bg-raised/50 p-3 font-mono text-[0.8rem] break-words whitespace-pre-wrap">{item.text}</pre>
  <p>{item.reason}</p>
  <p class="text-muted-foreground" role="timer" aria-live="off">
    {left > 0 ? `Goes out by itself in ${words}` : "Sending now…"} · cancel it here or in your DM
  </p>
  {#snippet actions()}
    <Button variant="destructive" disabled={busy || left === 0} onclick={() => oncancel(item.id)}>Cancel send</Button>
  {/snippet}
</ReviewItem>
