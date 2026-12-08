<script lang="ts">
  import CircleCheck from "@lucide/svelte/icons/circle-check";
  import { onMount } from "svelte";
  import { getJSON, send, type JobStarters } from "$lib/api";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";

  // Scheduled jobs' last setup step: three starting points. Each is filed as a card in Waiting for you, where the
  // owner previews it (that costs, and counts toward the daily budget) and approves it. Nothing here makes a job.
  let data = $state<JobStarters | null>(null);
  let filed = $state<Record<string, { title: string; href: string }>>({});
  let busy = $state("");

  onMount(async () => {
    try {
      data = await getJSON<JobStarters>("/api/setup/jobs");
    } catch {
      data = null;
    }
  });

  async function file(id: string) {
    busy = id;
    try {
      filed[id] = await send<{ title: string; href: string }>("/api/setup/jobs/draft", { template: id });
    } catch {
      // the toast says why
    } finally {
      busy = "";
    }
  }
</script>

{#if data}
  <Card.Root class="mt-4">
    <Card.Header>
      <Card.Title class="text-lg">A first job</Card.Title>
      <Card.Description>
        {#if data.enabled}Pick one to start from. It waits as a card in Waiting for you; nothing runs until you approve it.
        {:else}Turn scheduled jobs on above first. Then these can wait for you as cards.{/if}
      </Card.Description>
    </Card.Header>
    <Card.Content>
      <ul class="grid gap-2">
        {#each data.templates as template (template.id)}
          <li class="flex flex-wrap items-center gap-3 rounded-xl border px-3.5 py-3">
            <span class="min-w-0 flex-1">
              <span class="block text-sm font-medium">{template.title}</span>
              <span class="block text-meta text-muted-foreground">{template.schedule}</span>
            </span>
            {#if filed[template.id]}
              <span class="flex items-center gap-2 text-sm text-status-done">
                <CircleCheck class="size-4" aria-hidden="true" /> Waiting for you
              </span>
              <Button size="sm" variant="outline" href={filed[template.id].href}>Review it</Button>
            {:else}
              <Button size="sm" variant="outline" disabled={!data.enabled || busy !== ""} onclick={() => file(template.id)}>
                Add as a card
              </Button>
            {/if}
          </li>
        {/each}
      </ul>
    </Card.Content>
  </Card.Root>
{/if}
