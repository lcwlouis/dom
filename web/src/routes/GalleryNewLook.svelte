<script lang="ts">
  import Bell from "@lucide/svelte/icons/bell";
  import BookOpen from "@lucide/svelte/icons/book-open";
  import CalendarDays from "@lucide/svelte/icons/calendar-days";
  import FileText from "@lucide/svelte/icons/file-text";
  import Lock from "@lucide/svelte/icons/lock";
  import MessagesSquare from "@lucide/svelte/icons/messages-square";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import Search from "@lucide/svelte/icons/search";
  import Send from "@lucide/svelte/icons/send";
  import Users from "@lucide/svelte/icons/users";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import DayBars, { type Day } from "$lib/components/kit/DayBars.svelte";
  import Inspect, { type InspectResult } from "$lib/components/kit/Inspect.svelte";
  import LookScope from "$lib/components/kit/LookScope.svelte";
  import Mark from "$lib/components/kit/Mark.svelte";
  import Morning from "$lib/components/kit/Morning.svelte";
  import Panel from "$lib/components/kit/Panel.svelte";
  import Row, { type RowItem } from "$lib/components/kit/Row.svelte";
  import SectionTabs from "$lib/components/kit/SectionTabs.svelte";
  import ShellBar from "$lib/components/kit/ShellBar.svelte";
  import Shelf from "$lib/components/kit/Shelf.svelte";
  import DiffLines from "$lib/components/memory/DiffLines.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Button } from "$lib/components/ui/button";
  import { Label } from "$lib/components/ui/label";
  import { Switch } from "$lib/components/ui/switch";
  import { look } from "$lib/look.svelte";
  import { galleryNewLook } from "$lib/nav";
  import { route } from "$lib/router.svelte";
  import { theme } from "$lib/theme.svelte";
  import { toast } from "$lib/toast.svelte";

  // The redesign's kit (slice A), every control in its states, with invented data only. Nothing here is wired to Dom:
  // every action is a demo and says so. It shows only while the "New look" switch is on; the switch lives here until
  // the design checkpoint (A2) signs the kit off. Specimens marked hover, pressed or focus sit in a [data-force]
  // wrapper that shows that state at rest (app.css: look-hover, look-active).

  // A source's typed adapter: the rows' stable public refs come from the record, never from the title or position.
  // Each record carries what its inspector shows and what its own actions do, so opening a row opens that request.
  type Request = {
    id: string;
    kind: "send" | "memory" | "invite" | "scheduled";
    title: string;
    where: string;
    label: string;
    origin?: string;
    quote?: string;
    effect: string;
    /** A held request: approve or reject it. */
    decide?: { approve: string; reject: string; approved: string; rejected: string };
    /** A send that is actually scheduled: the only thing that can be cancelled, and only by asking. */
    cancel?: string;
    /** A proposed change, shown as diff lines in the inspector's body. */
    lines?: string[];
  };
  const requests: Request[] = [
    {
      id: "q-101",
      kind: "send",
      title: "Send a message to Example Group",
      where: "Telegram group · 6 members",
      label: "Message",
      origin: "Asked in your DM at 08:42",
      quote: "See you at the park at eleven. I'll bring the snacks!",
      effect: "Example Group gets this text from Dom word for word, and all 6 members will see it.",
      decide: {
        approve: "Approve send",
        reject: "Reject",
        approved: "Approved. Delivery is reported separately once it happens (a demo: nothing was sent).",
        rejected: "Rejected. Nothing will be sent (a demo).",
      },
    },
    {
      id: "q-102",
      kind: "memory",
      title: "Remember Alex's tea order",
      where: "A note · Your DM only",
      label: "Note to remember",
      origin: "Asked in your DM at 08:40",
      quote: "Alex takes tea with oat milk, no sugar.",
      effect: "Dom keeps this note for your DM only. No group sees it or has it used there.",
      decide: {
        approve: "Remember it",
        reject: "Don't remember",
        approved: "Remembered. Dom can use it in your DM (a demo: nothing was saved).",
        rejected: "Not remembered. Nothing was saved (a demo).",
      },
    },
    {
      id: "q-103",
      kind: "invite",
      title: "Join the book club chat",
      where: "Group invite · From Sam",
      label: "Group invite",
      origin: "Sam invited Dom at 08:15",
      effect: "Dom joins Book club and can read and answer new messages there. Its 4 members will see Dom join.",
      decide: {
        approve: "Join the chat",
        reject: "Decline",
        approved: "Joined. Dom is in Book club now (a demo: nothing was joined).",
        rejected: "Declined. Dom stays out of Book club (a demo).",
      },
    },
  ];
  const scheduled: Request = {
    id: "s-201",
    kind: "scheduled",
    title: "Send the weekly reminder to Book club",
    where: "Scheduled · 18:00",
    label: "Scheduled message",
    origin: "Scheduled by you · sends at 18:00",
    quote: "Book club tonight at 19:30. Bring chapter 7!",
    effect: "Unless it's cancelled first, Dom sends this to Book club at 18:00 and its 4 members will see it.",
    cancel: "Cancellation requested. It counts once Dom confirms it; until then the send can still go out (a demo: nothing was sent).",
  };
  const change: Request = {
    id: "m-301",
    kind: "memory",
    title: "Update Alex's tea order",
    where: "A note · Your DM only",
    label: "Memory change",
    origin: "Asked in your DM at 08:40",
    lines: ["- Takes tea with milk", "+ Takes tea with oat milk, no sugar", " Prefers mornings for calls"],
    effect: "Dom will use the new wording in every chat where this note can be used.",
    decide: {
      approve: "Approve change",
      reject: "Reject",
      approved: "Approved. Dom uses the new wording from now on (a demo: nothing changed).",
      rejected: "Rejected. The note stays as it was (a demo).",
    },
  };
  // Items this viewer may not see: the inspector must not show a word of them (screens/new-look.spec.ts checks).
  const hidden: Request = {
    id: "q-901",
    kind: "send",
    title: "Send a message to Planning Circle",
    where: "Telegram group · 11 members",
    label: "Group message",
    origin: "Asked in Planning Circle at 07:55",
    quote: "Moving Thursday's meeting to the library annex.",
    effect: "Planning Circle gets this text from Dom, and all 11 members will see it.",
    lines: ["- Meet in room 4B", "+ Meet in the library annex"],
    decide: {
      approve: "Approve send",
      reject: "Reject",
      approved: "Approved: the annex notice goes to Planning Circle (a demo).",
      rejected: "Rejected: Planning Circle hears nothing about the annex (a demo).",
    },
  };
  const hiddenNoOrigin: Request = {
    id: "q-902",
    kind: "send",
    title: "Share the rota with Night Shift",
    where: "Telegram group · 9 members",
    label: "Shared file",
    quote: "December rota, second draft",
    effect: "Night Shift gets the rota file, and all 9 members can open it.",
    lines: ["- Tuesday: Priya", "+ Tuesday: Marcus"],
    decide: {
      approve: "Approve send",
      reject: "Reject",
      approved: "Approved: the rota goes to Night Shift (a demo).",
      rejected: "Rejected: Night Shift keeps the old rota (a demo).",
    },
  };
  const requestRow = (request: Request): RowItem => ({
    ref: request.id,
    title: request.title,
    context: request.where,
    icon: { send: Send, memory: BookOpen, invite: Users, scheduled: Send }[request.kind],
    tone: ({ send: "attention", memory: "green", invite: "access", scheduled: "attention" } as const)[request.kind],
  });
  const waiting = requests.map(requestRow);
  const upcoming: RowItem[] = [
    { ref: "r-7", time: "09:30", title: "Pick up the parcel", context: "Reminder", icon: Bell, href: "/app/work/reminders" },
    { ref: "e-3", time: "11:00", title: "Lunch with Sam", context: "Calendar", icon: CalendarDays, href: "/app/today" },
    { ref: "j-2", time: "18:30", title: "Evening news digest", context: "A job Dom runs", icon: FileText, href: "/app/work/jobs" },
  ];
  const long: RowItem = {
    ref: "q-104",
    title: "Send a message to The Extraordinarily Long-Named Neighbourhood Residents' Association Weekend Planning Committee",
    context: "Telegram group · 148 members · https://example.com/a-very-long-unbroken-link-that-must-wrap-inside-its-row",
    icon: Send,
    tone: "attention",
  };
  const rooms: RowItem[] = [
    { ref: "dm", title: "Dom", context: "Your DM", icon: MessagesSquare },
    { ref: "g-1", title: "Example Group", context: "6 members", icon: Users, tone: "access" },
    { ref: "g-2", title: "Book club", context: "4 members", icon: Users, tone: "access" },
  ];
  let room = $state("dm");
  const days: Day[] = [
    ["2026-12-06", "Sun", "Sunday 6 December", 0.42, "$0.42"],
    ["2026-12-07", "Mon", "Monday 7 December", 1.18, "$1.18"],
    ["2026-12-08", "Tue", "Tuesday 8 December", 0.65, "$0.65"],
    ["2026-12-09", "Wed", "Wednesday 9 December", 2.04, "$2.04"],
    ["2026-12-10", "Thu", "Thursday 10 December", 0.31, "$0.31"],
    ["2026-12-11", "Fri", "Friday 11 December", 0.88, "$0.88"],
    ["2026-12-12", "Sat", "Saturday 12 December", 0.12, "$0.12"],
  ].map(([ref, label, full, value, amount]) => ({ ref, label, full, value, amount }) as Day);
  let day = $state("2026-12-09");
  let shelf = $state("all");

  // Sections are navigation: each is a link to this page with its own ?section, so a deep link lands on it.
  const section = $derived(new URLSearchParams(route.search).get("section") ?? "today");
  const sectionHref = (value: string) => `${galleryNewLook.href}&section=${value}`;
  const sections = ["Today", "Agenda", "Tasks", "Jobs"].map((label) => ({ value: label.toLowerCase(), label, href: sectionHref(label.toLowerCase()) }));
  const longSections = [
    ["memory", "Everything Dom remembers"],
    ["inbox", "Facts waiting for a yes or no"],
    ["life", "Dom's own life and journal"],
    ["briefs", "Briefs, files and exports"],
    ["media", "Photos, voice and video notes"],
  ].map(([value, label]) => ({ value, label, href: sectionHref(value), count: value === "inbox" ? 4 : undefined }));
  const sectionStates: { name: string; force?: string; current: boolean }[] = [
    { name: "Default", current: false },
    { name: "Hover", force: "hover", current: false },
    { name: "Pressed", force: "pressed", current: false },
    { name: "Selected", current: true },
    { name: "Selected, hovered", force: "hover", current: true },
    { name: "Focus", force: "focus", current: false },
  ];
  const rowStates: { name: string; force?: string; selected?: boolean; disabled?: boolean }[] = [
    { name: "Default" },
    { name: "Hover", force: "hover" },
    { name: "Pressed", force: "pressed" },
    { name: "Selected", selected: true },
    { name: "Focus", force: "focus" },
    { name: "Disabled (a write is pending)", disabled: true },
  ];

  // Inspect, opened on one request in each of its states.
  type Opened = { request: Request; variant: "dialog" | "sheet"; status?: "stale" | "denied" | "loading"; result?: InspectResult; long?: boolean; revocable?: boolean };
  let opened = $state<Opened | null>(null);
  let inspectOpen = $state(false);
  let result = $state<InspectResult | undefined>();
  function inspect(how: Opened) {
    opened = how;
    result = how.result;
    inspectOpen = true;
  }
  // A denied item opened with everything a real one could carry (a body and an outcome), none of which may show.
  const deniedWithAll = (request: Request): Opened => ({ request, variant: "dialog", status: "denied", result: { tone: "ok", text: request.decide!.approved } });
  // Access taken away while the inspector is open: a demo control inside it withdraws access on the spot.
  function withdraw() {
    if (opened) opened = { ...opened, status: "denied" };
  }
  const longQuote = "This is a much longer draft, to show the dialog scrolling while its actions stay at its foot. ".repeat(8) + "https://example.com/an-unbroken-link-that-still-has-to-wrap";

  const caption = "text-caption font-medium tracking-wide text-muted-foreground uppercase";
  const swatches = [
    ["Page", "bg-canvas", "The page behind everything"],
    ["Surface", "bg-surface", "Panels and dialogs"],
    ["Raised", "bg-raised", "Tiles, quotes, inset blocks"],
    ["Primary", "bg-primary", "Navigation and the main action"],
    ["Selected", "bg-look-selected", "What you picked, with its bar"],
    ["Hover", "bg-look-hover", "Only under the pointer"],
    ["Attention", "bg-look-attention-tint", "Needs you, counts"],
    ["Access", "bg-look-access-tint", "Who can see or use it"],
    ["Focus", "bg-[var(--focus)]", "The keyboard ring, nothing else"],
  ] as const;
</script>

{#snippet requestBody()}
  {#if opened?.request.lines}<DiffLines lines={opened.request.lines} />{/if}
  {#if opened?.revocable}
    <Button variant="outline" class="mt-3 min-h-11" onclick={withdraw}>Withdraw my access (a demo)</Button>
  {/if}
{/snippet}

<PageHeader kicker="Redesign / Slice A" title={galleryNewLook.label} subtitle="The new look's tokens and shared controls in every state, with invented data. Real pages don't use them yet.">
  {#snippet aside()}
    <div class="flex min-h-11 items-center gap-2.5 rounded-xl border bg-surface px-3">
      <Switch id="look-switch" checked={look.on} onCheckedChange={(on) => look.set(on ? "new" : "classic")} />
      <Label for="look-switch" class="text-sm">New look</Label>
    </div>
  {/snippet}
</PageHeader>

{#if !look.on}
  <StatusNote
    title="The new look is off"
    detail="Turn on New look to see the kit. It is a view preference in this browser only: pages that haven't moved to the new look stay exactly as they are either way."
  />
{:else}
  <LookScope class="@container -mx-4 grid gap-10 rounded-none px-4 py-6 sm:mx-0 sm:rounded-[1.5rem] sm:px-6 lg:px-8">
    <section aria-labelledby="nl-shell" class="grid gap-4">
      <h2 id="nl-shell" class="text-heading font-semibold tracking-tight">Shell</h2>
      <p class="max-w-[62ch] text-sm text-muted-foreground">
        The four destinations come from nav.ts. Today is the one you're on: a fill, a bar under its label and a heavier weight. Hover only tints, so it never passes for the current page. At 690 px of room or less the destinations take their own row.
      </p>
      <div class="rounded-[var(--radius)] border bg-surface px-3">
        <ShellBar current="today">
          {#snippet utilities()}
            <a href="/app/search" aria-label="Search" class="grid size-11 place-items-center rounded-xl look-hover:bg-look-hover"><Search class="size-5" aria-hidden="true" /></a>
            <span class="grid size-11 place-items-center"><span class="grid size-9 place-items-center rounded-full bg-look-attention-tint font-semibold text-look-attention-ink" aria-label="Signed in as Alex">A</span></span>
          {/snippet}
        </ShellBar>
      </div>
      <div class="grid gap-3 @min-[42rem]:grid-cols-2">
        <div data-force="hover" class="rounded-[var(--radius)] border bg-surface px-3">
          <p class="{caption} pt-3">Every other destination hovered</p>
          <ShellBar current="today" />
        </div>
        <div class="rounded-[var(--radius)] border bg-surface px-3 @min-[42rem]:max-w-[24rem]">
          <p class="{caption} pt-3">Narrow: its own row</p>
          <ShellBar current="library" />
        </div>
      </div>
    </section>

    <section aria-labelledby="nl-greeting" class="grid gap-4">
      <h2 id="nl-greeting" class="text-heading font-semibold tracking-tight">Mark and the morning</h2>
      <div class="flex flex-wrap items-end gap-4">
        {#each [24, 36, 48, 72] as size (size)}
          <div class="grid justify-items-center gap-1"><Mark {size} /><span class={caption}>{size}px</span></div>
        {/each}
        <p class="max-w-[44ch] text-sm text-muted-foreground">The dog is Dom's mark only, never you or a contact. It's decorative; the words beside it say who it is.</p>
      </div>
      {#each ["Alex", "Alexandria-Maximiliana Featherstonehaugh-Wolstenholme"] as name (name)}
        <div class="@container relative isolate flex min-h-[13rem] items-center overflow-hidden rounded-[1.25rem] bg-look-sky @max-[690px]:min-h-[15rem] @max-[690px]:items-start">
          <Morning class="absolute right-0 bottom-0 -z-10 h-full w-[min(100%,36rem)] dark:opacity-80 @max-[690px]:h-[8.5rem] @max-[690px]:w-full @max-[690px]:[mask-image:linear-gradient(transparent,#000_40%)] @max-[18rem]:hidden" />
          <!-- An opaque start: wherever a long name reaches, the art sits behind the sky, never behind the words. -->
          <div class="absolute inset-0 -z-10 bg-[linear-gradient(90deg,var(--sky)_46%,transparent_64%)] @max-[690px]:hidden" aria-hidden="true"></div>
          <div class="max-w-[min(100%,34rem)] p-8 @min-[691px]:max-w-[48%] @max-[690px]:p-5 @max-[690px]:pb-[8rem]">
            <p class="text-caption font-semibold tracking-[0.14em] uppercase">Sunday, 6 December</p>
            <p class="mt-3 mb-4 font-serif text-[clamp(1.75rem,5cqi,3.25rem)] leading-[1.08] tracking-[-0.04em] [overflow-wrap:anywhere]">
              Good morning, {name}<span class="text-look-attention">.</span>
            </p>
            <p class="flex flex-wrap items-center gap-x-2 gap-y-1 text-sm">
              <span class="size-2 rounded-full bg-status-done ring-4 ring-status-done/20" aria-hidden="true"></span>Dom is up and about<span aria-hidden="true">·</span>Classic vibe
            </p>
          </div>
        </div>
      {/each}
    </section>

    <section aria-labelledby="nl-sections" class="grid gap-4">
      <h2 id="nl-sections" class="text-heading font-semibold tracking-tight">Sections</h2>
      <p class="max-w-[62ch] text-sm text-muted-foreground">Links to each section's own address. Follow one and the address changes; reload and it's still selected. When the labels don't fit, the row scrolls to keep the current one in view and a named menu lists them all.</p>
      <SectionTabs label="Today sections" current={section === "today" || sections.some((item) => item.value === section) ? section : "today"} items={sections} />
      <div class="max-w-[22rem]">
        <p class="{caption} mb-2">Long labels in a narrow space</p>
        <SectionTabs label="Library sections" current={longSections.some((item) => item.value === section) ? section : "briefs"} items={longSections} />
      </div>
      <div class="grid gap-3 @min-[34rem]:grid-cols-2 @min-[56rem]:grid-cols-3">
        {#each sectionStates as state (state.name)}
          <div data-force={state.force} class="rounded-2xl border bg-surface p-3 pb-0">
            <p class="{caption} mb-1">{state.name}</p>
            <SectionTabs label={`${state.name} example`} current={state.current ? "agenda" : "today"} items={[sections[1]]} />
          </div>
        {/each}
        <div class="rounded-2xl border bg-surface p-3">
          <p class="{caption} mb-1">Disabled</p>
          <p class="text-sm text-muted-foreground">None: a section Dom can't offer is hidden (nav.ts <code>shown</code>), never a dead link.</p>
        </div>
      </div>
    </section>

    <section aria-labelledby="nl-panels" class="grid gap-4">
      <h2 id="nl-panels" class="text-heading font-semibold tracking-tight">Panels and rows</h2>
      <div class="grid gap-[1.125rem] @min-[901px]:grid-cols-[1.15fr_1fr] @max-[900px]:gap-3">
        <Panel id="nl-waiting" title="Waiting for you" count={waiting.length} action={{ label: "See the queue", href: "/app/waiting" }}>
          <ul class="divide-y">
            {#each waiting as item (item.ref)}
              <li><Row {item} onopen={() => inspect({ request: requests.find((request) => request.id === item.ref)!, variant: "dialog" })} /></li>
            {/each}
          </ul>
        </Panel>
        <Panel id="nl-coming" title="Later today" action={{ label: "All reminders", href: "/app/work/reminders" }}>
          <ul class="divide-y">
            {#each upcoming as item (item.ref)}
              <li><Row {item} /></li>
            {/each}
          </ul>
        </Panel>
      </div>

      <h3 class="mt-2 text-title font-semibold">States</h3>
      <div class="grid gap-3 @min-[42rem]:grid-cols-2 @min-[64rem]:grid-cols-3">
        <Panel id="nl-loading" title="Loading" state={{ kind: "loading" }} />
        <Panel id="nl-empty" title="Empty" count={0} state={{ kind: "empty", title: "Nothing waits for you", detail: "When Dom asks before acting, it shows here." }} />
        <Panel id="nl-stale" title="Stale" count={1} state={{ kind: "stale", asOf: "09:12", detail: "Approvals wait for a fresh read." }}>
          <ul class="divide-y"><li><Row item={waiting[0]} disabled /></li></ul>
        </Panel>
        <Panel id="nl-error" title="Error" state={{ kind: "error", title: "Couldn't load the queue", detail: "The server answered 503: Dom is restarting.", retry: () => toast.show("ok", "Tried again (a demo: nothing was read)") }} />
        <Panel id="nl-denied" title="Permission denied" state={{ kind: "denied", title: "Not yours to see", detail: "Only the owner can see what waits in other chats." }} />
        <Panel id="nl-long" title="A panel whose title is very long and has to wrap onto a second line" count={148} action={{ label: "See all", href: "/app/waiting" }}>
          <ul class="divide-y"><li><Row item={long} /></li></ul>
        </Panel>
      </div>

      <h3 class="mt-2 text-title font-semibold">Row states</h3>
      <div class="grid gap-3 @min-[42rem]:grid-cols-2 @min-[64rem]:grid-cols-3">
        {#each rowStates as state (state.name)}
          <div data-force={state.force} class="@container rounded-2xl border bg-surface px-5 pt-3 pb-2">
            <p class={caption}>{state.name}</p>
            <Row item={waiting[1]} selected={state.selected} disabled={state.disabled} />
          </div>
        {/each}
      </div>

      <h3 class="mt-2 text-title font-semibold">A side list: chat rooms</h3>
      <p class="max-w-[62ch] text-sm text-muted-foreground">The room you're in carries an edge bar, a stronger fill and its title in the accent ink, so it reads in the dark theme too, not just as a faint surface change.</p>
      <ul class="grid max-w-[17rem] gap-1 rounded-[var(--radius)] border bg-[color-mix(in_oklab,var(--raised)_55%,var(--surface))] p-2.5">
        {#each rooms as item (item.ref)}
          <li><Row {item} variant="item" selected={item.ref === room} onopen={() => (room = item.ref)} /></li>
        {/each}
        <li data-force="hover"><Row item={{ ref: "g-3", title: "Hovered room", context: "3 members", icon: Users, tone: "access" }} variant="item" /></li>
      </ul>
    </section>

    <section aria-labelledby="nl-shelves" class="grid gap-4">
      <h2 id="nl-shelves" class="text-heading font-semibold tracking-tight">Shelves</h2>
      <p class="max-w-[62ch] text-sm text-muted-foreground">Selected is an inset border in the shelf's own ink plus a check, clear of the spine. Focus is the blue ring outside.</p>
      <div class="grid grid-cols-3 gap-3.5 @max-[690px]:gap-2">
        <Shelf icon={NotebookPen} title="All notes" short="All" detail="12 saved" pressed={shelf === "all"} onclick={() => (shelf = "all")} />
        <Shelf icon={Lock} title="Your DM" short="DM" detail="5 saved" tone="attention" pressed={shelf === "dm"} onclick={() => (shelf = "dm")} />
        <Shelf icon={Users} title="Groups" detail="7 saved" tone="access" pressed={shelf === "groups"} onclick={() => (shelf = "groups")} />
      </div>
      <div class="grid grid-cols-2 gap-3.5 @min-[42rem]:grid-cols-4">
        <div data-force="hover"><p class="{caption} mb-1">Hover</p><Shelf icon={Users} title="Groups" detail="7 saved" tone="access" /></div>
        <div data-force="pressed"><p class="{caption} mb-1">Pressed</p><Shelf icon={Users} title="Groups" detail="7 saved" tone="access" /></div>
        <div data-force="focus"><p class="{caption} mb-1">Focus</p><Shelf icon={Users} title="Groups" detail="7 saved" tone="access" /></div>
        <div data-force="focus"><p class="{caption} mb-1">Selected and focus</p><Shelf icon={Lock} title="Your DM" detail="5 saved" tone="attention" pressed /></div>
      </div>
    </section>

    <section aria-labelledby="nl-days" class="grid gap-4">
      <h2 id="nl-days" class="text-heading font-semibold tracking-tight">Day bars</h2>
      <p class="max-w-[62ch] text-sm text-muted-foreground">The picked day keeps its fill, bold label and dot while another is looked at; the readout names both.</p>
      <!-- Side by side only with 48rem of room: two cards of seven 44 px bars, their padding and the gap need 748 px. -->
      <div class="grid gap-4 @min-[48rem]:grid-cols-2">
        <div class="rounded-[var(--radius)] border bg-surface p-4"><DayBars label="Spend this week" {days} bind:selected={day} /></div>
        <div class="rounded-[var(--radius)] border bg-surface p-4">
          <p class="{caption} mb-1">Inspecting Monday while Wednesday stays selected</p>
          <!-- A still picture of the state: inert, so a pointer or a tab can't change what it shows. -->
          <div inert><DayBars label="Spend this week, inspecting" {days} selected="2026-12-09" inspecting="2026-12-07" /></div>
        </div>
      </div>
    </section>

    <section aria-labelledby="nl-inspect" class="grid gap-4">
      <h2 id="nl-inspect" class="text-heading font-semibold tracking-tight">Inspect, confirm and notify</h2>
      <p class="max-w-[62ch] text-sm text-muted-foreground">Inspect opens as a dialog or a sheet. Escape or Close puts focus back on the button that opened it, and closing never decides. Every action here is a demo: nothing is sent.</p>
      <div class="flex flex-wrap gap-2">
        <Button variant="outline" class="min-h-11" onclick={() => inspect({ request: requests[0], variant: "dialog" })}>Open a request</Button>
        <Button variant="outline" class="min-h-11" onclick={() => inspect({ request: change, variant: "sheet" })}>Open a change in a sheet</Button>
        <Button variant="outline" class="min-h-11" onclick={() => inspect({ request: scheduled, variant: "dialog" })}>A scheduled send</Button>
        <Button variant="outline" class="min-h-11" onclick={() => inspect({ request: requests[0], variant: "dialog", status: "stale" })}>Out of date</Button>
        <Button variant="outline" class="min-h-11" onclick={() => inspect({ request: scheduled, variant: "dialog", status: "stale" })}>Scheduled, out of date</Button>
        <Button variant="outline" class="min-h-11" onclick={() => inspect(deniedWithAll(hidden))}>Not yours to see</Button>
        <Button variant="outline" class="min-h-11" onclick={() => inspect(deniedWithAll(hiddenNoOrigin))}>Not yours, no origin</Button>
        <Button variant="outline" class="min-h-11" onclick={() => inspect({ request: hidden, variant: "dialog", revocable: true })}>Access lost while open</Button>
        <Button variant="outline" class="min-h-11" onclick={() => inspect({ request: requests[0], variant: "dialog", status: "loading" })}>Still loading</Button>
        <Button variant="outline" class="min-h-11" onclick={() => inspect({ request: requests[0], variant: "dialog", long: true })}>Very long content</Button>
        <AlertDialog.Root>
          <AlertDialog.Trigger>
            {#snippet child({ props })}
              <Button {...props} variant="destructive" class="min-h-11">Forget a note…</Button>
            {/snippet}
          </AlertDialog.Trigger>
          <AlertDialog.Content>
            <AlertDialog.Header>
              <AlertDialog.Title>Forget "Alex's tea order"?</AlertDialog.Title>
              <AlertDialog.Description>Dom deletes it and stops using it in every chat. This can't be undone.</AlertDialog.Description>
            </AlertDialog.Header>
            <AlertDialog.Footer>
              <AlertDialog.Cancel variant="outline" class="min-h-11">Keep it</AlertDialog.Cancel>
              <AlertDialog.Action variant="destructive-solid" class="min-h-11" onclick={() => toast.show("ok", "Forgotten (a demo: nothing changed)")}>Forget</AlertDialog.Action>
            </AlertDialog.Footer>
          </AlertDialog.Content>
        </AlertDialog.Root>
        <Button variant="secondary" class="min-h-11" onclick={() => toast.show("ok", "Saved (a demo: nothing changed)")}>Show a notification</Button>
        <Button variant="secondary" class="min-h-11" onclick={() => toast.show("error", "Couldn't save: the server refused it (a demo)")}>Show an error</Button>
      </div>
    </section>

    <section aria-labelledby="nl-tokens" class="grid gap-4">
      <h2 id="nl-tokens" class="text-heading font-semibold tracking-tight">Tokens and type</h2>
      <ul class="grid grid-cols-2 gap-3 @min-[42rem]:grid-cols-3 @min-[64rem]:grid-cols-5">
        {#each swatches as [name, swatch, role] (name)}
          <li class="flex items-center gap-3">
            <span class="size-10 shrink-0 rounded-xl border {swatch}" aria-hidden="true"></span>
            <span class="min-w-0 text-sm"><span class="block font-medium">{name}</span><span class="block text-caption text-muted-foreground">{role}</span></span>
          </li>
        {/each}
      </ul>
      <div class="grid gap-2 rounded-[var(--radius)] border bg-surface p-5">
        <p class="font-serif text-[2rem] leading-tight tracking-[-0.03em]">Good evening, Sam.</p>
        <blockquote class="max-w-[40ch] rounded-2xl bg-raised p-4 font-serif text-[1.25rem] leading-snug">"See you at the park at eleven."</blockquote>
        <p class="text-body">Geist for everything you act on: controls, labels, body text and <span class="tabular-nums">09:30 · $1.18 · #4021</span>. The serif is only for greetings and quoted words.</p>
        <p class="text-meta text-muted-foreground">Theme: {theme.value}. Switch it from the app's own toggle to see the other.</p>
      </div>
    </section>

    {#if opened}
      {@const request = opened.request}
      <Inspect
        bind:open={inspectOpen}
        variant={opened.variant}
        status={opened.status}
        {result}
        kind={request.label}
        title={opened.long ? long.title : request.title}
        origin={request.origin}
        quote={opened.long ? longQuote : request.quote}
        effect={request.effect}
        children={request.lines || opened.revocable ? requestBody : undefined}
      >
        {#snippet actions({ blocked })}
          {#if request.decide}
            {@const decide = request.decide}
            <!-- Out of date: nothing can be decided until a fresh read, and a held request never turns into a cancel. -->
            <Button variant="outline" class="min-h-11" disabled={blocked} onclick={() => (result = { tone: "refused", text: decide.rejected })}>{decide.reject}</Button>
            <Button class="min-h-11" disabled={blocked} onclick={() => (result = { tone: "ok", text: decide.approved })}>{decide.approve}</Button>
          {:else if request.cancel}
            {@const asked = request.cancel}
            <!-- Asking to cancel a scheduled send stays possible when out of date: it can only stop a send. -->
            <Button variant="outline" class="min-h-11" onclick={() => (result = { tone: "unknown", text: asked })}>Request cancellation</Button>
          {/if}
        {/snippet}
      </Inspect>
    {/if}
  </LookScope>
{/if}
