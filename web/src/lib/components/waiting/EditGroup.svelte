<script lang="ts">
  import CheckCheck from "@lucide/svelte/icons/check-check";
  import CircleX from "@lucide/svelte/icons/circle-x";
  import FileText from "@lucide/svelte/icons/file-text";
  import Files from "@lucide/svelte/icons/files";
  import ScrollRegion from "$lib/components/kit/ScrollRegion.svelte";
  import DiffLines from "$lib/components/memory/DiffLines.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import { LINKED } from "$lib/deep-link";
  import { cn } from "$lib/utils";
  import { inGroup } from "./review";

  // Several edits and facts to one note, read as one: the note's path once, then each change, oldest first, with
  // its own Approve and Reject at the right of its title, and Approve all for the group in the bar at the bottom.
  // Approve all asks first, as the page-wide one does, then applies them in this order, each merged into the note as
  // it is by then. Open note shows the note as it is now (`onopen`).
  type Item = { id: string; kind: string; label: string; title: string; diff?: string[]; text?: string };
  let {
    file,
    items,
    busy,
    problems = {},
    linked = null,
    ondecide,
    onapproveall,
    onopen,
  }: {
    file: string;
    items: Item[];
    busy: boolean;
    problems?: Record<string, string>;
    linked?: string | null;
    ondecide: (id: string, approve: boolean) => void;
    onapproveall: (ids: string[]) => void;
    onopen?: () => void;
  } = $props();
  const uid = $props.id();
  let confirming = $state(false);
</script>

<Card.Root role="group" aria-labelledby={`${uid}-title`}>
  <Card.Header>
    <p class="kicker">{items.length} changes to one note</p>
    <h3 id={`${uid}-title`} class="font-mono text-sm leading-snug font-medium break-all text-signal-strong">{file}</h3>
    <Card.Action>
      <span class="grid size-9 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true"><Files class="size-4" /></span>
    </Card.Action>
  </Card.Header>
  <Card.Content>
    <ol class="grid gap-3" aria-label={`Changes to ${file}, oldest first`}>
      {#each items as item, index (item.id)}
        <li id={`waiting-proposal-${item.id}`} tabindex="-1" class={linked === item.id ? LINKED : "rounded-xl outline-none"}>
          <div class={cn("rounded-xl border bg-raised/40", problems[item.id] && "border-coral/45")}>
            <div class="flex flex-wrap items-start gap-x-3 gap-y-2 px-3.5 pt-3">
              <span class="pt-0.5 font-mono text-xs text-muted-foreground" aria-hidden="true">{String(index + 1).padStart(2, "0")}</span>
              <div class="min-w-0 flex-1 basis-48">
                <p class="text-sm font-medium [overflow-wrap:anywhere]">{inGroup(item.title, file)}</p>
                <p class="text-meta text-muted-foreground">{item.label} · #{item.id}</p>
              </div>
              <div class="flex gap-1.5">
                <Button size="sm" disabled={busy} onclick={() => ondecide(item.id, true)}>Approve<span class="sr-only"> #{item.id}</span></Button>
                <Button size="sm" variant="destructive" disabled={busy} onclick={() => ondecide(item.id, false)}>Reject<span class="sr-only"> #{item.id}</span></Button>
              </div>
            </div>
            <div class="px-3.5 pt-2 pb-3.5 text-sm">
              {#if item.diff?.length}
                <ScrollRegion label={`Changes in #${item.id}`}><DiffLines lines={item.diff} language="markdown" /></ScrollRegion>
              {:else if item.text}
                <p class="[overflow-wrap:anywhere]">{item.text}</p>
              {/if}
              {#if problems[item.id]}
                <p role="alert" class="mt-2 flex items-start gap-2 text-coral">
                  <CircleX class="mt-0.5 size-4 shrink-0" aria-hidden="true" /> Still pending: {problems[item.id]}
                </p>
              {/if}
            </div>
          </div>
        </li>
      {/each}
    </ol>
  </Card.Content>
  <Card.Footer class="flex-wrap gap-x-3 gap-y-2">
    <Button disabled={busy} onclick={() => (confirming = true)}>
      <CheckCheck data-icon="inline-start" aria-hidden="true" /> Approve all {items.length} in this note<span class="sr-only"> ({file})</span>
    </Button>
    {#if onopen}
      <Button variant="outline" onclick={onopen}><FileText data-icon="inline-start" aria-hidden="true" /> Open note<span class="sr-only"> {file}</span></Button>
    {/if}
    <p class="text-meta text-muted-foreground">Oldest first, each merged into the note as it is by then.</p>
  </Card.Footer>
</Card.Root>

<Confirm
  bind:open={confirming}
  title={`Approve ${items.length} changes to ${file}?`}
  description="Dom approves them oldest first and merges each into the note as it is by then. You'll see what became of each."
  keep="Not yet"
  action={`Approve ${items.length}`}
  destructive={false}
  onconfirm={() => onapproveall(items.map((item) => item.id))}
/>
