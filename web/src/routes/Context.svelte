<script lang="ts">
  import MobileSetting from "$lib/components/settings/MobileSetting.svelte";
  import MessagesSquare from "@lucide/svelte/icons/messages-square";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import { onMount } from "svelte";
  import type { CachePoint, ChatContext, ContextData } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import SectionTabs from "$lib/components/kit/SectionTabs.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Progress } from "$lib/components/ui/progress";
  import * as Tabs from "$lib/components/ui/tabs";
  import type { Destination, Tab } from "$lib/nav";
  import { WorkPage } from "$lib/work.svelte";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const page = new WorkPage<ContextData>("/api/system/context");
  onMount(() => page.load());
  let section = $state("context");

  const count = (n: number) => n.toLocaleString("en-US");
  const when = (iso: string) =>
    new Date(iso).toLocaleString("en-GB", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
  // How long the window reaches back, in the two largest whole units.
  function span(first: string, last: string): string {
    const minutes = Math.max(0, Math.round((new Date(last).getTime() - new Date(first).getTime()) / 60000));
    const days = Math.floor(minutes / 1440);
    const hours = Math.floor((minutes % 1440) / 60);
    if (days) return `${days} d ${hours} h`;
    return hours ? `${hours} h ${minutes % 60} min` : `${minutes} min`;
  }
  // What the prefix did over the chat's recent turns, in words (the dot colour is never the only cue).
  function held(chat: ChatContext): { tone: "ok" | "moved" | "none"; text: string } {
    const { turns, moved_turns: moves } = chat.cache;
    if (!turns) return { tone: "none", text: "No turns yet" };
    if (!moves) return { tone: "ok", text: `Prefix held over ${turns} ${turns === 1 ? "turn" : "turns"}` };
    return { tone: "moved", text: `Prefix moved ${moves} ${moves === 1 ? "time" : "times"} in ${turns} turns` };
  }
  const bar = (point: CachePoint) => point.cached_percent ?? 0;
  const SLOTS = 30; // the server reads a chat's latest 30 turns: one fixed slot each, so a short history does not stretch
</script>

<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb} />
<PageTabs {destination} {tab} />

{#if page.data === null && page.failed}
  <StatusNote tone="error" title="Couldn't load the context" detail={`Dom's dashboard answered: ${page.failed}.`}>
    <Button variant="outline" onclick={() => page.load()}>Try again</Button>
  </StatusNote>
{:else if page.data === null}
  <Skeleton shape="panels" count={3} sections={2} />
{:else}
  {@const data = page.data}
  <Tabs.Root bind:value={section}>
    <SectionTabs
      items={[
        { value: "context", label: "Chat context" },
        { value: "capabilities", label: "Capabilities" },
      ]}
    />

    <Tabs.Content value="context" class="grid gap-5">
      <p class="flex items-center gap-1.5 text-sm text-muted-foreground">
        Window budget {count(data.budget.budget_tokens)} tokens, trimmed to {count(data.budget.keep_tokens)}
        <InfoGlyph label="About the window budget">
          A chat's window grows without sliding until its whole prompt reaches the budget, then one trim drops the oldest messages down to the keep size (and a chat past {count(data.budget.max_messages)} messages trims too). Between trims the prompt only grows at its end, so the provider's cache keeps hitting. The estimate uses current history and the last measured prompt overhead. Chat-wide events count in side threads too. Change both limits in the config file.
        </InfoGlyph>
      </p>
      {#if !data.chats.length}
        <StatusNote tone="empty" title="No approved chats yet" detail="A chat shows here once Dom is let in." />
      {/if}
      <div class="grid gap-4 xl:grid-cols-2">
        {#each data.chats as chat (chat.chat_id)}
          {@const state = held(chat)}
          {@const blocked = chat.windows.some(win => win.trim_blocked)}
          {@const peak = Math.max(0, ...chat.windows.map(win => win.next_tokens ?? win.tokens))}
          <MobileSetting title={chat.title} icon={MessagesSquare} warn={blocked || peak > data.budget.budget_tokens}
            summary={`${chat.windows.length > 1 ? "Largest window · " : ""}${peak.toLocaleString()} of ${data.budget.budget_tokens.toLocaleString()} tokens${blocked ? " · Waiting for memory" : ""}`}>
          <Card.Root aria-labelledby={`context-${chat.chat_id}`}>
            <Card.Header class="flex flex-row flex-wrap items-start justify-between gap-2">
              <Card.Title id={`context-${chat.chat_id}`} class="min-w-0 text-lg break-words">{chat.title}</Card.Title>
              {#if chat.scope !== "owner_dm"}
                <Badge variant="secondary">{data.capabilities.find((sheet) => sheet.scope === chat.scope)?.label}</Badge>
              {/if}
            </Card.Header>
            <Card.Content class="grid gap-5">
              <!-- The window against the budget: tokens as the model reported them, plus an estimate for new messages.
                   A forum chat has one per topic, each labelled with its topic. -->
              {#each chat.windows as win (win.thread_id ?? "chat")}
                {@const estimate = win.next_tokens ?? win.tokens}
                {@const budget = data.budget.budget_tokens}
                {@const name = win.label ? `${chat.title}, ${win.label}` : chat.title}
                <section aria-label={win.label ? `Window, ${win.label}` : "Window"} class="grid gap-2">
                  {#if win.label}<h3 class="font-semibold">{win.label}</h3>{/if}
                  {#if win.trim_blocked || estimate !== win.tokens || estimate >= budget}
                    <p class="text-meta text-muted-foreground">{win.trim_blocked ? "Stored context" : "Estimated next turn"}</p>
                  {/if}
                  <div class="flex items-baseline justify-between gap-3">
                    <p class="font-mono text-sm tabular-nums">{count(estimate)} <span class="text-muted-foreground">of {count(data.budget.budget_tokens)} tokens</span></p>
                    <p class="font-mono text-sm tabular-nums">{budget ? Math.round(1000 * estimate / budget) / 10 : 0}%</p>
                  </div>
                  <Progress value={Math.min(estimate, data.budget.budget_tokens)} max={data.budget.budget_tokens} aria-label={`${name}: window against the token budget`} />
                  {#if win.trim_blocked}
                    <p class="text-meta text-status-held">Trimming is waiting for memory to catch up with unread messages.</p>
                  {:else if estimate >= budget}
                    <p class="text-meta text-status-held">The estimate still reaches the budget after trimming.</p>
                  {/if}
                  {#if estimate !== win.tokens}
                    <p class="text-meta text-muted-foreground">{count(win.tokens)} tokens before trimming. Counts below describe stored history.</p>
                  {/if}
                  {#if win.thread_id != null && win.events && (win.trim_blocked || estimate !== win.tokens || estimate >= budget)}
                    <p class="text-meta text-muted-foreground">Chat-wide events also count here, even while this thread is idle.</p>
                  {/if}
                  <dl class="grid grid-cols-2 gap-x-4 gap-y-2 text-sm">
                    <div>
                      <dt class="text-meta text-muted-foreground">Messages</dt>
                      <dd class="font-mono tabular-nums">{count(win.messages)}{#if win.events}<span class="ml-1 text-muted-foreground">+ {count(win.events)} {win.events === 1 ? "event" : "events"}</span>{/if}</dd>
                    </div>
                    <div>
                      <dt class="text-meta text-muted-foreground">Reaches back</dt>
                      <dd class="font-mono tabular-nums">{win.first_at && win.last_at ? span(win.first_at, win.last_at) : "—"}</dd>
                    </div>
                    <div>
                      <dt class="text-meta text-muted-foreground">Oldest message</dt>
                      <dd class="font-mono tabular-nums">{win.first_at ? when(win.first_at) : "—"}</dd>
                    </div>
                    <div>
                      <dt class="flex items-center gap-1 text-meta text-muted-foreground">
                        Besides messages
                        <InfoGlyph label="About the fixed part">The system prompt, tools and notes: the part of the last real prompt that was not the window's messages. Trims so far: {win.trims}.</InfoGlyph>
                      </dt>
                      <dd class="font-mono tabular-nums">{count(win.fixed_tokens)} tokens</dd>
                    </div>
                  </dl>
                </section>
              {/each}

              {#if chat.active_context}
                {@const heard = chat.active_context.text.split("\n").filter((line) => line.startsWith("- ")).map((line) => line.slice(2))}
                <!-- What this turned-on chat hears about the owner (PAC §12): the per-turn tail, never the cached prefix. -->
                <section aria-label="Activity context" class="grid gap-2">
                  <div class="flex items-baseline justify-between gap-3">
                    <h3 class="flex items-center gap-1.5 font-semibold">
                      What it hears about you
                      <InfoGlyph label="About the activity context">
                        The &lt;active_context&gt; block this chat's next turn gets: the lines you approved for it, at the end of
                        the prompt with each turn, so it never moves the cached prefix. Read-only; change it under Settings → Activities.
                      </InfoGlyph>
                    </h3>
                    <span class="font-mono text-meta text-muted-foreground tabular-nums">{count(chat.active_context.chars)} characters</span>
                  </div>
                  {#if heard.length}
                    <ul class="grid gap-1 rounded-lg border bg-raised/40 px-3 py-2 text-sm">
                      {#each heard as line (line)}<li class="break-words">{line}</li>{/each}
                    </ul>
                  {/if}
                  <details class="group">
                    <summary class="cursor-pointer text-meta text-muted-foreground outline-none hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50">The whole block</summary>
                    <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
                    <pre tabindex="0" aria-label={`The whole activity context for ${chat.title}`} class="mt-2 max-h-64 outline-none focus-visible:ring-3 focus-visible:ring-ring/50 overflow-auto rounded-lg border bg-raised/40 p-3 font-mono text-[0.75rem] leading-relaxed break-words whitespace-pre-wrap">{chat.active_context.text}</pre>
                  </details>
                </section>
              {/if}

              <!-- What is loaded: the system message's parts, then the chat's notes. -->
              <section aria-label="Loaded" class="grid gap-3">
                <h3 class="flex items-center gap-1.5 font-semibold">
                  Loaded in the prompt
                  <InfoGlyph label="About the cached prefix">
                    The system message is the cached prefix. It holds byte for byte until an update, a settings change, the hourly memory refresh or a trim moves it. Characters, not tokens; the fingerprint is the one the Turn log keeps.
                  </InfoGlyph>
                </h3>
                <div class="overflow-x-auto">
                  <table class="w-full text-sm">
                    <caption class="sr-only">System message parts and notes, by size in characters</caption>
                    <tbody>
                      {#each chat.prefix.parts as part (part.name)}
                        <tr class="border-t first:border-t-0">
                          <th scope="row" class="py-1.5 pr-3 text-left font-normal">{part.name}</th>
                          <td class="py-1.5 text-right font-mono tabular-nums">{count(part.chars)}</td>
                        </tr>
                      {/each}
                      {#each chat.notes.files as file (file.name)}
                        <tr class="border-t">
                          <th scope="row" class="py-1.5 pr-3 text-left font-normal break-all text-muted-foreground">{file.name}</th>
                          <td class="py-1.5 text-right font-mono tabular-nums">{count(file.chars)}</td>
                        </tr>
                      {/each}
                    </tbody>
                  </table>
                </div>
                <p class="text-meta text-muted-foreground">
                  {#if chat.notes.captured_at}
                    Notes captured <time datetime={chat.notes.captured_at}>{when(chat.notes.captured_at)}</time>.
                  {:else}
                    Notes load with this chat's next turn.
                  {/if}
                  Prefix <span class="font-mono">{chat.prefix.hash.slice(0, 8)}</span>{chat.cache.turns ? (chat.prefix.matches_last_turn ? ", as on the last turn." : ", changed since the last turn.") : "."}
                </p>
              </section>

              <!-- How the prompt cache did over this chat's latest turns. -->
              <section aria-label="Prompt cache" class="grid gap-2">
                <h3 class="flex items-center gap-1.5 font-semibold">
                  Prompt cache
                  <InfoGlyph label="About the prompt cache">Each bar is a turn's first model call: how much of its prompt the provider had already cached. A marked bar is a turn whose system message or tools differ from the turn before, so the provider had to read the prompt again from there.</InfoGlyph>
                </h3>
                <p class="flex items-start gap-2 text-sm">
                  <span class={state.tone === "moved" ? "mt-1.5 size-2 shrink-0 rounded-full bg-status-held" : state.tone === "ok" ? "mt-1.5 size-2 shrink-0 rounded-full bg-status-done" : "mt-1.5 size-2 shrink-0 rounded-full bg-status-paused"} aria-hidden="true"></span>
                  {state.text}{chat.cache.cached_percent !== null ? `, ${chat.cache.cached_percent}% of the prompt cached` : ""}
                </p>
                {#if chat.cache.series.length}
                  <svg viewBox={`0 0 ${SLOTS * 8} 40`} preserveAspectRatio="none" class="h-14 w-full rounded-md bg-raised/40" role="img" aria-label={`Cached share of the prompt over ${chat.cache.series.length} turns`}>
                    {#each chat.cache.series as point, index (point.at)}
                      <g>
                        <title>{when(point.at)}: {point.cached_percent === null ? "cache not reported" : `${point.cached_percent}% cached`}{point.system_moved ? ", system message moved" : ""}{point.tools_moved ? ", tools moved" : ""}</title>
                        <rect x={index * 8 + 1} y={40 - (bar(point) * 38) / 100 - 1} width="6" height={Math.max(1, (bar(point) * 38) / 100)} class={point.system_moved || point.tools_moved ? "fill-amber" : "fill-signal"} />
                        <rect x={index * 8 + 1} y="38" width="6" height="2" class={point.system_moved || point.tools_moved ? "fill-amber" : "fill-line"} />
                      </g>
                    {/each}
                  </svg>
                  <details class="group">
                    <summary class="cursor-pointer text-meta text-muted-foreground outline-none hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50">Turn by turn</summary>
                    <div class="mt-2 max-h-64 overflow-auto rounded-lg border">
                      <table class="w-full min-w-[20rem] text-sm">
                        <thead class="sticky top-0 bg-surface">
                          <tr class="text-left text-meta text-muted-foreground">
                            <th scope="col" class="py-1.5 pr-2 pl-3 font-medium">When</th>
                            <th scope="col" class="px-2 py-1.5 text-right font-medium">Prompt</th>
                            <th scope="col" class="px-2 py-1.5 text-right font-medium">Cached</th>
                            <th scope="col" class="py-1.5 pr-3 pl-2 font-medium">Prefix</th>
                          </tr>
                        </thead>
                        <tbody>
                          {#each [...chat.cache.series].reverse() as point (point.at)}
                            <tr class="border-t">
                              <td class="py-1.5 pr-2 pl-3 font-mono text-meta whitespace-nowrap text-muted-foreground tabular-nums"><time datetime={point.at}>{when(point.at)}</time></td>
                              <td class="px-2 py-1.5 text-right font-mono tabular-nums">{point.input_tokens === null ? "—" : count(point.input_tokens)}</td>
                              <td class="px-2 py-1.5 text-right font-mono tabular-nums">{point.cached_percent === null ? "—" : `${point.cached_percent}%`}</td>
                              <td class="py-1.5 pr-3 pl-2">{point.system_moved ? "System moved" : point.tools_moved ? "Tools moved" : "Held"}</td>
                            </tr>
                          {/each}
                        </tbody>
                      </table>
                    </div>
                  </details>
                {/if}
              </section>
            </Card.Content>
          </Card.Root>
          </MobileSetting>
        {/each}
      </div>
    </Tabs.Content>

    <Tabs.Content value="capabilities" class="grid gap-5">
      <p class="flex items-center gap-1.5 text-sm text-muted-foreground">
        What Dom is told he can do
        <InfoGlyph label="About the capability sheet">
          Dom's code writes this from his version and settings; nobody in a chat can change it. It ends the cached system message, so the cache moves once when an update or a setting changes it. What moves during the day (a desktop's state, a timed guest session) is sent with each turn instead. Read-only.
        </InfoGlyph>
      </p>
      <div class="grid gap-4 xl:grid-cols-2">
        {#each data.capabilities as sheet (sheet.scope)}
          <Card.Root class={sheet.scope === "owner_dm" ? "xl:col-span-2" : ""}>
            <Card.Header class="flex flex-row flex-wrap items-center justify-between gap-2">
              <Card.Title class="text-lg">{sheet.label}</Card.Title>
              <span class="font-mono text-meta text-muted-foreground">{count(sheet.chars)} characters</span>
            </Card.Header>
            <Card.Content>
              <!-- svelte-ignore a11y_no_noninteractive_tabindex -->
              <div role="region" tabindex="0" aria-label={`Capability sheet for ${sheet.label}`} class="overflow-auto rounded-lg border bg-raised/40 outline-none lg:max-h-[32rem] focus-visible:ring-3 focus-visible:ring-ring/50">
                <pre class="p-3 font-mono text-[0.8rem] break-words whitespace-pre-wrap">{sheet.text}</pre>
              </div>
            </Card.Content>
          </Card.Root>
        {/each}
      </div>
    </Tabs.Content>
  </Tabs.Root>
{/if}
