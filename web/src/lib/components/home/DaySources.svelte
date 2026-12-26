<script lang="ts">
  import type { SourceKey } from "$lib/api";
  import type { Connections } from "./connections.svelte";
  import CalendarDays from "@lucide/svelte/icons/calendar-days";
  import GitPullRequest from "@lucide/svelte/icons/git-pull-request";
  import House from "@lucide/svelte/icons/house";
  import ListChecks from "@lucide/svelte/icons/list-checks";
  import Plane from "@lucide/svelte/icons/plane";
  import Server from "@lucide/svelte/icons/server";

  let { connections }: { connections: Connections } = $props();
  const icons = { travel: Plane, tasks: ListChecks, calendars: CalendarDays, github: GitPullRequest,
    home_assistant: House, proxmox: Server };
  const help: Record<SourceKey, string> = {
    travel: "Read recent travel emails for check-in and departure times. Open Gmail to confirm the details.",
    tasks: "Open tasks from your Google task lists, including overdue and undated tasks.",
    calendars: "Events from the shared calendars you chose in Google settings.",
    github: "Review requests and issues or pull requests assigned to you.",
    home_assistant: "Current readings from your chosen sensors. Dom can’t control devices from Today.",
    proxmox: "Cluster health, nodes, guests and storage. No controls or guest names.",
  };
  const guide = "https://github.com/lcwlouis/dom/blob/main/docs/guides/today-services.md";
</script>

<section aria-label="Manage connections" class="border-b px-4 py-4 sm:px-6">
  <p class="text-sm text-muted-foreground">Only you see these read-only feeds. Hiding one stops Today from reading it. Manage Google access in Settings.</p>
  {#if connections.changed}<p role="status" class="mt-3 font-medium">{connections.changed}</p>{/if}
  {#if connections.sources}
    <ul class="mt-2 grid gap-x-8 md:grid-cols-2">
      {#each connections.sources as source (source.key)}
        {@const Icon = icons[source.key]}
        {@const feed = connections.feeds[source.key]}
        {@const google = ["tasks", "travel", "calendars"].includes(source.key)}
        <li class="flex items-start gap-3 border-t py-3 text-sm">
          <Icon class="mt-1 size-4 shrink-0 text-signal" aria-hidden="true" />
          <div class="min-w-0 flex-1">
            <h3 class="font-semibold">{source.label}</h3>
            <p class="mt-1 text-muted-foreground">{help[source.key]}</p>
            {#if !source.configured && source.detail}
              <p class="mt-1">{source.detail}</p>
            {:else if source.enabled}
              <p class="mt-1 text-signal-strong">{feed ? (feed.detail || (feed.items.length ? "Shown on Today" : "Nothing to show")) : "Checking…"}</p>
            {:else if source.detail}
              <p class="mt-1">{source.detail}</p>
            {/if}
          </div>
          {#if source.configured}
            <button class="day-action" disabled={!!connections.saving}
              aria-label={(source.enabled ? "Hide " : "Show ") + source.label}
              onclick={() => connections.toggle(source)}>
              {connections.saving === source.key ? "Saving…" : source.enabled ? "Hide" : "Show"}
            </button>
          {:else}
            <a class="day-action" href={google ? "/app/system?section=services" : guide + "#" + source.label.toLowerCase().replaceAll(" ", "-")}
              target={google ? undefined : "_blank"} rel="noopener noreferrer" aria-label={"Set up " + source.label}>Set up</a>
          {/if}
        </li>
      {/each}
    </ul>
  {:else if !connections.error}
    <p class="mt-3 text-sm" role="status">Checking your connections…</p>
  {/if}
</section>

<style>
  .day-action {
    display: inline-flex;
    align-items: center;
    justify-content: center;
    min-height: 2.75rem;
    min-width: 3.75rem;
    padding-inline: .625rem;
    border: 1px solid var(--line);
    border-radius: .8rem;
    font-weight: 600;
    color: var(--signal-strong);
  }
  .day-action:hover { background: var(--tint); }
  .day-action:disabled { opacity: .7; }
</style>
