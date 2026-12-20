<script lang="ts">
  import type { ShellStatus } from "$lib/api";
  import { look } from "$lib/look.svelte";
  import { cn } from "$lib/utils";

  // Dom right now, in his words ("typing…", "on the desktop · …", "asleep till 07:30", "2 things need you"), from
  // /api/shell. It is a link to where that lives: the conversation, Tasks, Jobs, Waiting or Today (Activity, once
  // the agent panel lands). Its dot pulses only for live work, and not under reduced motion. The words carry the
  // state, so colour is never the only cue.
  let { status, class: className }: { status: ShellStatus; class?: string } = $props();

  const handoff = $derived(look.on && status.href === "/app/work" && status.tone === "waiting");
  const tones = {
    live: "bg-tint text-signal-strong",
    waiting: "bg-amber/10 text-foreground ring-1 ring-amber/45 ring-inset",
    idle: "bg-tint text-signal-strong",
    rest: "bg-raised text-muted-foreground",
  } as const;
  const dots = {
    live: "bg-status-running motion-safe:animate-pulse",
    waiting: "bg-amber",
    idle: "bg-status-done",
    rest: "bg-muted-foreground",
  } as const;
</script>

<a
  href={status.href}
  title={status.line}
  data-status-pill
  data-tone={status.tone}
  class={cn(
    "inline-flex h-7 max-w-full min-w-0 items-center gap-1.5 rounded-full px-2.5 text-[0.8rem] leading-none whitespace-nowrap transition-[filter] duration-(--motion-quick) hover:brightness-95 dark:hover:brightness-110",
    tones[status.tone],
    className,
  )}
>
  <span class={cn("size-1.5 shrink-0 rounded-full", dots[status.tone])} aria-hidden="true"></span>
  <span class="truncate"><span class="sr-only">Dom: </span>{#if handoff}<span class="sm:hidden">Task needs you</span><span class="max-sm:hidden">{status.line}</span>{:else}{status.line}{/if}</span>
</a>
