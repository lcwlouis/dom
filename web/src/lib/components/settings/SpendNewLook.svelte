<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import { onMount } from "svelte";
  import { ApiError, getJSON, send, type SpendView } from "$lib/api";
  import EstimateMark from "$lib/components/kit/EstimateMark.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import SettingsSurface from "./SettingsSurface.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Switch } from "$lib/components/ui/switch";
  import CapField from "./CapField.svelte";
  import SpendAreas from "./SpendAreas.svelte";
  import SpendMeter from "./SpendMeter.svelte";
  import SpendTable from "./SpendTable.svelte";
  import { capProblems, capsBody, capsChanged, dayLabel, draftOf, money, resets, type SpendDraft } from "./spend";
  import type { Destination, Tab } from "$lib/nav";
  import { toast } from "$lib/toast.svelte";
  import DayBars from "$lib/components/kit/DayBars.svelte";

  // Spend limits in the app (E86): today against the daily cap, the month against the monthly one, each area with
  // its own limit, 30 days by area, and the caps themselves. Every figure comes from the recorded calls.
  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  let view = $state<SpendView | null>(null);
  let failed = $state("");
  let saving = $state(false);
  let conflict = $state(false);
  let selected = $state<string>();
  let draft = $state<SpendDraft | null>(null);

  function show(loaded: SpendView) {
    view = loaded;
    conflict = false;
    if (!loaded.daily.some(day => day.date === selected)) selected = loaded.daily.at(-1)?.date;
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

  // Start at the most recent day without moving the page or taking keyboard focus.
  function recent(node: HTMLElement) {
    const strip = node.querySelector<HTMLElement>("[data-day-strip]");
    if (strip) strip.scrollLeft = strip.scrollWidth;
  }
</script>

<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb} />

<SettingsSurface {destination} {tab}>
{#if view === null && failed}
  <StatusNote tone="error" title="Couldn't load spend" detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="outline" onclick={load}>Try again</Button>
  </StatusNote>
{:else if view === null || draft === null}
  <Skeleton shape="panels" count={3} label="Loading spend…" />
{:else}
  {@const data = view}
  {@const picked = data.daily.find(day => day.date === selected)}
  {@const bars = data.daily.map(day => ({
    ref: day.date, full: dayLabel(day.date), label: day.date.slice(-2), value: day.spent,
    amount: (day.estimated ? "≈ estimated " : "") + money(day.spent),
  }))}
  {@const estimates = data.daily.some((day) => day.estimated)}
  <div class="grid gap-4 md:grid-cols-2">
    <SpendMeter id="spend-today" title="Today" spent={data.today.spent} estimated={data.today.estimated} cap={data.today.cap} left={data.today.left} off="No daily cap." />
    <SpendMeter
      id="spend-month" title="This month" spent={data.month.spent} estimated={data.month.estimated} cap={data.month.cap} left={data.month.left} off="No monthly cap."
      note={`Resets on ${resets(data.month_ends)}.${data.one_off_room !== null ? ` Event days may still draw ${money(data.one_off_room)}.` : ""}`}
    />
  </div>

  <div class="grid min-w-0 items-start gap-x-4 lg:grid-cols-2">
  <Card.Root class="mt-4 min-w-0" aria-labelledby="spend-chart-title">
    <Card.Header>
      <Card.Title id="spend-chart-title" class="text-lg">Last 30 days</Card.Title>
      <Card.Description>
        {data.timezone} · USD. Scroll across the days or use Tab to inspect each amount.
        {#if estimates}<EstimateMark /> includes estimated costs.{/if}
      </Card.Description>
    </Card.Header>
    <Card.Content class="min-w-0">
      {#if picked}
        <p class="font-mono text-3xl font-semibold tracking-tight">{#if estimates}<EstimateMark />{/if}{money(data.daily.reduce((sum, day) => sum + day.spent, 0))}</p>
        <div use:recent><DayBars days={bars} bind:selected label="Daily spend" /></div>
        <h3 class="mt-4 flex justify-between gap-2 border-b pb-2 text-sm font-semibold">
          <span>{dayLabel(picked.date)}</span>
          <span class="font-mono">{#if picked.estimated}<EstimateMark />{/if}{money(picked.spent)}</span>
        </h3>
        <ul class="divide-y text-sm" aria-label={dayLabel(picked.date) + " by area"}>
          {#each data.areas as area (area.area)}
            <li class="flex justify-between gap-3 py-2">
              {area.label} <span class="font-mono">{money(picked.areas[area.area] ?? 0)}</span>
            </li>
          {/each}
        </ul>
      {:else}
        <p>No daily records yet.</p>
      {/if}
      {#if data.daily.length}
      <SpendTable {data} class="mt-4 min-w-0" />
      {/if}
    </Card.Content>
  </Card.Root>

  <Card.Root class="mt-4 min-w-0" role="region" aria-labelledby="spend-caps-title">
    <Card.Header>
      <Card.Title id="spend-caps-title" class="text-lg">Caps</Card.Title>
      <Card.Description>Empty or zero turns a cap off. OpenRouter's own key limits stay as a second safety net.</Card.Description>
    </Card.Header>
    <Card.Content>
      <form onsubmit={save} class="grid gap-5" novalidate>
        <div class="grid grid-cols-2 gap-3 max-[360px]:grid-cols-1 sm:gap-4">
          <CapField id="cap-daily" label="Daily cap" help={data.help.daily_spend_cap_usd} get={() => draft!.daily} set={(text) => (draft!.daily = text)} problem={problems.daily} disabled={saving} inputClass="h-11 pl-7 font-mono text-base" />
          <CapField id="cap-monthly" label="Monthly cap" help={data.help.monthly_spend_cap_usd} get={() => draft!.monthly} set={(text) => (draft!.monthly = text)} problem={problems.monthly} disabled={saving} inputClass="h-11 pl-7 font-mono text-base" />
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
          <div class="grid grid-cols-2 gap-3 max-[360px]:grid-cols-1 sm:gap-4">
            {#each data.areas as area (area.area)}
              <CapField id={`cap-area-${area.area}`} label={area.label} help="" get={() => draft!.areas[area.area]} set={(text) => (draft!.areas[area.area] = text)} problem={problems[area.area]} disabled={saving} inputClass="h-11 pl-7 font-mono text-base" />
            {/each}
          </div>
        </fieldset>
        <div class="flex flex-wrap items-center gap-3">
          <Button type="submit" disabled={!valid || !changed || saving || conflict}>
            {#if saving}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…{:else}Save caps{/if}
          </Button>
          {#if conflict}
            <p role="alert">Review the latest limits before saving again. Reloading replaces your draft.</p>
            <Button type="button" variant="outline" onclick={load}>Reload limits</Button>
            {#if failed}<p role="alert">Could not reload limits.</p>{/if}
          {:else if changed}
            <Button type="button" variant="ghost" onclick={() => show(data)} disabled={saving}>Undo changes</Button>
          {/if}
        </div>
      </form>
    </Card.Content>
  </Card.Root>
  </div>
  <SpendAreas {data} class="mt-4 min-w-0" />

{/if}

</SettingsSurface>
