<script lang="ts">
  import type { SpendView } from "$lib/api";
  import EstimateMark from "$lib/components/kit/EstimateMark.svelte";
  import { dayLabel, money } from "./spend";

  // The 30 days as a table, for reading every figure.
  let { data, class: className }: { data: SpendView; class: string } = $props();
</script>

<details class={className}>
  <summary class="cursor-pointer text-sm font-medium">Show as a table</summary>
  <div class="mt-3 overflow-x-auto">
    <table class="w-full min-w-[36rem] text-sm">
      <caption class="sr-only">Daily spend by area, last 30 days</caption>
      <thead>
        <tr class="text-left text-muted-foreground">
          <th scope="col" class="py-1.5 pr-3 font-medium">Day</th>
          {#each data.areas as area (area.area)}<th scope="col" class="px-2 py-1.5 text-right font-medium">{area.label}</th>{/each}
          <th scope="col" class="py-1.5 pl-3 text-right font-medium">Total</th>
        </tr>
      </thead>
      <tbody>
        {#each [...data.daily].reverse() as day (day.date)}
          <tr class="border-t">
            <th scope="row" class="py-1.5 pr-3 text-left font-normal">{dayLabel(day.date)}</th>
            {#each data.areas as area (area.area)}<td class="px-2 py-1.5 text-right font-mono">{money(day.areas[area.area] ?? 0)}</td>{/each}
            <td class="py-1.5 pl-3 text-right font-mono">{#if day.estimated}<EstimateMark />{/if}{money(day.spent)}</td>
          </tr>
        {/each}
      </tbody>
    </table>
  </div>
</details>
