<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import { onMount, untrack } from "svelte";
  import { getJSON, send, type SpendView, type Spontaneity, type StudioLimits, type StudioLimitsView, type StudioScope, type StudioTier } from "$lib/api";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { KIND_LABELS, standingNote } from "$lib/media-standing";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Button } from "$lib/components/ui/button";
  import { Input } from "$lib/components/ui/input";
  import * as Select from "$lib/components/ui/select";
  import { Switch } from "$lib/components/ui/switch";
  import { toast } from "$lib/toast.svelte";
  import { cn } from "$lib/utils.js";
  import SettingCard from "./SettingCard.svelte";

  // How often Dom may send studio media ([studio.limits]), and what is left now in the owner's DM. A save takes the
  // revision that came with the limits shown, and hands the page the one it returns; when another save on the page
  // moves `revision`, the limits load again unless they hold unsaved edits. The quota reads the limits on every turn,
  // so a save applies at once.
  let { revision = $bindable() }: { revision: string } = $props();

  const KINDS = KIND_LABELS;
  // How readily Dom adds media on his own: the prompt's wording and a multiplier on every per-chat limit and gap
  // (halved and doubled for rarely, doubled and halved for often), never past the global daily total.
  const SPONTANEITY: { value: Spontaneity; label: string; hint: string }[] = [
    { value: "rarely", label: "Rarely", hint: "Only when it really matters; per-chat limits halved, gaps doubled." },
    { value: "sometimes", label: "Sometimes", hint: "The default pace." },
    { value: "often", label: "Often", hint: "Sends one when it fits; per-chat limits doubled, gaps halved." },
  ];
  const GAP_MAX = 10080; // a week: dom/config.py StudioTier.gap_minutes
  // The columns of the limits table: each kind of chat has its own limits. A narrow card shows one at a time.
  const SCOPES: { id: StudioScope; label: string }[] = [
    { id: "owner_dm", label: "Your DM" }, { id: "friend_dm", label: "Friends’ DMs" }, { id: "group", label: "Groups" },
  ];
  let shown = $state<StudioScope>("owner_dm");
  let kindGaps = $state(false); // the rows for a gap of one kind's own

  // One number per kind; video and photos also take a period. Per day sets <kind>_daily; per week clears it and sets
  // <kind>_weekly, as config.toml's rule has it (a daily limit wins when set).
  type Draft = {
    voice: number | null; video: number | null; videoWeek: boolean; image: number | null; imageWeek: boolean;
    special: number | null; gap: number | null;
    // A gap of a kind's own, spaced only from that kind; empty uses the general gap.
    voiceGap: number | null; videoGap: number | null; imageGap: number | null; specialGap: number | null;
  };

  let view = $state<StudioLimitsView | null>(null);
  let failed = $state("");
  let drafts = $state<Record<StudioScope, Draft> | null>(null);
  let daily = $state<number | null>(null);
  let spontaneity = $state<Spontaneity>("sometimes");
  let proactive = $state(true);
  let localExempt = $state(false);
  let saving = $state(false);
  // Cloud media spend this month against the media area's limit (E86), where /api/spend answers.
  let mediaSpend = $state<SpendView["areas"][number] | null>(null);
  // Any edit since the limits were last shown, valid or not: a reload must never overwrite it.
  let edited = $state(false);

  // The phone's column picker only changes what is shown, so it never counts as an edit.
  const markEdited = (event: Event) => {
    if (!(event.target instanceof Element && event.target.closest("[data-view-only]"))) edited = true;
  };

  const toDraft = (tier: StudioTier): Draft => ({
    voice: tier.voice_daily,
    video: tier.video_daily ?? tier.video_weekly, videoWeek: tier.video_daily === null,
    image: tier.image_daily ?? tier.image_weekly, imageWeek: tier.image_daily === null,
    special: tier.special_daily, gap: tier.gap_minutes,
    voiceGap: tier.voice_gap_minutes, videoGap: tier.video_gap_minutes,
    imageGap: tier.image_gap_minutes, specialGap: tier.special_gap_minutes,
  });

  function show(loaded: StudioLimitsView) {
    // A kind's own gap that is set opens its rows, so a saved override is never hidden.
    const tiers = [loaded.limits.owner_dm, loaded.limits.friend_dm, loaded.limits.group];
    if (tiers.some((t) => [t.voice_gap_minutes, t.video_gap_minutes, t.image_gap_minutes, t.special_gap_minutes].some((n) => n !== null))) kindGaps = true;
    view = loaded;
    drafts = { owner_dm: toDraft(loaded.limits.owner_dm), friend_dm: toDraft(loaded.limits.friend_dm), group: toDraft(loaded.limits.group) };
    daily = loaded.limits.daily;
    spontaneity = loaded.spontaneity;
    proactive = loaded.proactive ?? true;
    localExempt = Boolean(loaded.local_exempt_from_budget);
    edited = false;
  }

  async function load() {
    try {
      const loaded = await getJSON<StudioLimitsView>("/api/studio/limits");
      if (!edited) show(loaded);
      // With edits in progress (even half-typed ones) the drafts stay. If another save left the limits as they were,
      // the editor just takes the new revision; if it changed them, saving gets a 409 rather than losing either.
      else if (
        view
        && JSON.stringify(loaded.limits) === JSON.stringify(view.limits)
        && loaded.spontaneity === view.spontaneity
        && (loaded.proactive ?? true) === (view.proactive ?? true)
        && Boolean(loaded.local_exempt_from_budget) === Boolean(view.local_exempt_from_budget)
      ) view = loaded;
      failed = "";
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  onMount(() => {
    load();
    getJSON<SpendView>("/api/spend")
      .then((spend) => (mediaSpend = spend.areas.find((area) => area.area === "media") ?? null))
      .catch(() => (mediaSpend = null)); // the limits still work without it
  });
  const money = (amount: number) => `$${amount.toFixed(2)}`;

  const whole = (n: number | null, max = Infinity) => Number.isInteger(n) && n! >= 0 && n! <= max;
  const optionalGap = (n: number | null) => n === null || whole(n, GAP_MAX);
  const draftValid = (d: Draft) =>
    [d.voice, d.video, d.image, d.special].every((n) => whole(n)) && whole(d.gap, GAP_MAX) &&
    [d.voiceGap, d.videoGap, d.imageGap, d.specialGap].every(optionalGap);
  const valid = $derived(drafts !== null && whole(daily) && Object.values(drafts).every(draftValid));

  function tier(saved: StudioTier, d: Draft): StudioTier {
    return {
      ...saved,
      voice_daily: d.voice!, special_daily: d.special!, gap_minutes: d.gap!,
      voice_gap_minutes: d.voiceGap, video_gap_minutes: d.videoGap, image_gap_minutes: d.imageGap,
      special_gap_minutes: d.specialGap,
      video_daily: d.videoWeek ? null : d.video!, video_weekly: d.videoWeek ? d.video! : saved.video_weekly,
      image_daily: d.imageWeek ? null : d.image!, image_weekly: d.imageWeek ? d.image! : saved.image_weekly,
    };
  }

  const limits = $derived.by((): StudioLimits | null => {
    if (!view || !drafts || !valid) return null;
    const saved = view.limits;
    return {
      owner_dm: tier(saved.owner_dm, drafts.owner_dm), friend_dm: tier(saved.friend_dm, drafts.friend_dm),
      group: tier(saved.group, drafts.group), daily: daily!,
    };
  });
  const changed = $derived(
    limits !== null && (
      JSON.stringify(limits) !== JSON.stringify(view!.limits)
      || spontaneity !== view!.spontaneity
      || proactive !== (view!.proactive ?? true)
      || localExempt !== Boolean(view!.local_exempt_from_budget)
    ),
  );

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!changed || saving) return;
    saving = true;
    try {
      const result = await send<StudioLimitsView>("/api/studio/limits", {
        revision: view!.revision, limits, spontaneity, proactive, local_exempt_from_budget: localExempt,
      });
      revision = result.revision;
      show(result);
      toast.show("ok", "Media limits saved.");
    } catch {
      // send() already showed why
    } finally {
      saving = false;
    }
  }

  $effect(() => {
    const current = revision;
    untrack(() => {
      if (view && current && current !== view.revision && !saving) void load();
    });
  });
</script>

{#snippet number(id: string, label: string, value: number | null, set: (n: number | null) => void, opts: { max?: number; optional?: boolean } = {})}
  <Input
    {id}
    class="h-9 w-20 shrink-0"
    type="number"
    inputmode="numeric"
    min="0"
    max={opts.max}
    step="1"
    required={!opts.optional}
    placeholder={opts.optional ? "general" : undefined}
    aria-label={label}
    aria-invalid={(opts.optional ? !optionalGap(value) : !whole(value, opts.max ?? Infinity)) || undefined}
    bind:value={() => value, set}
  />
{/snippet}

{#snippet period(label: string, week: boolean, setWeek: (w: boolean) => void)}
  <Select.Root type="single" value={week ? "week" : "day"} onValueChange={(choice) => setWeek(choice === "week")}>
    <Select.Trigger class="h-9 w-28" aria-label={`${label}: per day or per week`}>{week ? "per week" : "per day"}</Select.Trigger>
    <Select.Content>
      <Select.Item value="day" label="per day" />
      <Select.Item value="week" label="per week" />
    </Select.Content>
  </Select.Root>
{/snippet}

{#snippet unit(text: string)}<span class="text-sm text-muted-foreground">{text}</span>{/snippet}

<!-- One cell of the table: a limit of one kind for one kind of chat. A narrow card shows only the chosen column. -->
{#snippet cell(scope: StudioScope, row: string)}
  {@const d = drafts![scope]}
  {@const where = SCOPES.find((item) => item.id === scope)!.label}
  {@const name = (label: string) => `${label} · ${where}`}
  <td class={cn("py-2 pr-3 align-middle @3xl/limits:table-cell", scope === shown ? "table-cell" : "hidden")} data-scope={scope}>
    <span class="flex items-center gap-2">
      {#if row === "voice"}
        {@render number(`limit-${scope}-voice`, name(KINDS.voice), d.voice, (n) => (d.voice = n))}{@render unit("per day")}
      {:else if row === "video"}
        {@render number(`limit-${scope}-video`, name(KINDS.video_note), d.video, (n) => (d.video = n))}
        {@render period(name(KINDS.video_note), d.videoWeek, (w) => (d.videoWeek = w))}
      {:else if row === "image"}
        {@render number(`limit-${scope}-image`, name(KINDS.photo), d.image, (n) => (d.image = n))}
        {@render period(name(KINDS.photo), d.imageWeek, (w) => (d.imageWeek = w))}
      {:else if row === "special"}
        {#if scope === "owner_dm"}
          {@render number(`limit-${scope}-special`, name(KINDS.special), d.special, (n) => (d.special = n))}{@render unit("per day")}
        {:else}
          <span class="text-sm text-muted-foreground"><span aria-hidden="true">—</span><span class="sr-only">Only in your DM</span></span>
        {/if}
      {:else if row === "gap"}
        {@render number(`limit-${scope}-gap`, name("Gap"), d.gap, (n) => (d.gap = n), { max: GAP_MAX })}{@render unit("minutes")}
      {:else if row === "voiceGap"}
        {@render number(`limit-${scope}-voice-gap`, name("Voice gap"), d.voiceGap, (n) => (d.voiceGap = n), { max: GAP_MAX, optional: true })}{@render unit("minutes")}
      {:else if row === "videoGap"}
        {@render number(`limit-${scope}-video-gap`, name("Video gap"), d.videoGap, (n) => (d.videoGap = n), { max: GAP_MAX, optional: true })}{@render unit("minutes")}
      {:else if row === "imageGap"}
        {@render number(`limit-${scope}-image-gap`, name("Photo gap"), d.imageGap, (n) => (d.imageGap = n), { max: GAP_MAX, optional: true })}{@render unit("minutes")}
      {:else if row === "specialGap"}
        {#if scope === "owner_dm"}
          {@render number(`limit-${scope}-special-gap`, name("Special gap"), d.specialGap, (n) => (d.specialGap = n), { max: GAP_MAX, optional: true })}{@render unit("minutes")}
        {:else}
          <span class="text-sm text-muted-foreground"><span aria-hidden="true">—</span><span class="sr-only">Only in your DM</span></span>
        {/if}
      {/if}
    </span>
  </td>
{/snippet}

{#snippet row(id: string, label: string)}
  <tr class="border-t first:border-t-0" data-row={id}>
    <th scope="row" class="py-2 pr-3 text-left align-middle text-sm font-normal">{label}</th>
    {#each SCOPES as scope (scope.id)}{@render cell(scope.id, id)}{/each}
  </tr>
{/snippet}

{#snippet footer()}
  <Button type="submit" disabled={!changed || saving}>
    {#if saving}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…{:else}Save <span class="sr-only">media limits</span>{/if}
  </Button>
  <p class={["text-sm", valid ? "text-muted-foreground" : "text-coral"]} role={valid ? undefined : "alert"}>
    {valid ? "Applies at once." : `Enter whole numbers from 0. The gap is at most ${GAP_MAX} minutes (a week).`}
  </p>
{/snippet}

<SettingCard
  id="media-limits"
  title="Media limits"
  description="How many voice notes, video notes and photos Dom may send, in each kind of chat."
  info="The gap is the least time between two media in one chat; a kind can have a gap of its own. Every limit also stays inside the daily total across all chats."
  form={view && drafts ? { onsubmit: save, oninput: markEdited, onchange: markEdited } : undefined}
  footer={view && drafts ? footer : undefined}
>
  {#if failed && !view}
    <StatusNote tone="error" title="Couldn't load the media limits" detail={`Dom's dashboard answered: ${failed}.`}>
      <Button variant="secondary" onclick={load}>Retry</Button>
    </StatusNote>
  {:else if !view || !drafts}
    <Skeleton shape="lines" count={4} />
  {:else}
    {@const owner = view.owner}
    <div class="@container/limits grid gap-4">
      <!-- Pace, proactive media and global limits: one control per row in the shape of the Settings page,
           with explanations in (i) tooltips and one quiet status line at the bottom. -->
      <div class="divide-y rounded-xl border bg-raised/30">
        <fieldset class="grid items-center gap-x-4 gap-y-2.5 px-4 py-3.5 @3xl/limits:grid-cols-[14rem_1fr]" data-spontaneity>
          <legend class="float-left flex w-full items-center gap-1 font-medium">
            How readily Dom adds media
            <InfoGlyph label="About spontaneity">How often he adds a voice note, video note or photo on his own, in replies and when he writes first. Scales every per-chat limit, gap and proactive nudge cadence below, and never passes the daily total.</InfoGlyph>
          </legend>
          <div class="flex flex-wrap items-center gap-x-4 gap-y-2">
            <div class="grid w-full max-w-sm grid-cols-3 rounded-lg border bg-raised p-0.5">
              {#each SPONTANEITY as option (option.value)}
                <label
                  class="cursor-pointer rounded-md px-3 py-1.5 text-center text-sm transition-colors has-[:checked]:bg-surface has-[:checked]:font-medium has-[:checked]:text-signal-strong has-[:checked]:shadow-xs has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring"
                  title={option.hint}
                >
                  <input type="radio" class="sr-only" name="spontaneity" value={option.value} bind:group={spontaneity} aria-label={`${option.label}: ${option.hint}`} />
                  {option.label}
                </label>
              {/each}
            </div>
            <p class="min-w-48 flex-1 text-sm text-muted-foreground" aria-live="polite">{SPONTANEITY.find((option) => option.value === spontaneity)?.hint}</p>
          </div>
        </fieldset>

        <div class="flex items-center justify-between gap-4 px-4 py-3.5" data-proactive>
          <span class="flex min-w-0 items-center gap-1">
            <label for="media-proactive" class="font-medium">Proactive media</label>
            <InfoGlyph label="About proactive media">Nudges Dom to send voice notes, photos or round videos at good moments and lets him include media when he writes first, at every pace (scaled by the pace above). When off, no nudges fire and openers stay text; media you ask for still works.</InfoGlyph>
          </span>
          <Switch
            id="media-proactive"
            checked={proactive}
            onCheckedChange={(on) => {
              proactive = on;
              edited = true;
            }}
          />
        </div>

        <div role="group" aria-label="Global limits" class="divide-y">
          <div class="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 px-4 py-3.5" data-global-daily>
            <span class="flex min-w-0 items-center gap-1">
              <label for="limit-daily" class="font-medium">Global limit</label>
              <InfoGlyph label="About the global limit">Maximum studio items across all chats in a rolling 24 hours. Every per-chat limit stays inside this total.</InfoGlyph>
            </span>
            <span class="flex items-center gap-2">
              <Input
                id="limit-daily" class="h-9 w-20" type="number" inputmode="numeric" min="0" step="1" required
                aria-invalid={!whole(daily) || undefined} bind:value={daily}
              />
              {@render unit("per day")}
            </span>
          </div>

          <div class="flex items-center justify-between gap-4 px-4 py-3.5" data-local-exempt>
            <span class="min-w-0 text-balance">
              <label for="limit-local-exempt" class="font-medium">Local studio doesn't count toward it</label>{" "}
              <InfoGlyph label="About local studio exemption">When on, media made on your local Studio does not count toward the global daily limit. Per-chat limits, spontaneity and gaps still apply, and cloud backups still obey the global limit.</InfoGlyph>
            </span>
            <Switch
              id="limit-local-exempt"
              checked={localExempt}
              onCheckedChange={(on) => {
                localExempt = on;
                edited = true;
              }}
            />
          </div>

          <p class="px-4 py-2.5 text-xs text-muted-foreground" data-global-status>
            {#if owner.daily_left > 0}<span class="font-mono">{owner.daily_left}</span> left today across all chats{:else}All chats have used today's total{/if}{#if mediaSpend}<span class="mx-1.5" aria-hidden="true">·</span><span data-media-spend>Cloud media this month: <span class="font-mono">{money(mediaSpend.spent)}</span>{#if mediaSpend.cap !== null}{" "}of <span class="font-mono">{money(mediaSpend.cap)}</span> (<span class="font-mono">{money(mediaSpend.left ?? 0)}</span>{" "}left){:else}, no limit{/if}</span>{/if}
          </p>
        </div>
      </div>

      <div class="grid gap-2">
        <!-- A narrow card shows one kind of chat at a time; a wide one shows them side by side. -->
        <div class="grid grid-cols-3 rounded-lg border bg-raised p-0.5 @3xl/limits:hidden" role="radiogroup" aria-label="Limits for" data-view-only>
          {#each SCOPES as scope (scope.id)}
            <label class="cursor-pointer rounded-md px-2 py-1.5 text-center text-sm transition-colors has-[:checked]:bg-surface has-[:checked]:font-medium has-[:checked]:text-signal-strong has-[:checked]:shadow-xs has-[:focus-visible]:ring-2 has-[:focus-visible]:ring-ring">
              <input type="radio" class="sr-only" name="limits-scope" value={scope.id} bind:group={shown} />
              {scope.label}
            </label>
          {/each}
        </div>
        <div class="rounded-xl border px-4 py-1">
          <table class="w-full border-collapse">
            <caption class="sr-only">Limits for each kind of media, in each kind of chat</caption>
            <thead class="hidden @3xl/limits:table-header-group">
              <tr>
                <th scope="col" class="w-40 py-2 text-left"><span class="sr-only">Kind</span></th>
                {#each SCOPES as scope (scope.id)}<th scope="col" class="kicker py-2 pr-3 text-left font-normal">{scope.label}</th>{/each}
              </tr>
            </thead>
            <tbody class="[&>tr]:border-border">
              {@render row("voice", KINDS.voice)}
              {@render row("video", KINDS.video_note)}
              {@render row("image", KINDS.photo)}
              {@render row("special", KINDS.special)}
              {@render row("gap", "Gap")}
              {#if kindGaps}
                {@render row("voiceGap", "Voice gap")}
                {@render row("videoGap", "Video gap")}
                {@render row("imageGap", "Photo gap")}
                {@render row("specialGap", "Special gap")}
              {/if}
            </tbody>
          </table>
        </div>
        <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
          <Button type="button" variant="ghost" size="sm" aria-expanded={kindGaps} onclick={() => (kindGaps = !kindGaps)}>
            {kindGaps ? "Hide gaps for one kind" : "Gaps for one kind"}
          </Button>
          <p class="text-xs text-muted-foreground">
            A kind with its own gap is spaced only from its last one, so a voice note and a photo can arrive together.
          </p>
        </div>
      </div>

      <section aria-labelledby="media-left-title" class="rounded-xl border bg-raised/30 p-4">
        <h3 id="media-left-title" class="kicker mb-2.5">Left now in your DM</h3>
        <ul class="grid grid-cols-2 gap-2 @3xl/limits:grid-cols-4">
          {#each owner.kinds as item (item.kind)}
            <li class={cn("grid gap-0.5 rounded-lg border bg-surface px-3 py-2 text-sm", !item.on && "text-muted-foreground")}>
              <span class="font-medium">{KINDS[item.kind]}</span>
              <span><span class="font-mono">{item.used}</span> used · <span class="font-mono">{item.left}</span> left{item.on ? "" : " (off)"}</span>
            </li>
          {/each}
        </ul>
        <p class="mt-2.5 text-sm text-muted-foreground">{standingNote(owner, "in your DM")}</p>
      </section>
    </div>
  {/if}
</SettingCard>
