<script lang="ts">
  import type { SpendView } from "$lib/api";
  import EstimateMark from "$lib/components/kit/EstimateMark.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import * as Card from "$lib/components/ui/card";
  import { Progress } from "$lib/components/ui/progress";
  import { FILL, money } from "./spend";

  // This month, area by area, each against its own limit.
  let { data, class: className }: { data: SpendView; class: string } = $props();
</script>

<Card.Root class={className} aria-labelledby="spend-areas-title">
  <Card.Header>
    <Card.Title id="spend-areas-title" class="text-lg">This month by area</Card.Title>
  </Card.Header>
  <Card.Content>
    <ul class="divide-y border-t">
      {#each data.areas as area (area.area)}
        <li class="grid grid-cols-[auto_minmax(0,1fr)_auto] items-center gap-x-3 gap-y-1 py-3">
          <svg viewBox="0 0 10 10" class="size-2.5" aria-hidden="true"><rect width="10" height="10" rx="2" class={FILL[area.area]} /></svg>
          <span class="flex min-w-0 items-center gap-1">
            <span class="truncate">{area.label}</span>
            <InfoGlyph label={`About ${area.label}`}>{area.help}</InfoGlyph>
          </span>
          <span class="text-right text-sm">
            <span class="font-mono">{#if area.estimated}<EstimateMark />{/if}{money(area.spent)}</span>
            {#if area.cap}<span class="text-muted-foreground"> of {money(area.cap)}</span>{/if}
          </span>
          {#if area.cap}
            <div class="col-start-2 col-end-4">
              <Progress value={Math.min(area.spent, area.cap)} max={area.cap} aria-label={`${area.label}: ${money(area.spent)} of ${money(area.cap)}`} />
              {#if (area.left ?? 0) <= 0}<p class="mt-1 text-sm text-coral">At its limit: this work waits until the 1st.</p>{/if}
            </div>
          {/if}
        </li>
      {/each}
    </ul>
  </Card.Content>
</Card.Root>
