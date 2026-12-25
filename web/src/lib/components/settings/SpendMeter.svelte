<script lang="ts">
  import EstimateMark from "$lib/components/kit/EstimateMark.svelte";
  import * as Card from "$lib/components/ui/card";
  import { Progress } from "$lib/components/ui/progress";
  import { money } from "./spend";

  // Spend against one cap: today's, or the month's.
  let { id, title, spent, estimated, cap, left, off, note = "" }: {
    id: string; title: string; spent: number; estimated: boolean; cap: number | null; left: number | null; off: string; note?: string;
  } = $props();
</script>

<Card.Root aria-labelledby={id}>
  <Card.Header>
    <Card.Title id={id} class="text-lg">{title}</Card.Title>
  </Card.Header>
  <Card.Content class="grid gap-2">
    <p class="font-mono text-3xl font-semibold tracking-tight">{#if estimated}<EstimateMark />{/if}{money(spent)}</p>
    {#if cap}
      <Progress value={Math.min(spent, cap)} max={cap} aria-label={`${title}: ${money(spent)} of ${money(cap)}`} />
      <p class="text-sm text-muted-foreground">of {money(cap)} · <span class="font-mono">{money(left ?? 0)}</span> left</p>
      {#if (left ?? 0) <= 0}<p class="text-sm font-medium text-coral">Cap reached: friends' chats and background work wait.</p>{/if}
    {:else}
      <p class="text-sm text-muted-foreground">{off}</p>
    {/if}
    {#if note}<p class="text-sm text-muted-foreground">{note}</p>{/if}
  </Card.Content>
</Card.Root>
