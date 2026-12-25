<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import { onMount } from "svelte";
  import { ApiError, getJSON, remembered, send, type SpendView } from "$lib/api";
  import EstimateMark from "$lib/components/kit/EstimateMark.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Switch } from "$lib/components/ui/switch";
  import CapField from "./CapField.svelte";
  import SpendAreas from "./SpendAreas.svelte";
  import SpendMeter from "./SpendMeter.svelte";
  import SpendTable from "./SpendTable.svelte";
  import { capProblems, capsBody, capsChanged, dayLabel, draftOf, FILL, money, resets, type SpendDraft } from "./spend";
  import type { Destination, Tab } from "$lib/nav";
  import { toast } from "$lib/toast.svelte";
  import { cn } from "$lib/utils";

  // Spend limits in the app (E86): today against the daily cap, the month against the monthly one, each area with
  // its own limit, 30 days by area, and the caps themselves. Every figure comes from the recorded calls.
  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  let view = $state<SpendView | null>(null);
  let failed = $state("");
  let saving = $state(false);
  let conflict = $state(false);
  let draft = $state<SpendDraft | null>(null);

  function show(loaded: SpendView) {
    view = loaded;
    conflict = false;
    draft = draftOf(loaded);
  }

  async function load() {
    try {
      show(await getJSON<SpendView>("/api/spend", undefined, { keep: true }));
      failed = "";
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  // What the last visit read shows at once while a fresh read runs (stale-while-revalidate, $lib/api).
  const kept = remembered<SpendView>("/api/spend");
  if (kept) show(kept);
  onMount(load);

  const problems = $derived(capProblems(draft));
  const valid = $derived(Object.keys(problems).length === 0);
  const body = $derived(capsBody(view, draft, valid));
  const changed = $derived(capsChanged(view, body));

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!body || !changed || saving || conflict) return;
    saving = true;
    try {
      show(await send<SpendView>("/api/spend/caps", body));
      toast.show("ok", "Spend limits saved. They apply at once.");
    } catch (error) {
      conflict = error instanceof ApiError && error.status === 409;
    } finally {
      saving = false;
    }
  }

  const BAR = 10; // each day's slot in the chart's 300-wide box
  const HEIGHT = 100;

  function chart(data: SpendView) {
    const top = Math.max(...data.daily.map((day) => day.spent), data.today.cap ?? 0, 0.01);
    const scale = (value: number) => (value / top) * (HEIGHT - 4);
    return {
      top,
      cap: data.today.cap ? HEIGHT - scale(data.today.cap) : null,
      days: data.daily.map((day, index) => {
        let y = HEIGHT;
        const parts = data.areas
          .map((area) => ({ area: area.area, label: area.label, spent: day.areas[area.area] ?? 0 }))
          .filter((part) => part.spent > 0)
          .map((part) => {
            const height = Math.max(scale(part.spent), 0.8);
            y -= height;
            return { ...part, y, height };
          });
        return { ...day, x: index * BAR, parts };
      }),
    };
  }

  let hovered = $state<string | null>(null);
</script>

<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb} />
<PageTabs {destination} {tab} />

{#if view === null && failed}
  <StatusNote tone="error" title="Couldn't load spend" detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="outline" onclick={load}>Try again</Button>
  </StatusNote>
{:else if view === null || draft === null}
  <Skeleton shape="panels" count={3} label="Loading spend…" />
{:else}
  {@const data = view}
  {@const plot = chart(data)}
  {@const estimates = data.daily.some((day) => day.estimated)}
  <div class="grid gap-4 md:grid-cols-2">
    <SpendMeter id="spend-today" title="Today" spent={data.today.spent} estimated={data.today.estimated} cap={data.today.cap} left={data.today.left} off="No daily cap." />
    <SpendMeter
      id="spend-month" title="This month" spent={data.month.spent} estimated={data.month.estimated} cap={data.month.cap} left={data.month.left} off="No monthly cap."
      note={`Resets on ${resets(data.month_ends)}.${data.one_off_room !== null ? ` Event days may still draw ${money(data.one_off_room)}.` : ""}`}
    />
  </div>

  <SpendAreas {data} class="mt-4" />

  <Card.Root class="mt-4" aria-labelledby="spend-chart-title">
    <Card.Header>
      <Card.Title id="spend-chart-title" class="text-lg">Last 30 days</Card.Title>
      <Card.Description>
        Daily spend by area{data.today.cap ? ", with the daily cap as a dashed line" : ""}.
        {#if estimates}<EstimateMark /> marks a day that includes an estimated cost.{/if}
      </Card.Description>
    </Card.Header>
    <Card.Content>
      <figure>
        <div class="flex justify-between text-xs text-muted-foreground" aria-hidden="true">
          <span class="font-mono">{money(plot.top)}</span>
          <span>
            {#if hovered}
              {@const day = data.daily.find((day) => day.date === hovered)}
              {dayLabel(hovered)}: {#if day?.estimated}<EstimateMark />{/if}{money(day?.spent ?? 0)}
            {/if}
          </span>
        </div>
        <svg
          viewBox={`0 0 ${BAR * data.daily.length} ${HEIGHT}`}
          preserveAspectRatio="none"
          class="mt-1 h-44 w-full"
          role="img"
          aria-label={`Daily spend by area over the last 30 days, from ${money(0)} to ${money(plot.top)}.${estimates ? " Days marked ≈ include an estimated cost." : ""} The table below has every figure.`}
        >
          <line x1="0" x2={BAR * data.daily.length} y1={HEIGHT - 0.25} y2={HEIGHT - 0.25} class="stroke-line" stroke-width="0.5" vector-effect="non-scaling-stroke" />
          {#each plot.days as day (day.date)}
            <g role="presentation" onpointerenter={() => (hovered = day.date)} onpointerleave={() => (hovered = null)}>
              <title>{dayLabel(day.date)}: {day.estimated ? "≈" : ""}{money(day.spent)}{day.parts.map((part) => `\n${part.label}: ${money(part.spent)}`).join("")}</title>
              <!-- A taller hit target than the bar itself. -->
              <rect x={day.x} y="0" width={BAR} height={HEIGHT} class="fill-transparent" />
              {#each day.parts as part (part.area)}
                <rect x={day.x + 1} y={part.y} width={BAR - 2} height={part.height} class={cn(FILL[part.area], "stroke-surface")} stroke-width="1.5" vector-effect="non-scaling-stroke" />
              {/each}
            </g>
          {/each}
          {#if plot.cap !== null}
            <line x1="0" x2={BAR * data.daily.length} y1={plot.cap} y2={plot.cap} class="stroke-muted-foreground" stroke-width="1" stroke-dasharray="4 3" vector-effect="non-scaling-stroke" />
          {/if}
        </svg>
        {#if estimates}
          <!-- One mark under each day that holds an estimate, centred on its bar (the table says it too). -->
          <div class="relative mt-1 h-4 text-xs leading-4 text-muted-foreground" aria-hidden="true">
            {#each data.daily as day, index (day.date)}
              {#if day.estimated}<span class="absolute -translate-x-1/2" style:left={`${((index + 0.5) / data.daily.length) * 100}%`}><EstimateMark /></span>{/if}
            {/each}
          </div>
        {/if}
        <div class="mt-1 flex justify-between text-xs text-muted-foreground" aria-hidden="true">
          <span>{dayLabel(data.daily[0]?.date ?? data.month_ends)}</span>
          <span>{dayLabel(data.daily.at(-1)?.date ?? data.month_ends)}</span>
        </div>
        <figcaption>
          <ul class="mt-3 flex flex-wrap gap-x-4 gap-y-1 text-xs text-muted-foreground" aria-label="Chart key">
            {#each data.areas as area (area.area)}
              <li class="flex items-center gap-1.5">
                <svg viewBox="0 0 10 10" class="size-2.5" aria-hidden="true"><rect width="10" height="10" rx="2" class={FILL[area.area]} /></svg>{area.label}
              </li>
            {/each}
          </ul>
        </figcaption>
      </figure>
      <SpendTable {data} class="mt-4" />
    </Card.Content>
  </Card.Root>

  <Card.Root class="mt-4" role="region" aria-labelledby="spend-caps-title">
    <Card.Header>
      <Card.Title id="spend-caps-title" class="text-lg">Caps</Card.Title>
      <Card.Description>Empty or zero turns a cap off. OpenRouter's own key limits stay as a second safety net.</Card.Description>
    </Card.Header>
    <Card.Content>
      <form onsubmit={save} class="grid gap-5" novalidate>
        <div class="grid gap-4 sm:grid-cols-2">
          <CapField id="cap-daily" label="Daily cap" help={data.help.daily_spend_cap_usd} get={() => draft!.daily} set={(text) => (draft!.daily = text)} problem={problems.daily} disabled={saving} inputClass="h-9 pl-7 font-mono" />
          <CapField id="cap-monthly" label="Monthly cap" help={data.help.monthly_spend_cap_usd} get={() => draft!.monthly} set={(text) => (draft!.monthly = text)} problem={problems.monthly} disabled={saving} inputClass="h-9 pl-7 font-mono" />
        </div>
        <div class="flex items-center justify-between gap-3 rounded-xl border bg-raised/30 px-3.5 py-3">
          <span class="flex items-center gap-1">
            <label for="cap-owner-dm" class="text-sm">Caps apply to your DM too</label>
            <InfoGlyph label="About caps in your DM">{data.help.cap_owner_dm}</InfoGlyph>
          </span>
          <Switch id="cap-owner-dm" bind:checked={draft.ownerDm} disabled={saving} />
        </div>
        <fieldset class="grid gap-3">
          <legend class="mb-2 flex items-center gap-1 text-sm font-medium">
            Monthly limit by area <InfoGlyph label="About area limits">{data.help.area_caps}</InfoGlyph>
          </legend>
          <div class="grid gap-4 sm:grid-cols-2 lg:grid-cols-3">
            {#each data.areas as area (area.area)}
              <CapField id={`cap-area-${area.area}`} label={area.label} help="" get={() => draft!.areas[area.area]} set={(text) => (draft!.areas[area.area] = text)} problem={problems[area.area]} disabled={saving} inputClass="h-9 pl-7 font-mono" />
            {/each}
          </div>
        </fieldset>
        <div class="flex flex-wrap items-center gap-3">
          <Button type="submit" disabled={!valid || !changed || saving || conflict}>
            {#if saving}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…{:else}Save caps{/if}
          </Button>
          {#if conflict}
            <p role="alert" class="text-sm text-coral">Review the latest limits before saving again. Reloading replaces your draft.</p>
            <Button type="button" variant="outline" onclick={load}>Reload limits</Button>
            {#if failed}<p role="alert" class="text-sm text-coral">Could not reload limits.</p>{/if}
          {:else if changed}
            <Button type="button" variant="ghost" onclick={() => show(data)} disabled={saving}>Undo changes</Button>
          {/if}
        </div>
      </form>
    </Card.Content>
  </Card.Root>
{/if}
