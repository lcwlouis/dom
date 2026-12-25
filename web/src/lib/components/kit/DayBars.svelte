<script lang="ts" module>
  /** One day's bar. `ref` is the day's stable key (its date); `value` sizes the bar; `amount` is how it reads ("$0.48"). */
  export type Day = { ref: string; label: string; full: string; value: number; amount: string };
</script>

<script lang="ts">
  import { cn } from "$lib/utils";

  // A few days as bars to pick one from (a week of spend). The selected day stays marked, filled in the attention
  // colour with its label in bold and a dot beneath, while another day is only being inspected: hovering or focusing a
  // bar outlines it and the readout names both, "Selected … · Looking at …", so a hover never passes for the choice.
  // Each bar is a toggle button with its full date and amount as its name; the numbers are also the readout's text.
  let {
    days,
    selected = $bindable(),
    label,
    inspecting = $bindable(null),
  }: { days: Day[]; selected?: string; label: string; inspecting?: string | null } = $props();

  const maxVal = $derived(Math.max(...days.map((day) => day.value), 0));
  const top = $derived(maxVal > 0 ? maxVal : 1);
  const picked = $derived(days.find((day) => day.ref === selected));
  const looked = $derived(inspecting && inspecting !== selected ? days.find((day) => day.ref === inspecting) : undefined);
</script>

<!-- Seven bars need 332 px (44 px each, 4 px apart). In a narrower host the gaps close, and narrower still the strip
     scrolls sideways inside its own padding, which keeps the focus ring clear; a bar never shrinks below 44 px or leaves
     its card. A focused bar scrolls itself fully into view, ring included (scroll-px-1), so the keyboard reaches every day. -->
<div role="group" aria-label={label} class="@container grid min-w-0 gap-2">
  <!-- Only the choice is announced; what the pointer passes over is not, so moving across the bars stays quiet. -->
  <p class="min-h-5 text-meta text-muted-foreground">
    <span aria-live="polite">{#if picked}Selected <strong class="font-semibold text-foreground">{picked.full}, {picked.amount}</strong>{:else}Pick a day{/if}</span>
    {#if looked}<span> · Looking at {looked.full}, {looked.amount}</span>{/if}
  </p>
  <div data-day-strip class="-m-1 flex scroll-px-1 items-end gap-1 overflow-x-auto p-1 @max-[21rem]:gap-0">
    {#each days as day (day.ref)}
      {@const here = day.ref === selected}
      <button
        type="button"
        aria-pressed={here}
        aria-label={`${day.full}, ${day.amount}`}
        onclick={() => (selected = day.ref)}
        onpointerenter={() => (inspecting = day.ref)}
        onpointerleave={() => (inspecting = null)}
        onfocus={(event) => {
          inspecting = day.ref;
          // Chromium leaves a partly visible button where it is; bring all of it, and its ring, into the strip's view.
          event.currentTarget.scrollIntoView({ block: "nearest", inline: "nearest" });
        }}
        onblur={() => (inspecting = null)}
        class="group flex min-h-11 min-w-11 flex-1 flex-col items-center gap-1.5 rounded-xl px-1 pt-2 pb-1.5 text-caption text-muted-foreground"
      >
        <span class="flex h-28 w-full max-w-9 items-end">
          <span
            class={cn(
              "w-full rounded-t-md transition-colors duration-(--motion-quick)",
              here ? "bg-look-attention" : "bg-look-bar",
              !here && inspecting === day.ref && "bg-signal outline-2 outline-offset-1 outline-signal outline-dashed",
            )}
            style:height={`${Math.max(4, (day.value / top) * 100)}%`}
          ></span>
        </span>
        <span class={cn(here && "font-semibold text-foreground")}>{day.label}</span>
        <span class={cn("size-1.5 rounded-full", here ? "bg-look-attention" : "bg-transparent")}></span>
      </button>
    {/each}
  </div>
</div>
