<script lang="ts">
  import { look } from "$lib/look.svelte";
  import PageAction from "$lib/components/kit/PageAction.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Archive from "@lucide/svelte/icons/archive";
  import ArrowRight from "@lucide/svelte/icons/arrow-right";
  import History from "@lucide/svelte/icons/history";
  import CircleAlert from "@lucide/svelte/icons/circle-alert";
  import CirclePause from "@lucide/svelte/icons/circle-pause";
  import CirclePlay from "@lucide/svelte/icons/circle-play";
  import Clock from "@lucide/svelte/icons/clock";
  import FolderInput from "@lucide/svelte/icons/folder-input";
  import Lightbulb from "@lucide/svelte/icons/lightbulb";
  import Merge from "@lucide/svelte/icons/merge";
  import MessageCircleOff from "@lucide/svelte/icons/message-circle-off";
  import Pencil from "@lucide/svelte/icons/pencil";
  import Plus from "@lucide/svelte/icons/plus";
  import Radio from "@lucide/svelte/icons/radio";
  import RefreshCw from "@lucide/svelte/icons/refresh-cw";
  import RotateCcw from "@lucide/svelte/icons/rotate-ccw";
  import Snail from "@lucide/svelte/icons/snail";
  import Sticker from "@lucide/svelte/icons/sticker";
  import Trash from "@lucide/svelte/icons/trash-2";
  import Undo2 from "@lucide/svelte/icons/undo-2";
  import UserRound from "@lucide/svelte/icons/user-round";
  import Users from "@lucide/svelte/icons/users";
  import Waves from "@lucide/svelte/icons/waves";
  import X from "@lucide/svelte/icons/x";
  import { onMount, type Component } from "svelte";
  import type { ActivitiesData, PacChat, PacEntry, PacFamily } from "$lib/api";
  import LevelsMatrix from "$lib/components/activities/LevelsMatrix.svelte";
  import { ActivitiesPage } from "$lib/components/activities/page.svelte";
  import { countdown, dateOnly, familyName, lifetime, MODE, owner, plural, when } from "$lib/components/activities/pac";
  import PredicateField from "$lib/components/activities/PredicateField.svelte";
  import StartingTable from "$lib/components/activities/StartingTable.svelte";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import RowMenu from "$lib/components/kit/RowMenu.svelte";
  import SectionHeading from "$lib/components/kit/SectionHeading.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu";
  import { Progress } from "$lib/components/ui/progress";
  import { Switch } from "$lib/components/ui/switch";
  import ReviewItem from "$lib/components/waiting/ReviewItem.svelte";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import type { Destination, Tab } from "$lib/nav";
  import { shell } from "$lib/shell.svelte";
  import { cn } from "$lib/utils";

  // Settings → Activities (PAC §12): what the chats the owner turned on hear about them. Ten sections, top to bottom:
  // what is live now, what waits for a yes, the chats, the approved list, the levels, what Dom noticed, the covers,
  // the retired entries, health and the history of changes. Every write answers with the whole page model.
  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const page = new ActivitiesPage();
  onMount(() => {
    void page.load();
  });

  // A pending line's hold counts down; when one runs out the page asks again, once, for what each chat hears now.
  let tick = $state(Date.now());
  const now = $derived(new Date(tick));
  const pendingHolds = $derived(
    (page.data?.chats ?? []).flatMap((chat) =>
      chat.hears.flatMap((line) => {
        if (!line.pending || !line.visible_at) return [];
        const at = Date.parse(line.visible_at);
        const key = `${chat.chat_id}:${line.position}:${line.event_id ?? ""}:${line.visible_at}`;
        return Number.isFinite(at) ? [{ key, at }] : [];
      }),
    ),
  );
  const askedHolds = new Set<string>();
  $effect(() => {
    const holds = pendingHolds;
    const liveKeys = new Set(holds.map(({ key }) => key));
    for (const key of askedHolds) {
      if (!liveKeys.has(key)) askedHolds.delete(key);
    }
    if (!holds.length) return;

    // Recheck when a write settles, on the next timer tick, or when a background tab becomes visible.
    const busy = page.busy;
    const check = () => {
      const current = Date.now();
      tick = current;
      if (busy) return;
      const due = holds.filter(({ key, at }) => at <= current && !askedHolds.has(key));
      if (!due.length) return;
      for (const { key } of due) askedHolds.add(key);
      void page.load();
    };
    check();

    const timer = setInterval(check, 1000);
    const onVisible = () => {
      if (document.visibilityState === "visible") check();
    };
    document.addEventListener("visibilitychange", onVisible);
    return () => {
      clearInterval(timer);
      document.removeEventListener("visibilitychange", onVisible);
    };
  });

  let offDetails = $state(false); // with sharing off, everything past Now stays folded until asked for
  let starting = $state<PacChat | null>(null); // the chat whose starting table is open
  let editing = $state<{ id: number; how: "edit" | "move" | "merge" } | null>(null);
  let target = $state(""); // the family or entry a move or merge goes to
  let addingTo = $state<string | null>(null); // a family whose Add activity field is open
  let editingDraft = $state<string | null>(null);
  let deleting = $state<ActivitiesData["archive"][number] | null>(null);
  let restoreRefused = $state<Record<number, string>>({});
  let historyAll = $state(false);

  const DIRECTIVE_ICON: Record<string, Component> = { media: Sticker, pace: MessageCircleOff, tone: Waves };
  const DEGRADED: Record<string, string> = {
    canary: "the privacy checks missed a case",
    screen: "the leak screen stopped answering",
    jev: "the checks model isn't reachable",
  };
  const SHADOW_WORDS: [string, string][] = [
    ["pick", "Activities picked"],
    ["draft", "Drafts made"],
    ["draft_refused", "Drafts refused"],
    ["draft_approve", "Drafts approved"],
    ["draft_reject", "Drafts rejected"],
    ["card_allow", "Cards allowed"],
    ["card_notnow", "Not now"],
    ["less", "Said less"],
    ["wrong", "That's wrong"],
    ["canary", "Check runs"],
  ];
  const CAP_WORDS: Record<string, string> = { read: "Reads of your DMs", observe: "Group messages noticed", draft: "New drafts" };

  /** The chat a directive is for: one chat's title, or a class. */
  function targetName(data: ActivitiesData, value: string): string {
    if (value === "groups") return "Every group";
    if (value === "friends") return "Every friend's DM";
    if (value === "everywhere") return "Every chat";
    const id = Number(value.replace(/^chat:/, ""));
    return data.chats.find((chat) => chat.chat_id === id)?.title ?? value;
  }

  /** Turned-on chats that hear exactly the same, grouped as in the note: groups first, then friends. */
  function heardGroups(data: ActivitiesData) {
    const groups = new Map<string, { chats: PacChat[]; hears: PacChat["hears"] }>();
    const on = data.chats.filter((chat) => chat.on).sort((a, b) => Number(a.class !== "groups") - Number(b.class !== "groups"));
    for (const chat of on) {
      const key = JSON.stringify(chat.hears.map((line) => [line.position, line.text, line.pending, line.visible_at ?? null]));
      const group = groups.get(key) ?? { chats: [], hears: chat.hears };
      group.chats.push(chat);
      groups.set(key, group);
    }
    return [...groups.values()];
  }

  const names = (chats: { title: string }[]) =>
    chats.length <= 2 ? chats.map((chat) => chat.title).join(" and ") : `${chats.slice(0, -1).map((chat) => chat.title).join(", ")} and ${chats.at(-1)!.title}`;

  function lastUsed(entry: PacEntry): string {
    const uses = plural(entry.uses, "use");
    return entry.last_used ? `${uses} · last ${when(entry.last_used, now)}` : entry.uses ? uses : "Not used yet";
  }

  function startEdit(entry: PacEntry, how: "edit" | "move" | "merge") {
    editing = { id: entry.id, how };
    target = "";
  }

  async function saveEntry(body: object) {
    const outcome = await page.act("entries", body, { quiet: true });
    if (outcome.ok) editing = null;
    return outcome;
  }

  async function restore(item: ActivitiesData["archive"][number]) {
    const outcome = await page.act("entries", { op: "restore", id: item.id, rev: item.rev }, { quiet: true });
    restoreRefused = { ...restoreRefused, [item.id]: outcome.ok ? "" : (outcome.error ?? "") };
  }

  function turn(chat: PacChat, on: boolean) {
    if (on) starting = chat;
    else void page.act("chats", { chat_id: chat.chat_id, on: false }, { done: `${chat.title} is off: it hears nothing now.` });
  }

  const sortedHistory = $derived([...(page.data?.history ?? [])].sort((a, b) => b.at.localeCompare(a.at) || b.id - a.id));
</script>

{#snippet modeChip(mode: ActivitiesData["settings"]["mode"])}
  {@const meta = MODE[mode]}
  <span class={cn("inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-meta font-medium", meta.tone)}>
    <meta.icon class="size-3.5" aria-hidden="true" />
    <span>{meta.label}</span>
    {#if mode === "shadow"}<span class="font-normal text-muted-foreground">· would hear</span>{/if}
    <span class="sr-only">: {meta.detail}</span>
  </span>
{/snippet}

{#snippet lineRow(icon: Component, sentence: string, meta: string, clear: string, position: string, extra?: string, link?: { href: string; text: string })}
  {@const Icon = icon}
  <li class="flex items-start gap-3 px-4 py-3 sm:px-5">
    <span class="mt-0.5 grid size-8 shrink-0 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true"><Icon class="size-4" /></span>
    <div class="min-w-0 flex-1">
      <p class="font-medium break-words">{sentence}</p>
      <p class="text-meta text-muted-foreground">
        {#if link}<a href={link.href} class="text-signal-strong underline underline-offset-2 hover:decoration-2">{link.text}</a>{meta ? " · " : ""}{/if}{meta}
      </p>
      {#if extra}<p class="mt-1 text-meta text-status-waiting">{extra}</p>{/if}
    </div>
    <IconButton label={clear} icon={X} disabled={page.busy} onclick={() => page.act("clear", { position }, { done: "Cleared everywhere." })} />
  </li>
{/snippet}

<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb}>
  {#snippet aside()}
    {#if shell.carried}
      <PageAction href="/app/memory/carried" icon={History} label="Carried history" />
    {/if}
  {/snippet}
</PageHeader>
<PageTabs {destination} {tab} />

{#if page.failed}
  <StatusNote tone="error" title="Couldn't load activity sharing" detail={`Dom's dashboard answered: ${page.failed}.`}>
    <Button variant="secondary" onclick={() => page.load()}>Retry</Button>
  </StatusNote>
{/if}
{#if page.data === null}
  {#if !page.failed}<Skeleton shape="panels" count={3} />{/if}
{:else}
  {@const data = page.data}
  {@const settings = data.settings}
  {@const lines = (data.now.pick ? 1 : 0) + data.now.typed.length + data.now.directives.length}
  {@const turnedOn = data.chats.filter((chat) => chat.on)}
  <div class="grid gap-10">
    <!-- 1. Now -->
    <section aria-labelledby="activities-now" class="min-w-0">
      <SectionHeading id="activities-now" title="Now" kicker={`${String(lines).padStart(2, "0")} live · ${plural(turnedOn.length, "chat")} on`}>
        {#snippet badge()}{@render modeChip(settings.mode)}{/snippet}
      </SectionHeading>
      <div class="grid gap-3">
        {#if settings.mode === "off"}
          <p class="rounded-xl border border-dashed px-4 py-3 text-sm text-muted-foreground">
            Activity sharing is off: nothing is read and no chat hears anything.
            <a href="/app/system?section=permissions" class="text-signal-strong underline underline-offset-2 hover:decoration-2">Settings → {look.on ? "Permissions" : "What Dom may do"}</a>
          </p>
        {/if}
        {#if data.state.degraded}
          <div role="alert" class="flex flex-wrap items-center gap-3 rounded-xl border border-coral/45 bg-coral-tint px-4 py-3 text-coral">
            <CircleAlert class="size-4 shrink-0" aria-hidden="true" />
            <p class="min-w-0 flex-1 text-sm">
              Sharing is reduced: {DEGRADED[data.state.degraded_reason ?? ""] ?? "a check failed"}. Chats hear less until the checks pass again.
            </p>
            <Button size="sm" variant="destructive" disabled={page.busy} onclick={() => page.act("canary")}><RefreshCw aria-hidden="true" /> Retry checks</Button>
          </div>
        {/if}
        {#if data.state.dropped}
          <div role="alert" class="flex flex-wrap items-center gap-3 rounded-xl border border-coral/45 bg-coral-tint px-4 py-3 text-coral">
            <CircleAlert class="size-4 shrink-0" aria-hidden="true" />
            <p class="min-w-0 flex-1 text-sm">A change couldn't reach you in your DM, so no chat heard it.</p>
            <Button size="sm" variant="destructive" disabled={page.busy} onclick={() => page.act("try-again")}>Try again</Button>
          </div>
        {/if}
        {#if data.state.paused}
          <div class="flex flex-wrap items-center gap-3 rounded-xl border border-status-paused/45 px-4 py-3">
            <CirclePause class="size-4 shrink-0 text-status-paused" aria-hidden="true" />
            <p class="min-w-0 flex-1 text-sm">Sharing is paused: no chat hears anything until you resume.</p>
            <Button size="sm" disabled={page.busy} onclick={() => page.act("resume")}><CirclePlay aria-hidden="true" /> Resume</Button>
          </div>
        {/if}

        <Card.Root class="gap-0 py-0">
          {#if lines}
            <ul class="divide-y" aria-label="What is live now">
              {#if data.now.pick}
                {@const pick = data.now.pick}
                {@render lineRow(
                  Radio,
                  pick.sentence || "A cover",
                  pick.until ? `ends ${when(pick.until, now)}` : "",
                  "Clear the activity",
                  "activity",
                  undefined,
                  pick.source_msg ? { href: `/app?message=${pick.source_msg}`, text: `from your DM, ${pick.source_at}` } : undefined,
                )}
              {/if}
              {#each data.now.typed as line (line.position)}
                {@render lineRow(Clock, line.sentence, line.until ? `ends ${when(line.until, now)}` : "until you say", "Clear your availability", line.position)}
              {/each}
              {#each data.now.directives as directive (directive.kind)}
                {@render lineRow(
                  DIRECTIVE_ICON[directive.kind] ?? Radio,
                  directive.sentence ?? directive.value,
                  `${targetName(data, directive.target)}${directive.until ? ` · until ${when(directive.until, now)}` : ""}`,
                  `Clear the ${directive.kind} directive`,
                  `directive:${directive.kind}`,
                  directive.skipped.length ? `Not turned on, so it doesn't apply: ${directive.skipped.join(", ")}` : undefined,
                )}
              {/each}
            </ul>
          {:else}
            <p class="px-5 py-4 text-sm text-muted-foreground">Nothing right now. Dom picks your activity from what you tell him in your DM.</p>
          {/if}

          <div class="border-t px-4 py-4 sm:px-5">
            <h3 class="flex items-center gap-1.5 font-semibold">
              {settings.mode === "on" ? "What each chat hears" : "What each chat would hear"}
              <InfoGlyph label="About what each chat hears">
                Chats that hear the same are grouped, as in the note in your DM. Anything new or more revealing waits
                {settings.hold_seconds} s after its note reaches you, so you can Undo it before any chat sees it.
              </InfoGlyph>
            </h3>
            {#if settings.mode !== "on"}
              {#if data.summary.length}
                <ul class="mt-2 grid gap-1.5 text-sm">
                  {#each data.summary as line (line)}<li class="break-words">{line}</li>{/each}
                </ul>
              {:else}
                <p class="mt-2 text-sm text-muted-foreground">Nothing yet.</p>
              {/if}
            {:else if turnedOn.length === 0}
              <p class="mt-2 text-sm text-muted-foreground">No chat is turned on yet. Turn one on under Chats below.</p>
            {:else}
              <ul class="mt-3 grid gap-3">
                {#each heardGroups(data) as group (group.chats.map((chat) => chat.chat_id).join())}
                  <li class="rounded-lg border bg-raised/30 px-3 py-2.5">
                    <p class="flex flex-wrap items-center gap-x-2 text-sm font-medium">
                      {names(group.chats)}
                      <span class="text-meta font-normal text-muted-foreground">{group.chats.every((chat) => chat.class === "groups") ? (group.chats.length > 1 ? "groups" : "group") : group.chats.every((chat) => chat.class === "friends") ? "DM" : ""}</span>
                    </p>
                    {#if group.hears.length}
                      <ul class="mt-1.5 grid gap-1.5">
                        {#each group.hears as line, index (index)}
                          <li class="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
                            {#if line.pending}
                              <span class="inline-flex items-center gap-1 rounded-md border border-status-waiting/45 px-1.5 py-0.5 font-mono text-caption text-status-waiting tabular-nums">
                                <Clock class="size-3" aria-hidden="true" />
                                {line.visible_at ? countdown(line.visible_at, tick) : "after its note"}
                              </span>
                              <span class="break-words">{line.text}</span>
                              {#if line.event_id}
                                <Button size="xs" variant="outline" disabled={page.busy} onclick={() => page.act("undo", { event_id: line.event_id })}>
                                  <Undo2 aria-hidden="true" /> Undo <span class="sr-only">"{line.text}" for {names(group.chats)}</span>
                                </Button>
                              {/if}
                            {:else}
                              <span class="break-words"><span class="text-muted-foreground">hears</span>{" "}{line.text}</span>
                            {/if}
                          </li>
                        {/each}
                      </ul>
                    {:else}
                      <p class="mt-1 text-sm text-muted-foreground">Nothing</p>
                    {/if}
                  </li>
                {/each}
              </ul>
            {/if}
          </div>
          {#if settings.mode !== "off"}
          <Card.Footer class="flex-wrap gap-2 border-t py-4">
            {#if data.state.paused}
              <Button disabled={page.busy} onclick={() => page.act("resume")}><CirclePlay aria-hidden="true" /> Resume sharing</Button>
            {:else}
              <Button variant="outline" disabled={page.busy} onclick={() => page.act("pause")}><CirclePause aria-hidden="true" /> Pause sharing</Button>
            {/if}
          </Card.Footer>
          {/if}
        </Card.Root>
      </div>
    </section>

    {#if settings.mode === "off" && !offDetails}
      <!-- Off, nothing below does anything: the rest of the page waits behind one button. -->
      <Button variant="outline" class="justify-self-start" aria-expanded={false} onclick={() => (offDetails = true)}>
        Show the setup anyway
      </Button>
    {:else}
    <!-- 2. Waiting -->
    <section aria-labelledby="activities-waiting" id="activities-waiting-section" class="min-w-0 scroll-mt-20">
      <SectionHeading
        id="activities-waiting"
        title="Waiting"
        kicker={`${plural(data.waiting.drafts.length, "draft")} · ${plural(data.waiting.cards.length, "card")}`}
      />
      {#if data.waiting.drafts.length || data.waiting.cards.length}
        <ul class="grid gap-4 lg:grid-cols-2">
          {#each data.waiting.drafts as draft (draft.proposal_id)}
            {@const family = data.families.find((item) => item.family === draft.family)}
            <li>
              <ReviewItem kind="New activity" title={`${owner(draft.predicate)}.`} icon={Radio} id={draft.proposal_id} class="h-full">
                <p class="text-muted-foreground">
                  {#if draft.new_family}
                    A new kind of activity: the chats you've turned on would hear it once you approve it.
                  {:else}
                    Under {familyName(draft.family)}. No chat hears it until you allow it per chat; meanwhile they hear
                    “{family?.general.sentence ?? owner("is busy")}”
                  {/if}
                </p>
                {#if editingDraft === draft.proposal_id}
                  <PredicateField
                    id={`draft-${draft.proposal_id}-wording`}
                    label="New wording"
                    value={draft.predicate}
                    busy={page.busy}
                    onsave={async (predicate) => {
                      const outcome = await page.act("entries", { op: "edit", id: draft.entry_id, rev: draft.rev, predicate }, { quiet: true });
                      if (outcome.ok) editingDraft = null;
                      return outcome;
                    }}
                    oncancel={() => (editingDraft = null)}
                  />
                {/if}
                {#snippet actions()}
                  <Button disabled={page.busy} onclick={() => page.act("entries", { op: "approve", id: draft.entry_id, rev: draft.rev })}>Approve</Button>
                  <Button variant="outline" disabled={page.busy} aria-expanded={editingDraft === draft.proposal_id} onclick={() => (editingDraft = editingDraft === draft.proposal_id ? null : draft.proposal_id)}>
                    <Pencil aria-hidden="true" /> Edit wording
                  </Button>
                  <Button variant="destructive" disabled={page.busy} onclick={() => page.act("entries", { op: "reject", id: draft.entry_id, rev: draft.rev })}>Reject</Button>
                {/snippet}
              </ReviewItem>
            </li>
          {/each}
          {#each data.waiting.cards as card (card.proposal_id)}
            {@const seen = data.noticed.find((item) => item.entry_id === card.entry_id && item.chat_id === card.chat_id)}
            <li>
              <ReviewItem kind="Let a chat hear more" title={`Let ${card.title} hear “${card.predicate}”?`} icon={Lightbulb} id={card.proposal_id} class="h-full">
                <p class="text-muted-foreground">
                  You told them yourself on {seen?.days.length ? `${plural(seen.days.length, "day")} (${seen.days.map(dateOnly).join(", ")})` : "2 days"}.
                  Now they hear “{card.now_hears ?? "nothing more"}”.
                </p>
                {#snippet actions()}
                  <Button disabled={page.busy} onclick={() => page.act("evidence", { op: "allow", entry_id: card.entry_id, chat_id: card.chat_id, proposal_id: card.proposal_id })}>Allow</Button>
                  <Button variant="outline" disabled={page.busy} onclick={() => page.act("evidence", { op: "notnow", entry_id: card.entry_id, chat_id: card.chat_id, proposal_id: card.proposal_id })}>Not now</Button>
                {/snippet}
              </ReviewItem>
            </li>
          {/each}
        </ul>
      {:else}
        <p class="rounded-xl border border-dashed px-4 py-3 text-sm text-muted-foreground">Nothing waiting. A new sentence or a learning question shows here and in Waiting for you.</p>
      {/if}
    </section>

    <!-- 3. Chats -->
    <section aria-labelledby="activities-chats" aria-describedby="activities-chats-summary" class="min-w-0">
      <SectionHeading
        id="activities-chats"
        title="Chats"
        summary="Only approved groups and friend DMs. Nothing is on until you turn it on."
        kicker={`${String(turnedOn.length).padStart(2, "0")} of ${String(data.chats.length).padStart(2, "0")} on`}
      />
      <Card.Root class="py-0">
        {#if data.chats.length}
          <ul class="divide-y">
            {#each data.chats as chat (chat.chat_id)}
              {@const Icon = chat.class === "groups" ? Users : UserRound}
              <li class="flex flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3 sm:px-5">
                <span class="grid size-8 shrink-0 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true"><Icon class="size-4" /></span>
                <div class="min-w-0 flex-1">
                  <p class="flex flex-wrap items-center gap-2">
                    <label for={`chat-on-${chat.chat_id}`} class="font-medium break-words">{chat.title}</label>
                    {#if chat.own_levels}<Badge variant="outline">own levels</Badge>{/if}
                  </p>
                  <p class="text-meta text-muted-foreground">
                    {chat.class === "groups" ? "Group" : "Friend's DM"} · {chat.on ? `on since ${chat.on_at ? dateOnly(chat.on_at.slice(0, 10)) : "now"}` : "off"}{chat.on && chat.members ? ` · ${plural(chat.members, "member")} when turned on` : ""}
                  </p>
                </div>
                <Switch
                  id={`chat-on-${chat.chat_id}`}
                  checked={chat.on}
                  disabled={page.busy}
                  aria-label={`${chat.title} hears your activity`}
                  onCheckedChange={(on) => turn(chat, on)}
                />
              </li>
            {/each}
          </ul>
        {:else}
          <p class="px-5 py-4 text-sm text-muted-foreground">No approved chats yet.</p>
        {/if}
      </Card.Root>
    </section>

    <!-- 4. Activities -->
    <section aria-labelledby="activities-list" class="min-w-0">
      <SectionHeading
        id="activities-list"
        title="Activities"
        kicker={`${String(data.families.length).padStart(2, "0")} of ${data.limits.families} kinds`}
      >
        {#snippet badge()}
          <InfoGlyph label="About the activity list">
            Dom only ever says a sentence from this list, picked from what you tell him in your DM. Each kind has a general
            sentence every chat may hear and more specific ones a chat hears only once you allow it. Dom drafts a new one at
            most 3 times a day and asks you first.
          </InfoGlyph>
        {/snippet}
      </SectionHeading>
      <div class="grid gap-4 lg:grid-cols-2">
        {#each data.families as family (family.family)}
          {@render familyCard(data, family)}
        {/each}
      </div>
    </section>

    <!-- 5. What each chat hears -->
    <section aria-labelledby="activities-levels" class="min-w-0">
      <SectionHeading id="activities-levels" title="What each chat hears" kicker={`${String(data.levels.columns.length).padStart(2, "0")} columns`}>
        {#snippet badge()}
          <InfoGlyph label="About the levels">
            A kind at General lets a chat hear its general sentence; at Nothing it hears nothing of it. Expand a kind to let
            a chat hear a specific sentence. A chat's own column overrides its class. The glyph in a cell says where it came
            from: set when the chat was turned on, your words in your DM, Too much, allowed from a card, or set here. Anything
            that reveals more waits behind its note, so you can Undo it.
          </InfoGlyph>
        {/snippet}
      </SectionHeading>
      <LevelsMatrix {page} {data} />
    </section>

    <!-- 6. What Dom has noticed -->
    <section aria-labelledby="activities-noticed" class="min-w-0">
      <SectionHeading id="activities-noticed" title="What Dom has noticed" kicker={`${String(data.noticed.length).padStart(2, "0")} pairs`}>
        {#snippet badge()}
          <InfoGlyph label="About what Dom notices">
            When you tell a turned-on group yourself what you're up to, Dom notes the day. After 2 different days in 30 he
            asks you once whether that chat may hear it. He never loosens anything on his own.
          </InfoGlyph>
        {/snippet}
      </SectionHeading>
      <Card.Root class="py-0">
        {#if data.noticed.length}
          <ul class="divide-y">
            {#each data.noticed as item (`${item.entry_id}:${item.chat_id}`)}
              {@const name = `“${item.predicate}” in ${item.title}`}
              <li class="flex flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3 sm:px-5">
                <div class="min-w-0 flex-1">
                  <p class="font-medium break-words">{name}</p>
                  <p class="text-meta text-muted-foreground">
                    {#if item.retired}
                      Retired: Dom won't ask again
                    {:else if item.snoozed_until}
                      Not now, until {dateOnly(item.snoozed_until.slice(0, 10))}
                    {:else}
                      Seen on {plural(item.days.length, "day")}{item.days.length ? `: ${item.days.map(dateOnly).join(", ")}` : ""}{item.proposal_id ? " · a card is waiting" : ""}
                    {/if}
                  </p>
                </div>
                <div class="flex items-center gap-1">
                  <Button size="sm" variant="outline" disabled={page.busy} onclick={() => page.act("evidence", { op: "allow", entry_id: item.entry_id, chat_id: item.chat_id, ...(item.proposal_id ? { proposal_id: item.proposal_id } : { snapshot: item.snapshot }) })}>
                    Allow now <span class="sr-only">{name}</span>
                  </Button>
                  <RowMenu label={`Actions for ${name}`} disabled={page.busy}>
                    {#if item.retired}
                      <DropdownMenu.Item onSelect={() => page.act("evidence", { op: "unretire", entry_id: item.entry_id, chat_id: item.chat_id })}>
                        <RotateCcw aria-hidden="true" /> Un-retire
                      </DropdownMenu.Item>
                    {/if}
                    <DropdownMenu.Item onSelect={() => page.act("evidence", { op: "forget", entry_id: item.entry_id, chat_id: item.chat_id })}>
                      <Trash aria-hidden="true" /> Forget
                    </DropdownMenu.Item>
                  </RowMenu>
                </div>
              </li>
            {/each}
          </ul>
        {:else}
          <p class="px-5 py-4 text-sm text-muted-foreground">Nothing yet.</p>
        {/if}
      </Card.Root>
    </section>

    <div class="grid gap-10 lg:grid-cols-2 lg:gap-6">
      <!-- 7. Covers -->
      <section aria-labelledby="activities-covers" class="min-w-0">
        <SectionHeading id="activities-covers" title="Covers" kicker={settings.covers ? "Allowed" : "Off"} />
        <Card.Root class="gap-0 py-0">
          <p class="border-b px-4 py-3 text-sm sm:px-5">
            {settings.covers ? "Dom may use a cover when you're staying in or skipping something." : "Dom never uses a cover."}
            <a href="/app/system" class="text-signal-strong underline underline-offset-2 hover:decoration-2">Change in Settings</a>
          </p>
          <ul class="divide-y">
            {#each data.covers as cover (cover.code)}
              <li class="px-4 py-3 sm:px-5">
                <p class="text-sm font-medium">{cover.sentence}</p>
                <p class="text-meta text-muted-foreground">{cover.last_used ? `Last used ${when(cover.last_used, now)}` : "Never used"}</p>
              </li>
            {/each}
          </ul>
        </Card.Root>
      </section>

      <!-- 8. Rejected, expired and archived -->
      <section aria-labelledby="activities-archive" class="min-w-0">
        <SectionHeading id="activities-archive" title="Rejected, expired and archived" kicker={`${String(data.archive.length).padStart(2, "0")} entries`} />
        <Card.Root class="py-0">
          {#if data.archive.length}
            <ul class="divide-y">
              {#each data.archive as item (item.id)}
                {@const name = `“${item.predicate}”`}
                <li class="flex flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3 sm:px-5">
                  <div class="min-w-0 flex-1">
                    <p class="flex flex-wrap items-center gap-2"><span class="font-medium break-words">{owner(item.predicate)}</span><Badge variant="outline">{item.status}</Badge></p>
                    <p class="text-meta text-muted-foreground">{familyName(item.family)} · {dateOnly(item.at.slice(0, 10))}</p>
                    {#if restoreRefused[item.id]}<p role="alert" class="text-meta text-coral">Not restored: it {restoreRefused[item.id]}.</p>{/if}
                  </div>
                  <div class="flex items-center gap-1">
                    <Button size="sm" variant="outline" disabled={page.busy} onclick={() => restore(item)}><RotateCcw aria-hidden="true" /> Restore <span class="sr-only">{name}</span></Button>
                    <IconButton label={`Delete ${name}`} icon={Trash} disabled={page.busy} onclick={() => (deleting = item)} />
                  </div>
                </li>
              {/each}
            </ul>
          {:else}
            <p class="px-5 py-4 text-sm text-muted-foreground">Nothing here.</p>
          {/if}
        </Card.Root>
      </section>
    </div>

    <!-- 9. Health -->
    <section aria-labelledby="activities-health" class="min-w-0">
      <SectionHeading id="activities-health" title="Health" kicker="Checks · caps · counts" />
      <Card.Root class="gap-4">
        <Card.Content class="grid gap-5 lg:grid-cols-3">
          <dl class="grid content-start gap-x-4 gap-y-2 text-sm sm:grid-cols-[auto_1fr]">
            <dt class="text-muted-foreground">Mode</dt>
            <dd>{@render modeChip(settings.mode)}</dd>
            <dt class="text-muted-foreground">Checks model</dt>
            <dd class="font-mono text-meta break-all">{settings.jev_model}</dd>
            <dt class="text-muted-foreground">Last check run</dt>
            <dd>
              {#if data.state.canary}
                {#if data.state.canary.missed.length}
                  <span class="text-coral">Missed {data.state.canary.missed.join(", ")}</span>
                {:else}
                  <span class="text-status-done">Passed</span>
                {/if}
                <span class="text-muted-foreground"> · {when(data.state.canary.at, now)}{data.state.canary.reached ? `, ${plural(data.state.canary.reached, "case")}` : ""}</span>
              {:else}
                <span class="text-muted-foreground">Not run yet</span>
              {/if}
            </dd>
          </dl>
          <div class="grid content-start gap-3 border-t pt-4 lg:border-t-0 lg:border-l lg:pt-0 lg:pl-5">
            <p class="kicker">Today's use</p>
            {#each Object.entries(data.health.caps) as [key, cap] (key)}
              {@const used = data.health.counts[key] ?? 0}
              <div class="grid gap-1">
                <div class="flex items-baseline justify-between gap-3 text-sm">
                  <span>{CAP_WORDS[key] ?? key}</span>
                  <span class="font-mono text-meta tabular-nums text-muted-foreground">{used} of {cap} today</span>
                </div>
                <Progress value={Math.min(used, cap)} max={cap} aria-label={`${CAP_WORDS[key] ?? key}: ${used} of ${cap} today`} />
              </div>
            {/each}
          </div>
          <div class="grid content-start gap-2 border-t pt-4 lg:border-t-0 lg:border-l lg:pt-0 lg:pl-5">
            <p class="kicker">Last 30 days</p>
            <dl class="grid grid-cols-2 gap-x-4 gap-y-1.5 text-sm">
              {#each SHADOW_WORDS as [key, label] (key)}
                <div class="flex items-baseline justify-between gap-2">
                  <dt class="text-meta text-muted-foreground">{label}</dt>
                  <dd class="font-mono tabular-nums">{data.health.shadow[key] ?? 0}</dd>
                </div>
              {/each}
            </dl>
          </div>
        </Card.Content>
        <Card.Footer class="flex-wrap gap-2 border-t pt-4">
          <Button variant="outline" disabled={page.busy} onclick={() => page.act("canary")}><RefreshCw aria-hidden="true" /> Retry checks</Button>
        </Card.Footer>
      </Card.Root>
    </section>

    <!-- 10. History -->
    <section aria-labelledby="activities-history" class="min-w-0">
      <SectionHeading id="activities-history" title="History" kicker={`${String(sortedHistory.length).padStart(2, "0")} changes · 30 days`}>
        {#snippet badge()}
          <InfoGlyph label="About the history">What changed and why, in words. It holds no text of yours. For which chat heard which sentence, see Carried history.</InfoGlyph>
        {/snippet}
      </SectionHeading>
      <Card.Root class="py-0">
        {#if sortedHistory.length}
          <ol class="divide-y">
            {#each historyAll ? sortedHistory : sortedHistory.slice(0, 10) as event (event.id)}
              <li class="flex items-baseline gap-4 px-4 py-2.5 sm:px-5">
                <time datetime={event.at} class="w-20 shrink-0 font-mono text-meta text-muted-foreground tabular-nums">{when(event.at, now)}</time>
                <p class="min-w-0 text-sm break-words">{event.words.charAt(0).toUpperCase() + event.words.slice(1)}</p>
              </li>
            {/each}
          </ol>
        {:else}
          <p class="px-5 py-4 text-sm text-muted-foreground">No changes in the last 30 days.</p>
        {/if}
        <Card.Footer class="flex-wrap gap-2 border-t py-3">
          {#if sortedHistory.length > 10}
            <Button size="sm" variant="outline" aria-expanded={historyAll} onclick={() => (historyAll = !historyAll)}>{historyAll ? "Show fewer" : `Show all ${sortedHistory.length}`}</Button>
          {/if}
          {#if shell.carried}
            <a href="/app/memory/carried" class="inline-flex items-center gap-1 text-sm text-signal-strong underline underline-offset-2 hover:decoration-2">
              What each chat heard: Carried history <ArrowRight class="size-3.5" aria-hidden="true" />
            </a>
          {/if}
        </Card.Footer>
      </Card.Root>
    </section>
    {/if}
  </div>

  <StartingTable
    bind:chat={starting}
    {data}
    hold={settings.hold_seconds}
    busy={page.busy}
    onconfirm={(chat, setup) => page.act("chats", { chat_id: chat.chat_id, on: true, setup }, { done: `${chat.title} is on: it hears your activity once your note arrives.` })}
  />
{/if}

{#snippet familyCard(data: ActivitiesData, family: PacFamily)}
  {@const full = family.count >= family.max}
  <Card.Root aria-labelledby={`family-${family.family}`} class="min-w-0 gap-0">
    <Card.Header>
      <Card.Title id={`family-${family.family}`} class="text-base font-semibold">{familyName(family.family)}</Card.Title>
      <Card.Description class="break-words">“{family.general.sentence}” · lasts {lifetime(family.lifetime_minutes)}</Card.Description>
      <Card.Action><span class="kicker">{family.count} of {family.max}</span></Card.Action>
    </Card.Header>
    <Card.Content class="mt-4 grid gap-0 px-0">
      {#if family.entries.length}
        <ul class="divide-y border-t">
          {#each family.entries as entry (entry.id)}
            {@const name = `“${entry.predicate}”`}
            <li class="grid gap-2 px-4 py-2.5 sm:px-5">
              <div class="flex items-center gap-2">
                <div class="min-w-0 flex-1">
                  <p class="text-sm font-medium break-words">{entry.sentence}</p>
                  <p class="flex items-center gap-1 text-meta text-muted-foreground">
                    {lastUsed(entry)}
                    {#if entry.rarely_used && entry.uses}
                      <InfoGlyph label={`${name} is rarely used`} icon={Snail} class="size-5">Rarely used: not in the last 60 days. Archive it to keep the list short.</InfoGlyph>
                    {/if}
                  </p>
                </div>
                <RowMenu label={`Actions for ${name}`} disabled={page.busy}>
                  <DropdownMenu.Item onSelect={() => startEdit(entry, "edit")}><Pencil aria-hidden="true" /> Edit wording</DropdownMenu.Item>
                  <DropdownMenu.Item disabled={data.families.length < 2} onSelect={() => startEdit(entry, "move")}><FolderInput aria-hidden="true" /> Move to family</DropdownMenu.Item>
                  <DropdownMenu.Item disabled={family.entries.length < 2} onSelect={() => startEdit(entry, "merge")}><Merge aria-hidden="true" /> Merge into…</DropdownMenu.Item>
                  <DropdownMenu.Separator />
                  <DropdownMenu.Item onSelect={() => page.act("entries", { op: "archive", id: entry.id, rev: entry.rev })}><Archive aria-hidden="true" /> Archive</DropdownMenu.Item>
                </RowMenu>
              </div>
              {#if editing?.id === entry.id && editing.how === "edit"}
                <PredicateField
                  id={`entry-${entry.id}-wording`}
                  label={`New wording for ${name}`}
                  value={entry.predicate}
                  busy={page.busy}
                  onsave={(predicate) => saveEntry({ op: "edit", id: entry.id, rev: entry.rev, predicate })}
                  oncancel={() => (editing = null)}
                />
              {:else if editing?.id === entry.id}
                {@const how = editing.how}
                <form
                  class="flex flex-wrap items-end gap-2"
                  onsubmit={(event) => {
                    event.preventDefault();
                    if (!target) return;
                    void saveEntry(how === "move" ? { op: "reparent", id: entry.id, rev: entry.rev, family: target } : { op: "merge", id: entry.id, rev: entry.rev, into: Number(target) });
                  }}
                >
                  <div class="grid min-w-0 flex-1 basis-48 gap-1.5">
                    <label for={`entry-${entry.id}-target`} class="text-meta text-muted-foreground">{how === "move" ? `Move ${name} to` : `Merge ${name} into`}</label>
                    <NativeSelect id={`entry-${entry.id}-target`} size="sm" bind:value={target}>
                      <option value="">Choose…</option>
                      {#if how === "move"}
                        {#each data.families.filter((item) => item.family !== family.family) as other (other.family)}
                          <option value={other.family} disabled={other.count >= other.max}>{familyName(other.family)}</option>
                        {/each}
                      {:else}
                        {#each family.entries.filter((item) => item.id !== entry.id) as other (other.id)}
                          <option value={String(other.id)}>{other.predicate}</option>
                        {/each}
                      {/if}
                    </NativeSelect>
                  </div>
                  <Button type="submit" size="sm" disabled={!target || page.busy}>{how === "move" ? "Move" : "Merge"}</Button>
                  <Button type="button" size="sm" variant="outline" onclick={() => (editing = null)}>Cancel</Button>
                </form>
                <p class="text-meta text-muted-foreground">
                  {how === "move" ? "Each chat's level for it starts again at its new kind's general sentence." : "Its uses join the other, and it leaves the list."}
                </p>
              {/if}
            </li>
          {/each}
        </ul>
      {:else}
        <p class="border-t px-5 py-3 text-sm text-muted-foreground">Only the general sentence.</p>
      {/if}
    </Card.Content>
    <Card.Footer class="mt-auto grid gap-2">
      {#if addingTo === family.family}
        <PredicateField
          id={`family-${family.family}-add`}
          label={`New activity under ${familyName(family.family)}`}
          action="Add"
          busy={page.busy}
          onsave={async (predicate) => {
            const outcome = await page.act("entries", { op: "add", family: family.family, predicate, slot: family.general.slot }, { quiet: true });
            if (outcome.ok) addingTo = null;
            return outcome;
          }}
          oncancel={() => (addingTo = null)}
        />
      {:else}
        <Button variant="ghost" size="sm" class="w-fit" disabled={full || page.busy} onclick={() => (addingTo = family.family)}>
          <Plus aria-hidden="true" /> Add activity <span class="sr-only">under {familyName(family.family)}</span>
        </Button>
      {/if}
    </Card.Footer>
  </Card.Root>
{/snippet}

<Confirm
  bind:open={() => deleting !== null, (value) => !value && (deleting = null)}
  title={`Delete “${deleting?.predicate}”?`}
  description="It leaves the list for good, with its levels and what Dom noticed about it. A status chats already heard stays in the Carried history."
  keep="Keep it"
  action="Delete"
  onconfirm={() => deleting && page.act("entries", { op: "delete", id: deleting.id, rev: deleting.rev })}
/>
