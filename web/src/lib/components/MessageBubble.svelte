<script lang="ts">
  import Monitor from "@lucide/svelte/icons/monitor";
  import type { Snippet } from "svelte";
  import type { MessageTurn, TalkMessage } from "$lib/api";
  import EstimateMark from "$lib/components/kit/EstimateMark.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { useLookScope } from "$lib/look.svelte";
  import { cn } from "$lib/utils";

  // One message as a bubble, the Talk page's way: Dom's on the left, the owner's on the right, at a readable width,
  // with its time, a glyph when the owner wrote it on the dashboard and, on Dom's when known, an (i) with the turn
  // that sent it (model, tokens, cost, time taken, lane). Talk and Chats → Your DM share it.
  let {
    message,
    time,
    turn = null,
    named = false,
    action,
  }: {
    message: Pick<TalkMessage, "mine" | "who" | "text" | "origin" | "edited" | "media"> & { at: string };
    /** The time as shown under the text; `message.at` is the exact one, for the time element. */
    time: string;
    turn?: MessageTurn | null;
    /** Show who wrote it above the text: in a group or a friend's chat, where it isn't always the owner. */
    named?: boolean;
    /** Beside the bubble, on its inner side: what can be done with the message (start a side thread). */
    action?: Snippet;
  } = $props();

  const scope = useLookScope();
  const accent = $derived(!message.mine && scope() === "new");
  const count = new Intl.NumberFormat();
  const seconds = (ms: number) => `${(ms / 1000).toFixed(ms < 10_000 ? 1 : 0)} s`;
  const cost = (usd: number) => (usd === 0 ? "$0" : usd < 0.01 ? `$${usd.toFixed(4)}` : `$${usd.toFixed(2)}`);
  const tokens = (value: number | null) => (value === null ? "?" : count.format(value));
  const lanes: Record<string, string> = { fast: "Fast lane", main: "Main lane" };
  const mediaNames: Record<string, string> = { sticker: "Sticker", gif: "GIF", animation: "GIF" };
  // Media with no file to show, as one line: its kind, a sticker's emoji, and what Dom knows of it.
  function mediaLine(media: NonNullable<TalkMessage["media"]>): string {
    const name = [mediaNames[media.kind] ?? media.kind, media.emoji].filter(Boolean).join(" ");
    return media.description ? `${name}: ${media.description}` : name;
  }
</script>

<div class={cn("flex items-center gap-1", message.mine ? "justify-start" : "flex-row-reverse justify-start")}>
  <div class={cn("bubble max-w-[min(85%,36rem)] min-w-0 rounded-2xl px-3.5 py-2", message.mine ? "rounded-bl-md bg-raised" : accent ? "rounded-br-md bg-primary text-primary-foreground" : "rounded-br-md bg-tint")}>
    {#if named && !message.mine}
      <p class={cn("text-meta font-medium", !accent && "text-signal-strong")}>{message.who}<span class="sr-only">:</span></p>
    {:else}
      <span class="sr-only">{message.who}{message.origin === "dashboard" ? ", from the dashboard" : ""}:</span>
    {/if}
    {#if message.media?.url && message.media.kind === "photo"}
      <img src={message.media.url} alt={message.media.description ?? "A photo Dom sent"} class="mb-1.5 max-h-72 rounded-lg" loading="lazy" />
    {:else if message.media?.url && message.media.kind === "voice"}
      <audio controls src={message.media.url} class="mb-1.5 max-w-full" aria-label="Voice note from Dom"></audio>
    {:else if message.media?.url}
      <!-- svelte-ignore a11y_media_has_caption -->
      <video controls src={message.media.url} class="mb-1.5 max-h-72 max-w-full rounded-full" aria-label="Round video from Dom"></video>
    {:else if message.media}
      <Badge variant="outline" class={cn("mb-1 max-w-full truncate", accent && "border-current/50 text-current")} title={mediaLine(message.media)}>{mediaLine(message.media)}</Badge>
    {/if}
    {#if message.text && !(message.media && message.text === `[${message.media.kind}]`)}
      <p class="text-body break-words whitespace-pre-wrap [overflow-wrap:anywhere]">{message.text}</p>
    {/if}
    <p class={cn("mt-0.5 flex items-center justify-end gap-1 text-caption", accent ? "text-primary-foreground/85" : "text-muted-foreground")}>
      {#if message.origin === "dashboard"}<span title="Sent from the dashboard" class="inline-flex" aria-hidden="true"><Monitor class="size-3" /></span>{/if}
      {#if message.edited}<span>edited</span>{/if}
      <time datetime={message.at}>{time}</time>
      {#if turn}
        <InfoGlyph label={`About the turn that sent this, at ${time}`} class="-my-1 -mr-1.5 size-5">
          <dl class="grid grid-cols-[auto_1fr] gap-x-3 gap-y-0.5 tabular-nums">
            <dt class="opacity-70">Model</dt>
            <dd class="break-all">{turn.model}{turn.fallback ? " (fallback)" : ""}</dd>
            <dt class="opacity-70">Tokens</dt>
            <dd>{tokens(turn.input_tokens)} in, {tokens(turn.cached_tokens)} cached, {tokens(turn.output_tokens)} out</dd>
            <dt class="opacity-70">Cost</dt>
            <dd>{#if turn.cost_usd === null}Not recorded{:else}{#if turn.cost_estimated}<EstimateMark />{/if}{cost(turn.cost_usd)}{/if}</dd>
            <dt class="opacity-70">Took</dt>
            <dd>{seconds(turn.duration_ms)}{turn.first_bubble_ms !== null ? `, first bubble at ${seconds(turn.first_bubble_ms)}` : ""}</dd>
            {#if turn.lane}<dt class="opacity-70">Lane</dt><dd>{lanes[turn.lane] ?? turn.lane}</dd>{/if}
            <dt class="opacity-70">Calls</dt>
            <dd>{turn.calls}</dd>
          </dl>
        </InfoGlyph>
      {/if}
    </p>
  </div>
  {#if action}{@render action()}{/if}
</div>
