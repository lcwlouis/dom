<script lang="ts">
  import PageAction from "$lib/components/kit/PageAction.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Radio from "@lucide/svelte/icons/radio";
  import EyeOff from "@lucide/svelte/icons/eye-off";
  import MessageSquare from "@lucide/svelte/icons/message-square";
  import TriangleAlert from "@lucide/svelte/icons/triangle-alert";
  import Trash from "@lucide/svelte/icons/trash-2";
  import { onMount } from "svelte";
  import { ApiError, getJSON, send, type CarriedData, type CarriedHeard, type CarriedStatus } from "$lib/api";
  import { ENDING, owner, plural } from "$lib/components/activities/pac";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import RowMenu from "$lib/components/kit/RowMenu.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import type { Destination, Tab } from "$lib/nav";
  import { shell } from "$lib/shell.svelte";
  import { toast } from "$lib/toast.svelte";
  import { cn } from "$lib/utils";

  // Settings → Carried history (PAC §6.7, §12.1): for the owner alone, every status a chat heard, which chat heard
  // which sentence, from when until when, and how it ended. Dom's replies under each are counted and linked, never
  // shown. Withdraw hides those replies everywhere, that chat's search included; Delete only drops the record.
  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const WITHDRAW = "Dom's replies from then will be hidden everywhere, that chat's search included. This can't be undone.";
  const DELETE = "Deleting the record doesn't hide Dom's replies from then. Withdraw first if you want them hidden.";
  const DAY = 86_400_000;

  function defaultFrom(timeZone = "UTC") {
    const now = Date.now();
    try {
      const today = new Intl.DateTimeFormat("sv-SE", { timeZone, year: "numeric", month: "2-digit", day: "2-digit" }).format(now);
      return new Date(Date.parse(today) - 30 * DAY).toISOString().slice(0, 10);
    } catch {
      return new Date(now - 30 * DAY).toISOString().slice(0, 10);
    }
  }
  let chat = $state("");
  let ended = $state<"any" | "live" | "ended" | "withdrawn">("any");
  let from = $state(defaultFrom());
  let to = $state("");
  let data = $state<CarriedData | null>(null);
  let failed = $state("");
  let busy = $state(false);
  let loading = $state(false);
  let loadingMore = $state(false);
  let requestTicket = 0;
  let fromTouched = false;
  let defaultZone = "UTC";
  let shownQuery = $state("");
  let older = $state<30 | 90 | 365>(90);
  type Ask =
    | { kind: "withdraw-row"; status: CarriedStatus; row: CarriedHeard }
    | { kind: "withdraw-status"; status: CarriedStatus }
    | { kind: "delete-status"; status: CarriedStatus }
    | { kind: "delete-older" }
    | { kind: "delete-all" };
  let asking = $state<Ask | null>(null);

  function query(cursor?: number | null): string {
    const params = new URLSearchParams({ ended });
    if (chat) params.set("chat_id", chat);
    if (from) params.set("start", from);
    if (to) params.set("end", to);
    if (cursor) params.set("cursor", String(cursor));
    return `/api/memory/carried?${params}`;
  }

  async function load() {
    const ticket = ++requestTicket;
    const requested = query();
    loading = true;
    loadingMore = false;
    failed = "";
    try {
      const answer = await getJSON<CarriedData>(requested);
      if (ticket !== requestTicket) return;
      // The first response supplies the owner's time zone. Leave any explicit From edit alone.
      if (!fromTouched && answer.tz && answer.tz !== defaultZone) {
        defaultZone = answer.tz;
        const ownerFrom = defaultFrom(defaultZone);
        if (ownerFrom !== from) {
          from = ownerFrom;
          void load();
          return;
        }
      }
      data = answer;
      shownQuery = requested;
      if (data.statuses.length) shell.carried = true;
    } catch (error) {
      if (ticket !== requestTicket) return;
      failed = error instanceof Error ? error.message : "Unknown error";
    } finally {
      if (ticket === requestTicket) loading = false;
    }
  }
  onMount(load);

  async function more() {
    if (!data?.next || loadingMore || loading || shownQuery !== query()) return;
    const ticket = ++requestTicket;
    loadingMore = true;
    const { next, statuses } = data;
    try {
      const page = await getJSON<CarriedData>(query(next));
      if (ticket !== requestTicket) return;
      data = { ...page, statuses: [...statuses, ...page.statuses] };
    } catch {
      if (ticket !== requestTicket) return;
      toast.show("error", "Couldn't load more. Try again.");
    } finally {
      if (ticket === requestTicket) loadingMore = false;
    }
  }

  async function post(path: string, body: object) {
    if (busy) return;
    busy = true;
    try {
      const answer = await send<{ ok: boolean; message: string }>(`/api/memory/carried/${path}`, body);
      toast.show(answer.ok ? "ok" : "error", answer.message);
    } catch (error) {
      if (!(error instanceof ApiError && error.status === 409)) return;
    } finally {
      busy = false;
    }
    await load();
  }

  function confirm(ask: Ask) {
    if (ask.kind === "withdraw-row") void post("withdraw", { heard_ids: [ask.row.id], event_id: ask.row.event_id });
    else if (ask.kind === "withdraw-status") void post("withdraw", { history_id: ask.status.id });
    else if (ask.kind === "delete-status") void post("delete", { history_ids: [ask.status.id] });
    else if (ask.kind === "delete-older") void post("delete", { older_than_days: older });
    else void post("delete", { all: true });
  }

  const tz = $derived(data?.tz || undefined);
  const fmt = (options: Intl.DateTimeFormatOptions) => (iso: string) =>
    new Intl.DateTimeFormat("en-GB", { ...options, timeZone: tz }).format(new Date(iso)).replace(",", "");
  const stamp = $derived(fmt({ weekday: "short", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }));
  const clock = $derived(fmt({ hour: "2-digit", minute: "2-digit" }));
  const dayOf = $derived(fmt({ year: "numeric", month: "2-digit", day: "2-digit" }));
  /** "Sat 21 Nov 14:00–16:00", or across days "Fri 20 Nov 19:00 – Sat 21 Nov 01:00", or "… – now". */
  function span(start: string, end: string | null): string {
    if (!end) return `${stamp(start)} – now`;
    return dayOf(start) === dayOf(end) ? `${stamp(start)}–${clock(end)}` : `${stamp(start)} – ${stamp(end)}`;
  }

  /** The status's own sentence: the specific one when the pick was specific, the cover, or the typed line. */
  function title(status: CarriedStatus): string {
    if (status.position === "availability") return status.heard[0]?.sentence ?? "Your availability";
    if (status.cover) return status.heard[0]?.sentence ?? "A cover";
    return `${owner(status.specific ?? status.general)}.`;
  }
  /** Every sentence chats heard, once each, as rendered for each part of the day the status covered. */
  const sentences = (status: CarriedStatus) => [...new Set(status.heard.map((row) => row.sentence))];
  const RENDERING: Record<CarriedHeard["rendering"], string> = { specific: "specific", general: "general", cover: "cover", typed: "typed" };
  const withdrawable = (status: CarriedStatus) => status.heard.some((row) => row.ended !== "withdrawn");

  function withdrawnWords(row: CarriedHeard): string {
    if (row.ended !== "withdrawn") return "";
    const how = row.withdrawn_how && row.withdrawn_how !== "Withdraw" ? `${row.withdrawn_how}, ` : "";
    return `withdrawn: ${how}${row.withdrawn_via ?? "from here"}`;
  }

  const askTitle = $derived.by(() => {
    if (!asking) return "";
    if (asking.kind === "withdraw-row") return `Withdraw what ${asking.row.title} heard?`;
    if (asking.kind === "withdraw-status") return asking.status.live ? "Clear and withdraw this status everywhere?" : "Withdraw what every chat heard?";
    if (asking.kind === "delete-status") return `Delete status #${asking.status.id} from the record?`;
    if (asking.kind === "delete-older") return `Delete every status that ended over ${older === 365 ? "a year" : `${older} days`} ago?`;
    return "Delete the whole Carried history?";
  });
</script>

{#snippet ending(code: string | null, label: string)}
  {@const meta = ENDING[code ?? "live"] ?? ENDING.live}
  <InfoGlyph label={`${label}: ${meta.words}`} icon={meta.icon} class={cn("size-5", code === "withdrawn" && "text-status-held", !code && "text-status-done")}>{meta.words}</InfoGlyph>
{/snippet}

<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb}>
  {#snippet aside()}
    <PageAction href="/app/memory/activities" icon={Radio} label="Activities" />
  {/snippet}
</PageHeader>
<PageTabs {destination} {tab} />

<form
  class="mb-5 grid gap-3 rounded-xl border bg-surface p-3 sm:grid-cols-2 lg:grid-cols-[minmax(0,1fr)_minmax(0,1fr)_auto_auto_auto] lg:items-end"
  aria-label="Filter the Carried history"
  onsubmit={(event) => {
    event.preventDefault();
    void load();
  }}
>
  <div class="grid gap-1.5">
    <Label for="carried-chat">Chat</Label>
    <NativeSelect id="carried-chat" bind:value={chat} onchange={load}>
      <option value="">Any chat</option>
      <option value="groups">Groups</option>
      <option value="friends">Friends</option>
      {#each data?.chats ?? [] as item (item.chat_id)}<option value={String(item.chat_id)}>{item.title}</option>{/each}
    </NativeSelect>
  </div>
  <div class="grid gap-1.5">
    <Label for="carried-ended">How it ended</Label>
    <NativeSelect id="carried-ended" bind:value={ended} onchange={load}>
      <option value="any">Any</option>
      <option value="live">Still live</option>
      <option value="ended">Ended</option>
      <option value="withdrawn">Withdrawn</option>
    </NativeSelect>
  </div>
  <div class="grid gap-1.5">
    <Label for="carried-from">From</Label>
    <Input id="carried-from" type="date" bind:value={from} oninput={() => (fromTouched = true)} onchange={load} class="sm:w-40" />
  </div>
  <div class="grid gap-1.5">
    <Label for="carried-to">Until</Label>
    <Input id="carried-to" type="date" bind:value={to} onchange={load} class="sm:w-40" />
  </div>
  <div class="flex items-end gap-2 sm:col-span-2 lg:col-span-1">
    <div class="grid flex-1 gap-1.5 lg:flex-none">
      <Label for="carried-older">Delete ended over</Label>
      <NativeSelect id="carried-older" bind:value={older} class="lg:w-32">
        <option value={30}>30 days ago</option>
        <option value={90}>90 days ago</option>
        <option value={365}>a year ago</option>
      </NativeSelect>
    </div>
    <Button type="button" variant="destructive" disabled={busy} onclick={() => (asking = { kind: "delete-older" })}>
      <Trash aria-hidden="true" /> Delete
    </Button>
    <RowMenu label="More ways to clear the record" disabled={busy}>
      <DropdownMenu.Item variant="destructive" onSelect={() => (asking = { kind: "delete-all" })}><Trash aria-hidden="true" /> Delete all</DropdownMenu.Item>
    </RowMenu>
  </div>
</form>

{#if failed}
  <StatusNote tone="error" title="Couldn't load the Carried history" detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="secondary" onclick={load}>Retry</Button>
  </StatusNote>
{:else if data === null || shownQuery !== query()}
  <Skeleton shape="rows" />
{:else}
  {#if data.mode === "shadow"}
    <p class="mb-4 text-sm text-muted-foreground">Shadow mode: no chat hears anything, so nothing is recorded.</p>
  {/if}
  {#if data.statuses.length === 0}
    <StatusNote title="Nothing yet" detail="Nothing yet: a status shows here once a chat you've turned on hears it." />
  {:else}
    <p class="mb-3 text-sm text-muted-foreground" role="status">
      {plural(data.statuses.length, "status", "statuses")}{data.next ? " so far, newest first" : ", newest first"}
    </p>
    <ol class="grid gap-4" aria-label="Statuses, newest first">
      {#each data.statuses as status (status.id)}
        {@const heard = sentences(status)}
        <li>
          <Card.Root role="group" aria-labelledby={`status-${status.id}`} class="gap-0">
            <Card.Header>
              <p class="kicker">{status.position === "availability" ? "Availability" : status.cover ? "Cover" : "Activity"} · #{status.id}</p>
              <h2 id={`status-${status.id}`} class="text-base leading-snug font-medium break-words">{title(status)}</h2>
              <Card.Action>
                {#if status.live}
                  <Badge variant="secondary">Live</Badge>
                {:else}
                  <Badge variant="outline" class={status.ended === "withdrawn" ? "border-status-held/50 text-status-held" : ""}>{status.ended_words}</Badge>
                {/if}
              </Card.Action>
              <div class="col-span-full grid gap-1">
                <p class="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-meta text-muted-foreground">
                  {#if status.source_msg}
                    <a href={`/app?message=${status.source_msg}`} class="text-signal-strong underline underline-offset-2 hover:decoration-2">from your DM, {stamp(status.started)}</a>
                    <span aria-hidden="true">·</span>
                  {/if}
                  <span>{span(status.started, status.ended_at)}</span>
                  {@render ending(status.live ? null : status.ended, `Status #${status.id}`)}
                </p>
                {#if status.position === "activity" && status.specific && status.general}
                  <p class="text-meta text-muted-foreground">Its general sentence: “{owner(status.general)}”</p>
                {/if}
                {#if heard.length > 1}
                  <p class="text-meta text-muted-foreground">Chats heard: {heard.map((text) => `“${text}”`).join(", ")}</p>
                {/if}
              </div>
            </Card.Header>
            <Card.Content class="mt-4 px-0">
              <ul class="divide-y border-t" aria-label={`Who heard status #${status.id}`}>
                {#each status.heard as row (row.id)}
                  {@const replies = (row.replies.searchable ?? 0) + (row.replies.hidden ?? 0)}
                  <li class="grid gap-x-4 gap-y-1.5 px-4 py-3 sm:grid-cols-[minmax(0,1fr)_auto] sm:items-center sm:px-6">
                    <div class="min-w-0">
                      <p class="flex flex-wrap items-center gap-x-2 gap-y-1">
                        <span class="font-medium">{row.title}</span>
                        <Badge variant="outline">{RENDERING[row.rendering]}</Badge>
                        {#if row.gated}
                          <InfoGlyph label={`${row.title} may not have heard it throughout`} icon={TriangleAlert} class="size-5 text-status-waiting">
                            May not have been heard throughout: a check was down, sharing was paused or the mode changed during it, which hides a line without ending it.
                          </InfoGlyph>
                        {/if}
                      </p>
                      <p class="text-sm break-words">{row.sentence}</p>
                      <p class="flex flex-wrap items-center gap-x-1.5 text-meta text-muted-foreground">
                        <span>{span(row.from, row.until)}</span>
                        {@render ending(row.until ? row.ended : null, row.title)}
                        <span class={row.ended === "withdrawn" ? "text-status-held" : ""}>{row.ended === "withdrawn" ? withdrawnWords(row) : row.until ? row.ended_words : "still live"}</span>
                      </p>
                    </div>
                    <div class="flex flex-wrap items-center gap-2 sm:justify-end">
                      {#if replies}
                        <a href={`/app?chat=${row.chat_id}`} class="inline-flex items-center gap-1 text-meta text-signal-strong underline underline-offset-2 hover:decoration-2">
                          <MessageSquare class="size-3.5" aria-hidden="true" />{plural(replies, "reply", "replies")} in {row.title}
                        </a>
                        {#if row.replies.hidden}
                          <Badge variant="outline" class="border-status-held/50 text-status-held"><EyeOff aria-hidden="true" /> hidden</Badge>
                        {:else}
                          <Badge variant="outline">searchable in {row.title}</Badge>
                        {/if}
                      {:else}
                        <span class="text-meta text-muted-foreground">No replies</span>
                      {/if}
                      {#if !status.live && row.ended !== "withdrawn"}
                        <Button size="xs" variant="destructive" disabled={busy} onclick={() => (asking = { kind: "withdraw-row", status, row })}>
                          Withdraw <span class="sr-only">what {row.title} heard in status #{status.id}</span>
                        </Button>
                      {/if}
                    </div>
                  </li>
                {/each}
              </ul>
            </Card.Content>
            <Card.Footer class="mt-auto flex-wrap gap-2">
              {#if withdrawable(status)}
                <Button size="sm" variant="destructive" disabled={busy} onclick={() => (asking = { kind: "withdraw-status", status })}>
                  {status.live ? "Clear and withdraw" : "Withdraw from every chat"}<span class="sr-only"> status #{status.id}</span>
                </Button>
              {/if}
              <Button size="sm" variant="outline" disabled={busy} onclick={() => (asking = { kind: "delete-status", status })}>
                <Trash aria-hidden="true" /> Delete record<span class="sr-only"> of status #{status.id}</span>
              </Button>
            </Card.Footer>
          </Card.Root>
        </li>
      {/each}
    </ol>
    {#if data.next}
      <div class="mt-4 flex justify-center"><Button variant="outline" disabled={loadingMore || loading} onclick={more}>Load more</Button></div>
    {/if}
  {/if}
{/if}

<Confirm
  bind:open={() => asking !== null, (value) => !value && (asking = null)}
  title={askTitle}
  description={asking?.kind === "withdraw-row" || asking?.kind === "withdraw-status"
    ? `${asking.kind === "withdraw-status" && asking.status.live ? "The line ends in every chat now. " : ""}${WITHDRAW}`
    : asking?.kind === "delete-all"
      ? `Every status goes from the record. ${DELETE}`
      : DELETE}
  keep="Keep it"
  action={asking?.kind?.startsWith("withdraw") ? "Withdraw" : asking?.kind === "delete-all" ? "Delete all" : "Delete"}
  onconfirm={() => asking && confirm(asking)}
/>
