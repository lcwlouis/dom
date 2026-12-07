<script lang="ts">
  import ArrowLeftRight from "@lucide/svelte/icons/arrow-left-right";
  import { onMount } from "svelte";
  import type { BetweenChatsData, BetweenItem } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import type { Destination, Tab } from "$lib/nav";
  import { WorkPage } from "$lib/work.svelte";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const page = new WorkPage<BetweenChatsData>("/api/between-chats");
  onMount(() => page.load());

  const rows = $derived(page.data?.items ?? []);
  const MODES: Record<string, string> = {
    off: "Pings are off: only the short alert when someone mentions you.",
    shadow: "Pings are in shadow: you get today's short alert, and this page shows what Dom would have done.",
    on: "Pings are on.",
  };
  const tone = (row: BetweenItem) =>
    row.shadow ? "outline" : row.state === "dropped" || row.state === "expired" ? "destructive" : row.state === "done" ? "secondary" : "default";
  const scope = (row: BetweenItem) => (row.source_scope === "group" ? "group" : "DM");
</script>

<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb} />
<PageTabs {destination} {tab} />

{#if page.data === null && page.failed}
  <StatusNote tone="error" title="Couldn't load the log" detail={`Dom's dashboard answered: ${page.failed}.`}>
    <Button variant="outline" onclick={() => page.load()}>Try again</Button>
  </StatusNote>
{:else if page.data === null}
  <div class="h-40 animate-pulse rounded-xl border bg-surface" aria-hidden="true"></div>
{:else}
  <p class="mb-3 text-sm text-muted-foreground" role="status">{MODES[page.data.pings] ?? ""}</p>
  {#if rows.length === 0}
    <StatusNote
      title="Nothing between chats yet"
      detail="When someone in a group or a friend's DM asks for you, it shows up here with what Dom did about it."
    />
  {:else}
    <ul class="grid gap-3" aria-label="Between chats">
      {#each rows as row (row.id)}
        <li>
          <Card.Root class={row.shadow ? "border-dashed" : ""}>
            <Card.Content class="flex flex-wrap items-start gap-x-4 gap-y-2">
              <span class="hidden size-9 shrink-0 place-items-center rounded-lg border bg-raised text-signal sm:grid" aria-hidden="true">
                <ArrowLeftRight class="size-4" />
              </span>
              <div class="min-w-0 flex-1">
                <p class="font-medium break-words">
                  {row.who ? `${row.who}: ` : ""}{row.what}
                </p>
                <p class="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-muted-foreground">
                  <span class="font-mono">{row.at}</span>
                  <span class="break-words">From "{row.source}" ({scope(row)}){row.target ? ` to ${row.target}` : ""}</span>
                  <Badge variant={tone(row)}>{row.state_label}{row.drop_reason ? `: ${row.drop_reason}` : ""}</Badge>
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
                        onclick={() => page.write("/api/between-chats/unsend", { id: answer.id })}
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
  {/if}
{/if}
