<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Monitor from "@lucide/svelte/icons/monitor";
  import type { HomeData } from "$lib/api";
  import { waitingTargetHref } from "$lib/deep-link";
  import { queueSentence } from "$lib/queue";
  import { ACTIVITY_LABELS } from "$lib/components/Orbit.svelte";

  // Dom right now, at the top of your DM's info: his presence and what he is doing in your DM (never another chat's
  // activity), the vibe, what waits for your yes or no, and the desktop task he is on (GET /api/home).
  let { home }: { home: HomeData | null } = $props();
  const stateWord = { online: "Online", asleep: "Asleep", offline: "Away" } as const;
</script>

{#if home && !home.setup}
  <div class="grid gap-5">
    <section aria-labelledby="talk-profile">
      <h2 id="talk-profile" class="text-meta font-semibold text-muted-foreground">Dom right now</h2>
      <p class="mt-1.5 flex items-center gap-2 font-medium">
        <span class="size-2 rounded-full {home.dm_presence.state === 'online' ? 'bg-status-done' : home.dm_presence.state === 'asleep' ? 'bg-status-paused' : 'bg-muted-foreground'}" aria-hidden="true"></span>
        {stateWord[home.dm_presence.state]}
      </p>
      <p class="mt-0.5 text-meta text-muted-foreground">{home.dm_presence.detail}</p>
      <p class="mt-1.5 text-meta">{ACTIVITY_LABELS[home.dm_activity]}</p>
      {#if home.vibe.mode !== "none"}<p class="mt-1.5 text-meta text-muted-foreground">Vibe: {home.vibe.title}</p>{/if}
    </section>
    <section aria-labelledby="talk-waiting">
      <h2 id="talk-waiting" class="text-meta font-semibold text-muted-foreground">Waiting for you <span class="font-normal">{queueSentence(home.waiting.decisions, home.waiting.automatic_sends)}</span></h2>
      {#if home.waiting.items.length}
        <ul class="mt-1.5 grid gap-1.5 text-sm">
          {#each home.waiting.items.slice(0, 5) as item, index (index)}
            <li>
              <a href={waitingTargetHref(item.target, home.waiting.href)} class="block rounded-md text-inherit no-underline hover:underline">
                <span class="font-medium">{item.label}</span> <span class="text-muted-foreground">{item.detail}</span>
              </a>
            </li>
          {/each}
        </ul>
        <a href={home.waiting.href} class="mt-2 inline-block text-meta text-signal-strong underline-offset-4 hover:underline">Open what is waiting</a>
      {:else}
        <p class="mt-1.5 text-meta text-muted-foreground">Nothing needs your yes or no.</p>
      {/if}
    </section>
    <section aria-labelledby="talk-work">
      <h2 id="talk-work" class="text-meta font-semibold text-muted-foreground">Working on</h2>
      {#if home.desktop.task}
        <p class="mt-1.5 text-sm"><Monitor class="mr-1 inline size-3.5 align-[-2px]" aria-hidden="true" />{home.desktop.task.brief}</p>
        <p class="text-meta text-muted-foreground">{home.desktop.task.status}</p>
      {:else}
        <p class="mt-1.5 text-meta text-muted-foreground">No desktop task running.</p>
      {/if}
      <a href="/app/work" class="mt-2 inline-block text-meta text-signal-strong underline-offset-4 hover:underline">Tasks and own work</a>
    </section>
  </div>
{:else}
  <Skeleton shape="lines" count={5} />
{/if}
