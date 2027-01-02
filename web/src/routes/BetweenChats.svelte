<script lang="ts">
  import { look } from "$lib/look.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import ArrowLeftRight from "@lucide/svelte/icons/arrow-left-right";
  import { onMount } from "svelte";
  import { getJSON, type BetweenChatsData, type BetweenItem, type BetweenPage, type StartedMessage } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Switch } from "$lib/components/ui/switch";
  import type { Destination, Tab } from "$lib/nav";
  import { WorkPage } from "$lib/work.svelte";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const page = new WorkPage<BetweenChatsData>("/api/between-chats");
  onMount(() => page.load());

  // Older pages are fetched on demand and kept beside the newest page; any write answers with a fresh newest page.
  let older = $state<BetweenPage>({ items: [], next_before: null });
  let loadingOlder = $state(false);
  let generation = 0; // bumped when a write resets the older pages, so a page still on its way is not added after it
  const rows = $derived([...(page.data?.items ?? []), ...older.items]);
  const nextBefore = $derived(older.items.length > 0 ? older.next_before : (page.data?.next_before ?? null));
  const showOlder = async () => {
    if (nextBefore === null || loadingOlder) return;
    loadingOlder = true;
    const mine = generation;
    try {
      const more = await getJSON<BetweenPage>(`/api/between-chats/older?before=${nextBefore}`);
      if (mine === generation) older = { items: [...older.items, ...more.items], next_before: more.next_before };
    } catch {
      // the next tap tries again
    } finally {
      loadingOlder = false;
    }
  };
  const write = async (path: string, body: object) => {
    const done = await page.write(path, body);
    if (done) {
      generation += 1;
      older = { items: [], next_before: null };
    }
    return done;
  };
  const MODES: Record<string, string> = {
    off: "Pings are off: only the short alert when someone mentions you.",
    shadow: "Pings are in shadow: you get today's short alert, and this page shows what Dom would have done.",
    on: "Pings are on.",
  };
  const FOLLOW_UPS: Record<string, string> = {
    off: "Follow-ups are off.",
    shadow: "Follow-ups are in shadow: Dom only shows here what he would have checked back on.",
    on: "Follow-ups are on.",
  };
  const PASS_ON: Record<string, string> = {
    off: "Passing news on is off.",
    shadow: "Passing news on is in shadow: Dom only shows here what he would have put on a card for you.",
    on: "Passing news on is on: Dom asks you on a card before anything goes.",
  };
  const tone = (row: BetweenItem) =>
    row.shadow ? "outline" : row.state === "dropped" || row.state === "expired" ? "destructive" : row.state === "done" ? "secondary" : "default";
  // Where it came from and went, once: "In your DM" when it stays in the chat it came from.
  const place = (row: BetweenItem) => {
    const from = row.source_scope === "owner_dm" ? "your DM" : `"${row.source}" (${row.source_scope === "group" ? "group" : "DM"})`;
    const to = row.target && row.target !== "the same chat" && !(row.source_scope === "owner_dm" && row.target === "Your DM") ? row.target : "";
    return to ? `From ${from} to ${to}` : `In ${from}`;
  };
  const chats = $derived(page.data?.chats ?? []);
  const rules = $derived(page.data?.rules ?? []);
  const started = $derived(page.data?.started ?? []);
  const quiet = $derived(page.data?.quiet ?? []);
  const STARTED: Record<StartedMessage["kind"], string> = {
    opener: "Texted first",
    checkin: "Checked in on a goal",
    follow_up: "Checked back",
  };
</script>

<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb} />
<PageTabs {destination} {tab} />

{#if page.data === null && page.failed}
  <StatusNote tone="error" title="Couldn't load the log" detail={`Dom's dashboard answered: ${page.failed}.`}>
    <Button variant="outline" onclick={() => page.load()}>Try again</Button>
  </StatusNote>
{:else if page.data === null}
  <Skeleton shape="panels" count={3} />
{:else}
  <p class="mb-3 text-sm text-muted-foreground" role="status">
    {MODES[page.data.pings] ?? ""} {FOLLOW_UPS[page.data.follow_ups] ?? ""} {PASS_ON[page.data.pass_on] ?? ""} Change them in
    <a href="/app/system?section=permissions" class="text-signal-strong underline underline-offset-2 hover:decoration-2">Settings → {look.on ? "Permissions" : "What Dom may do"}</a>.
  </p>
  {#if rules.length > 0}
    <section class="mb-4" aria-labelledby="between-rules">
      <h2 id="between-rules" class="mb-2 text-sm font-medium">What you told Dom</h2>
      <ul class="grid gap-2">
        {#each rules as rule (rule.id)}
          <li class="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-sm">
            <span class="min-w-0 break-words">#{rule.id}: {rule.text} <span class="font-mono text-muted-foreground">{rule.at}</span></span>
            <Button
              variant="outline"
              size="sm"
              disabled={page.busy}
              onclick={() => write("/api/between-chats/rule/remove", { id: rule.id })}
            >
              Remove
            </Button>
          </li>
        {/each}
      </ul>
    </section>
  {/if}
  {#if quiet.length > 0}
    <section class="mb-4" aria-labelledby="between-quiet">
      <h2 id="between-quiet" class="text-sm font-medium">Asked to be quiet</h2>
      <p class="mb-2 text-sm text-muted-foreground">
        Dom starts no conversation in these chats for now. He still answers there, and reminders, goal check-ins and follow-ups go as before.
      </p>
      <ul class="grid gap-2">
        {#each quiet as pause (pause.chat_id)}
          <li class="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-sm">
            <div class="min-w-0 flex-1 basis-60">
              <p class="break-words">{pause.chat} <span class="text-muted-foreground">until <span class="font-mono">{pause.until}</span></span></p>
              {#if pause.asked}
                <p class="mt-1 break-words text-muted-foreground">Said: “{pause.asked}”</p>
              {/if}
            </div>
            <Button
              variant="outline"
              size="sm"
              disabled={page.busy}
              aria-label={`Let him text first in ${pause.chat} again`}
              onclick={() => write("/api/between-chats/quiet/lift", { chat_id: pause.chat_id })}
            >
              Let him text first again
            </Button>
          </li>
        {/each}
      </ul>
    </section>
  {/if}
  {#if started.length > 0}
    <section class="mb-4" aria-labelledby="between-started">
      <h2 id="between-started" class="text-sm font-medium">Messages Dom started</h2>
      <p class="mb-2 text-sm text-muted-foreground">
        <b class="font-medium">Not this</b> keeps him from starting on that topic in that chat again. Telling him to drop it in the chat does the same, whoever says it. He keeps to the last 30 you turned down there, and still talks about one if someone brings it up. Only you see this.
      </p>
      <ul class="grid gap-2">
        {#each started as message (message.id)}
          <li class="flex flex-wrap items-center justify-between gap-2 rounded-lg border px-3 py-2 text-sm">
            <div class="min-w-0 flex-1 basis-60">
              <p class="break-words">{message.text}</p>
              <p class="mt-1 break-words text-muted-foreground">
                {STARTED[message.kind]} in {message.chat} <span class="font-mono">{message.at}</span>
              </p>
              {#if message.asked}
                <p class="mt-1 break-words text-muted-foreground">Asked to drop it: “{message.asked}”</p>
              {/if}
            </div>
            <div class="flex gap-2" role="group" aria-label={`What you thought of: ${message.text.slice(0, 80)}`}>
              {#each [["good", "Good"], ["not_this", "Not this"]] as const as [verdict, label] (verdict)}
                <Button
                  variant={message.verdict === verdict ? "default" : "outline"}
                  size="sm"
                  aria-pressed={message.verdict === verdict}
                  disabled={page.busy}
                  onclick={() => write("/api/between-chats/started", { id: message.id, verdict: message.verdict === verdict ? null : verdict })}
                >
                  {label}
                </Button>
              {/each}
            </div>
          </li>
        {/each}
      </ul>
    </section>
  {/if}
  {#if chats.length > 0}
    <section class="mb-4" aria-labelledby="between-chats-switches">
      <h2 id="between-chats-switches" class="mb-2 text-sm font-medium">What may be passed on</h2>
      <ul class="grid gap-2">
        {#each chats as chat (chat.chat_id)}
          <li class="flex items-center gap-2 rounded-lg border px-3 py-2 text-sm">
            <Switch
              id={`pass-on-${chat.chat_id}`}
              checked={chat.pass_on}
              disabled={page.busy}
              onCheckedChange={(on) => write("/api/between-chats/pass-on", { chat_id: chat.chat_id, on })}
            />
            <label for={`pass-on-${chat.chat_id}`} class="min-w-0 break-words text-muted-foreground">
              Things said in "{chat.title}" may be passed on
            </label>
          </li>
        {/each}
      </ul>
    </section>
  {/if}
  {#if rows.length === 0}
    <StatusNote
      title="Nothing between chats yet"
      detail="When someone in a group or a friend's DM asks for you, Dom means to check back on something someone told him, or he hears news worth passing on, it shows up here with what he did about it."
    />
  {:else}
    <ul class="grid grid-cols-[minmax(0,1fr)] gap-3" aria-label="Between chats">
      {#each rows as row (row.id)}
        <li class="min-w-0">
          <Card.Root class={row.shadow ? "border-dashed" : ""}>
            <Card.Content class="flex flex-wrap items-start gap-x-4 gap-y-2">
              <span class="hidden size-9 shrink-0 place-items-center rounded-lg border bg-raised text-signal sm:grid" aria-hidden="true">
                <ArrowLeftRight class="size-4" />
              </span>
              <div class="min-w-0 flex-1">
                <p class="font-medium break-words">
                  {row.who && row.source_scope !== "owner_dm" ? `${row.who}: ` : ""}{row.what}
                </p>
                <p class="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-muted-foreground">
                  <span class="font-mono">{row.at}</span>
                  <span class="break-words">{place(row)}{row.due ? `, ${row.state === "done" ? "at" : "due"} ${row.due}` : ""}</span>
                  <Badge class="h-auto max-w-full whitespace-normal text-left [overflow-wrap:anywhere]" variant={tone(row)}>{row.state_label}{row.drop_reason ? `: ${row.drop_reason}` : ""}</Badge>
                </p>
                {#if row.why}
                  <p class="mt-1 text-sm break-words text-muted-foreground">Why: {row.why}</p>
                {/if}
                {#each row.deliveries.filter((delivery) => delivery.kind === "message") as answer (answer.id)}
                  <p class="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-muted-foreground">
                    <span class="break-words">
                      Your answer to "{answer.to}": {answer.unsent_at ? `unsent ${answer.unsent_at}` : answer.status}
                    </span>
                    {#if answer.may_unsend}
                      <Button
                        variant="outline"
                        size="sm"
                        disabled={page.busy}
                        onclick={() => write("/api/between-chats/unsend", { id: answer.id })}
                      >
                        Unsend
                      </Button>
                    {/if}
                  </p>
                {/each}
              </div>
            </Card.Content>
          </Card.Root>
        </li>
      {/each}
    </ul>
    {#if nextBefore !== null}
      <Button class="mt-3" variant="outline" disabled={loadingOlder} onclick={showOlder}>Show older</Button>
    {/if}
  {/if}
{/if}
