<script lang="ts">
  import Timer from "@lucide/svelte/icons/timer";
  import { onMount } from "svelte";
  import type { PendingSend } from "$lib/api";
  import { Button } from "$lib/components/ui/button";
  import ReviewItem from "./ReviewItem.svelte";

  // A message Dom drafted that goes out by itself when the time is up. The countdown is read from the clock against
  // the moment it is due, so a tab left open never shows a stale number; at zero the page asks for the list again.
  // Before the preview reaches the owner's DM there is no countdown (seconds_left is null): the window starts then,
  // and the page asks again shortly.
  let { item, busy, oncancel, ondue }: { item: PendingSend; busy: boolean; oncancel: (id: number) => void; ondue: () => void } = $props();
  // The due moment is read when the list arrives, so a reload (which keeps this card, keyed by id) corrects it.
  const dueAt = $derived(item.seconds_left === null ? null : Date.now() + item.seconds_left * 1000);
  let now = $state(Date.now());
  const left = $derived(dueAt === null || item.seconds_left === null ? null
    : Math.min(item.seconds_left, Math.max(0, Math.ceil((dueAt - now) / 1000))));
  const words = $derived(left === null ? "" : left >= 60 ? `${Math.floor(left / 60)} min ${String(left % 60).padStart(2, "0")} s` : `${left} s`);

  onMount(() => {
    let ticks = 0;
    let dueTimer: ReturnType<typeof setTimeout> | null = null;
    let askedAt: number | null = null;
    const timer = setInterval(() => {
      now = Date.now();
      ticks += 1;
      if (dueAt !== null && dueAt <= now) {
        if (askedAt === null && dueTimer === null) {
          dueTimer = setTimeout(() => {
            dueTimer = null;
            if (dueAt === null || dueAt > Date.now()) return;
            askedAt = Date.now();
            ondue(); // the worker has had a moment to send it
          }, 1500);
        } else if (askedAt !== null && now - askedAt >= 3000) {
          askedAt = now;
          ondue(); // still listed at zero: keep checking every few seconds
        }
      } else {
        if (dueTimer !== null) {
          clearTimeout(dueTimer);
          dueTimer = null;
        }
        askedAt = null;
        if (dueAt === null && ticks % 3 === 0) ondue(); // still waiting to be shown: look again
      }
    }, 1000);
    return () => {
      clearInterval(timer);
      if (dueTimer !== null) clearTimeout(dueTimer);
    };
  });
</script>

<ReviewItem kind="Sending soon" title={`To ${item.title}`} icon={Timer} id={item.proposal_id}>
  <pre class="max-h-64 overflow-auto rounded-lg border bg-raised/50 p-3 font-mono text-[0.8rem] break-words whitespace-pre-wrap">{item.text}</pre>
  <p>{item.reason}</p>
  <p class="text-muted-foreground" role="timer" aria-live="off">
    {left === null ? "Being shown to you in your DM first, then it goes out by itself" : left > 0 ? `Goes out by itself in ${words}` : "Sending now…"} · cancel it here or in your DM
  </p>
  {#snippet actions()}
    <Button variant="destructive" disabled={busy || left === 0} onclick={() => oncancel(item.id)}>Cancel send</Button>
  {/snippet}
</ReviewItem>
