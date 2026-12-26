<script lang="ts">
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import { lifecycleLabel } from "$lib/components/work/build-inspector";
  import CalendarSection from "$lib/components/work/CalendarSection.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Bell from "@lucide/svelte/icons/bell";
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import Inbox from "@lucide/svelte/icons/inbox";
  import Monitor from "@lucide/svelte/icons/monitor";
  import Send from "@lucide/svelte/icons/send";
  import Sparkles from "@lucide/svelte/icons/sparkles";
  import { onMount } from "svelte";
  import { getJSON, onWrite, remembered, send, type HomeData } from "$lib/api";
  import EstimateMark from "$lib/components/kit/EstimateMark.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import HourlyBars from "$lib/components/HourlyBars.svelte";
  import LocalClock from "$lib/components/LocalClock.svelte";
  import ForYou from "$lib/components/home/ForYou.svelte";
  import { showNextReminder } from "$lib/components/home/day";
  import Goals from "$lib/components/home/Goals.svelte";
  import PresencePanel from "$lib/components/home/PresencePanel.svelte";
  import { money } from "$lib/components/home/presence";
  import Orbit, { ACTIVITY_LABELS } from "$lib/components/Orbit.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Progress } from "$lib/components/ui/progress";
  import { waitingTargetHref } from "$lib/deep-link";
  import type { Destination, Tab } from "$lib/nav";
  import { needInput, queueSentence } from "$lib/queue";
  import { shell } from "$lib/shell.svelte";

  // Today's Overview: the day at a glance, under Today's tabs (Tasks, Agenda, Own work).
  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const REFRESH_MS = 15_000; // the orbit follows Dom's activity this closely
  let data = $state<HomeData | null>(remembered("/api/home"));
  let failed = $state("");
  const overdue = $derived(data && !data.setup ? data.today.overdue : null);
  const items = $derived(data && !data.setup ? data.surfacing ?? [] : []);
  const local = $derived(items.find(item => item.id === "coming")?.rows ?? []);
  const other = $derived(items.filter(item => item.id !== "coming"));
  const reminderSurfaced = $derived(local.some(row => row.kind === "reminder"));
  // The shell can confirm a claimed bot before the local summary finishes.
  // Mount these readers only once and let them handle their own revocation and expiry.
  const readPanels = $derived(!shell.expired && (data ? !data.setup : Boolean(shell.status)));

  let pending: AbortController | undefined;
  async function load() {
    pending?.abort();
    const read = pending = new AbortController();
    try {
      const answer = await getJSON<HomeData>("/api/home", AbortSignal.any([read.signal, AbortSignal.timeout(20_000)]), { keep: true });
      if (read.signal.aborted) return;
      data = answer;
      failed = "";
    } catch (error) {
      if (read.signal.aborted) return;
      failed = error instanceof Error ? error.message : "Unknown error";
    } finally {
      if (pending === read) pending = undefined;
    }
  }

  onMount(() => {
    load();
    const timer = setInterval(() => !pending && document.visibilityState === "visible" && load(), REFRESH_MS);
    const onVisible = () => document.visibilityState === "visible" && load();
    document.addEventListener("visibilitychange", onVisible);
    // A decision made here (For you, Goals) or anywhere else changes what Today shows: read it again once it is over.
    const wrote = onWrite(load);
    return () => {
      pending?.abort();
      wrote();
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  });

  let addingMoods = $state(false);
  async function addMoods() {
    addingMoods = true;
    try {
      await send("/api/presets/classic-moods", {});
      await load();
    } catch {
      // send() has shown the server's reason; the notice stays until Classic lists moods
    } finally {
      addingMoods = false;
    }
  }

  const stateWord = { online: "Online", asleep: "Asleep", offline: "Away" } as const;
</script>

<LookScope class="pb-24 [overflow-wrap:anywhere] [&_button]:min-h-11 [&_button]:min-w-11 [&_a]:min-h-11 [&_.presence-tab]:min-w-11! [&_.presence-panel_.tabs]:flex-wrap [&_.presence-panel_.bar]:flex-wrap">
{#if data?.setup}
  <PageHeader kicker="Setup" title="Claim Dom in Telegram" subtitle="Once Dom knows his owner, reload this page." />
{:else}
  <!-- One header while loading, after a failure and once the day is in, so the heading the router focuses on arrival
       stays the same element (and keeps focus) when the greeting replaces "Today". -->
  <PageHeader
    kicker={data ? `${destination.label} / ${data.now.date}` : destination.label}
    title={data ? `${data.now.greeting}.` : "Today"}
  >
    {#snippet aside()}
      {#if data && !data.setup}
        <span class="hidden text-sm text-muted-foreground sm:inline">{data.now.date}</span>
        <a href="/app" class="inline-flex items-center gap-1 rounded-xl px-2 text-sm font-medium text-signal-strong hover:bg-tint" aria-label="Continue in your DM">
          <span class="max-sm:hidden">Continue in your DM</span><span class="sm:hidden">Your DM</span>
          <ChevronRight class="size-4" aria-hidden="true" />
        </a>
      {/if}
    {/snippet}
  </PageHeader>
  <PageTabs {destination} {tab} />
{#if data === null && failed}
  <StatusNote tone="error" title="Couldn't load Today" detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="secondary" onclick={load}>Retry</Button>
  </StatusNote>
{:else}
{#if data === null}
  <Skeleton shape="panels" count={4} label="Loading what Dom has been up to…" class="lg:grid-cols-[1.45fr_1fr] [&>div]:min-h-52" />
{:else}
  {@const home = data}

  {#if failed}
    <StatusNote tone="error" title="Couldn't refresh" detail={`Showing what Dom said at ${home.now.clock}.`} class="mb-4">
      <Button variant="ghost" size="sm" onclick={load}>Retry</Button>
    </StatusNote>
  {/if}

  {#if home.provider_budget}
    <StatusNote tone="error" title="Provider budget reached" detail={home.provider_budget} class="mb-4" />
  {/if}
  {#if home.daily_cap_reached}
    <StatusNote tone="error" title="Daily spend cap reached" detail={`Today’s spend reached ${money(home.today.cap)}.`} class="mb-4">
      <Button href="/app/system/spend" variant="ghost" size="sm">View spend</Button>
    </StatusNote>
  {/if}
  {#if home.memory_failed}
    {@const queue = shell.layered ? "Inbox" : "Review"}
    <StatusNote tone="error" title="Memory check failed" detail={`Open ${queue} to see what happened and try again.`} class="mb-4">
      <Button href={shell.layered ? "/app/memory/inbox" : "/app/memory/review"} variant="ghost" size="sm">Open {queue}</Button>
    </StatusNote>
  {/if}

{/if}

  {#if readPanels}
    <div style:display={!data ? "none" : undefined}>
      <CalendarSection {local} now={data ? Date.parse(data.now.iso) : 0} overview={data} />
    </div>
  {/if}
  <div class="grid gap-4 lg:grid-cols-2" style:display={!data ? "none" : undefined}>
    {#if data}
    {@const home = data}
    {#if !home.day && overdue}
      <a class="flex items-center justify-between rounded-xl bg-look-attention-tint px-4 py-3 font-medium text-look-attention-ink max-lg:order-first lg:col-span-2" href="/app/work/reminders">
        {overdue} overdue <span>Review reminders →</span>
      </a>
    {/if}
    <!-- Each desktop column sizes its own cards. A long agenda must never stretch the empty queue. -->
    <div class="contents min-w-0 lg:flex lg:flex-col lg:gap-4">
      {#if !home.day}
      {#if !home.waiting.count && !home.waiting.items.length && !home.waiting.automatic_sends}
        <a href={home.waiting.href} aria-labelledby="waiting-title" class="flex items-center gap-2 rounded-xl border bg-surface px-4 py-3 text-sm hover:bg-tint max-lg:order-first">
          <Inbox class="size-4 shrink-0 text-signal" aria-hidden="true" />
          <span id="waiting-title" class="font-medium">Nothing waiting</span>
          <ChevronRight class="ml-auto size-4" aria-hidden="true" />
        </a>
      {:else}
        <Card.Root aria-labelledby="waiting-title" class="gap-2 max-lg:order-first">
          <Card.Header class="flex flex-wrap items-center justify-between">
            <Card.Title id="waiting-title" class="text-lg">Waiting for you</Card.Title>
            <Card.Action class="flex flex-wrap gap-1.5">
              {#if home.waiting.decisions}<Badge variant="secondary">{needInput(home.waiting.decisions)}</Badge>{/if}
              {#if home.waiting.automatic_sends}<Badge variant="outline" class="text-muted-foreground">{home.waiting.automatic_sends} automatic</Badge>{/if}
            </Card.Action>
          </Card.Header>
          <Card.Content>
            {#if home.waiting.automatic_sends}
              <p class="mb-3 text-sm text-muted-foreground">{queueSentence(home.waiting.decisions, home.waiting.automatic_sends)}. Messages that send by themselves are never waiting for approval.</p>
            {/if}
            {#if home.waiting.items.length}
              <ul class="divide-y border-t">
                {#each home.waiting.items as item, index (index)}
                  <li>
                    <a href={waitingTargetHref(item.target, home.waiting.href)}
                      class="-mx-2 flex items-center gap-3 rounded-lg px-2 py-3 hover:bg-raised">
                      <span class="grid size-9 shrink-0 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true">
                        <Inbox class="size-4" />
                      </span>
                      <span class="min-w-0 flex-1">
                        <span class="block font-medium"><span class="sr-only">Open: </span>{item.label}</span>
                        <span class="line-clamp-2 text-sm text-muted-foreground">{item.detail}</span>
                      </span>
                      <ChevronRight class="size-4 shrink-0 text-signal-strong" aria-hidden="true" />
                    </a>
                  </li>
                {/each}
              </ul>
              {#if home.waiting.count > home.waiting.items.length}
                <a href={home.waiting.href} class="mt-2 inline-block text-sm font-medium text-signal-strong underline-offset-4 hover:underline">
                  See all {home.waiting.count}
                </a>
              {/if}
            {:else}
              <a href={home.waiting.href} class="underline">Open waiting items</a>
            {/if}
          </Card.Content>
        </Card.Root>
      {/if}

      {/if}
      {#if home.desktop.task && !(home.day && home.desktop.task.status === "waiting_owner")}
        <a href="/app/work" class="rounded-2xl border bg-surface p-4 hover:bg-tint max-lg:order-first">
          <h2 class="font-semibold">Active task · {lifecycleLabel(home.desktop.task.status)}</h2>
          <p class="mt-1 line-clamp-2">{home.desktop.task.brief}</p>
        </a>
      {/if}
      <Card.Root class="orbit-grid" aria-labelledby="presence-title">
        <Card.Content class="flex items-center gap-4 sm:gap-8">
          <Orbit activity={home.activity} waiting={home.waiting.decisions > 0} class="-my-2 size-20 [--orbit-bg:var(--card)] sm:size-28" />
          <div class="min-w-0 flex-1">
            <p class="kicker text-signal">Presence</p>
            <h2 id="presence-title" class="mt-2 text-2xl sm:text-[1.75rem] leading-none font-semibold tracking-tight">
              {stateWord[home.presence.state]}
            </h2>
            <p class="mt-2 text-sm text-muted-foreground">
              {#if home.presence.state === "offline"}
                Local time <LocalClock iso={home.now.iso} class="font-mono" />
              {:else}
                {home.presence.state === "online" ? home.presence.title.replace(/^Online /, "") + " · " : ""}{home.presence.detail}
                · Local time <LocalClock iso={home.now.iso} class="font-mono" />
              {/if}
            </p>
            <div class="mt-4 flex flex-wrap items-center gap-2">
              <Badge variant="secondary" aria-label={`Activity: ${ACTIVITY_LABELS[home.activity]}`}>
                <span class="size-1.5 rounded-full bg-signal" aria-hidden="true"></span>
                {ACTIVITY_LABELS[home.activity]}
              </Badge>
              {#if home.desktop.task}
                <Badge variant="outline"><Monitor aria-hidden="true" /> Desktop task</Badge>
              {/if}
            </div>
            {#if home.desktop.task && !items.some((item) => item.id === "now")}
              <p class="mt-3 line-clamp-2 text-sm text-muted-foreground">{home.desktop.task.brief}</p>
            {/if}
          </div>
        </Card.Content>
        {#if other.length}
          <Card.Content class="mt-auto min-w-0"><PresencePanel items={other} /></Card.Content>
        {/if}
      </Card.Root>

      <Card.Root aria-labelledby="today-title">
        <Card.Header>
          <Card.Title id="today-title" class="text-lg">Today at a glance</Card.Title>
          <Card.Action><span class="font-mono text-xs text-muted-foreground">00:00–{home.now.clock}</span></Card.Action>
        </Card.Header>
        <Card.Content>
          <dl class="grid grid-cols-3 gap-3">
            <div class="flex flex-col">
              <dt class="text-sm text-muted-foreground">Turns</dt>
              <dd class="order-first text-[1.75rem] font-semibold tracking-tight tabular-nums">{home.today.turns}</dd>
            </div>
            <div class="flex flex-col">
              <dt class="text-sm text-muted-foreground">Replies</dt>
              <dd class="order-first text-[1.75rem] font-semibold tracking-tight tabular-nums">{home.today.replies}</dd>
            </div>
            <div class="flex flex-col">
              <dt class="text-sm text-muted-foreground">{home.today.cap ? `of ${money(home.today.cap)} cap` : "spent, no cap"}</dt>
              <dd class="order-first text-[1.75rem] font-semibold tracking-tight tabular-nums">{#if home.today.spend_estimated}<EstimateMark />{/if}{money(home.today.spend)}</dd>
              {#if home.today.cap}
                <dd class="mt-2">
                  <Progress
                    value={Math.min(home.today.spend, home.today.cap)}
                    max={home.today.cap}
                    aria-label="Spend against today's cap"
                  />
                </dd>
              {/if}
            </div>
          </dl>
          <HourlyBars counts={home.today.hourly} label="Usual activity by hour" />
          {#if showNextReminder(home.day, !!home.today.next_reminder, reminderSurfaced) && overdue === 0}
          <div class="mt-4 flex items-center gap-3 border-t pt-3 text-sm">
            <Bell class="size-4 shrink-0 text-signal" aria-hidden="true" />
            <span class="min-w-0 flex-1 truncate">
              {#if home.today.next_reminder}
                <span class="font-mono text-xs text-muted-foreground">{home.today.next_reminder.when}</span>
                {home.today.next_reminder.text}
              {:else}
                <span class="text-muted-foreground">No reminders coming up</span>
              {/if}
            </span>
            <a href="/app/work/reminders" class="inline-flex items-center gap-0.5 font-medium text-signal-strong underline-offset-4 hover:underline">
              Agenda <ChevronRight class="size-4" aria-hidden="true" />
            </a>
          </div>
          {/if}
        </Card.Content>
      </Card.Root>
    </div>

    {/if}

    <div class="contents min-w-0 lg:flex lg:flex-col lg:gap-4">
      {#if data}
      {@const home = data}
      <Card.Root role="region" aria-labelledby="vibe-title">
        <Card.Content class="flex h-full flex-col">
          <div class="flex items-start justify-between gap-3">
            <p class="kicker">Today's vibe</p>
            <Sparkles class="size-4 text-signal" aria-hidden="true" />
          </div>
          <h2 id="vibe-title" class="mt-4 text-2xl font-semibold tracking-tight">{home.vibe.title || "No preset"}</h2>
          {#if home.vibe.description}
            <blockquote class="mt-3 border-l-2 border-signal/60 pl-3.5 text-[0.95rem] leading-relaxed">
              {home.vibe.description}
            </blockquote>
          {/if}
          {#if home.vibe.history.length}
            <div class="mt-5">
              <p class="font-mono text-[0.7rem] tracking-[0.12em] text-muted-foreground uppercase">Earlier this week</p>
              <ol class="mt-2 flex flex-wrap gap-1.5" aria-label="Dom's earlier vibe picks this week, newest first">
                {#each home.vibe.history as pick, index (index)}
                  <li class="max-w-[9rem] rounded-md border bg-raised px-2 py-1 text-meta leading-tight">
                    <span class="block font-mono text-[0.65rem] text-muted-foreground">{pick.day}</span>
                    <span class="block truncate">{pick.title}</span>
                    {#if pick.mood || pick.source === "switch"}
                      <span class="block truncate text-[0.65rem] text-muted-foreground">
                        <span class="sr-only">, </span>{pick.mood ? pick.mood : "switched"}
                      </span>
                    {/if}
                  </li>
                {/each}
              </ol>
            </div>
          {/if}
          {#if home.vibe.notice}
            <div class="mt-4 flex items-center gap-1.5">
              <Button variant="secondary" size="sm" disabled={addingMoods} onclick={addMoods}>
                {addingMoods ? "Adding…" : "Add the moods"}
              </Button>
              <InfoGlyph label="About Classic moods">{home.vibe.notice}</InfoGlyph>
            </div>
          {/if}
          <div class="mt-auto flex flex-wrap items-center justify-between gap-3 pt-5">
            <p class="font-mono text-[0.7rem] tracking-[0.12em] text-muted-foreground uppercase">
              {#if home.vibe.mode === "locked"}Fixed by you{:else if home.vibe.mode === "auto" && home.vibe.title}Picked by Dom{home.vibe.since ? ` · ${home.vibe.since}` : ""}{:else}Dom picks his own{/if}
            </p>
            <Button href="/app/chats" variant="secondary" size="sm">Change vibe</Button>
          </div>
        </Card.Content>
      </Card.Root>

      {#if home.for_you}<ForYou data={home.for_you} />{/if}
      {/if}
      {#if readPanels}<Goals />{/if}
    </div>

    {#if data}
    {@const home = data}
    <Card.Root class="lg:col-span-2" aria-labelledby="recent-title">
      <Card.Header>
        <Card.Title id="recent-title" class="text-lg">Recent replies</Card.Title>
        <Card.Action>
          <Button href="/app/chats" variant="ghost" size="sm">Open chats <ChevronRight data-icon="inline-end" aria-hidden="true" /></Button>
        </Card.Action>
      </Card.Header>
      <Card.Content>
        {#if home.recent.length}
          <ul class="divide-y border-t">
            {#each home.recent as row, index (index)}
              <li class="flex items-start gap-3 py-3">
                <span class="grid size-9 shrink-0 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true">
                  <Send class="size-4" />
                </span>
                <span class="min-w-0 flex-1">
                  <span class="block font-medium">{row.chat}</span>
                  <span class="line-clamp-2 text-sm text-muted-foreground">“{row.text}”</span>
                </span>
                <span class="pt-0.5 font-mono text-xs text-muted-foreground">{row.at}</span>
              </li>
            {/each}
          </ul>
        {:else}
          <StatusNote title="No replies yet" detail="Dom's latest reply in each chat shows here." />
        {/if}
      </Card.Content>
    </Card.Root>
    {/if}
  </div>
{/if}
{/if}
</LookScope>
