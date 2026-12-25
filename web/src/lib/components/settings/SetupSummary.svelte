<script lang="ts">
  import CircleCheck from "@lucide/svelte/icons/circle-check";
  import TriangleAlert from "@lucide/svelte/icons/triangle-alert";
  import type { ClaimState, SetupData } from "$lib/api";
  import * as Card from "$lib/components/ui/card";

  // Above the checklist, in both looks: claiming, what is failing, and the self-test.
  let { claim, data }: { claim: ClaimState | null; data: SetupData } = $props();
</script>

{#if claim && !claim.claimed}
  <Card.Root class="mb-5 border-signal/40">
    <Card.Header>
      <Card.Title class="text-lg">Claim Dom</Card.Title>
      <Card.Description>
        Nobody owns this Dom yet{#if claim.bot}. Open Telegram, find <b>@{claim.bot}</b> and send:{:else}.{/if}
      </Card.Description>
    </Card.Header>
    <Card.Content>
      {#if claim.claim_line}
        <pre class="overflow-x-auto rounded-lg border bg-raised/40 px-3 py-2 font-mono text-sm select-all">{claim.claim_line}</pre>
      {:else}
        <p class="text-sm text-muted-foreground">The claim line is shown only on the machine Dom runs on: <code class="font-mono">dom setup &lt;home&gt;</code> prints it.</p>
      {/if}
    </Card.Content>
  </Card.Root>
{/if}
{#if data.required_failing > 0}
  <p role="status" class="mb-5 text-sm text-coral">{data.required_failing} required {data.required_failing === 1 ? "part needs" : "parts need"} attention.</p>
{/if}

{#if data.selftest}
  {@const test = data.selftest}
  <details class="mb-5 rounded-xl border px-3.5 py-2.5" data-testid="selftest">
    <summary class="flex cursor-pointer flex-wrap items-center gap-x-2 text-sm">
      {#if test.ok}
        <CircleCheck class="size-4 text-status-done" aria-hidden="true" /><span class="sr-only">All fine.</span>
      {:else}
        <TriangleAlert class="size-4 text-status-failed" aria-hidden="true" /><span class="sr-only">Something failed.</span>
      {/if}
      <span class="min-w-0 flex-1">{test.line}</span>
    </summary>
    <ul class="mt-2 grid gap-1 text-sm" aria-label="Self-test details">
      {#each test.results as item (item.name)}
        <li class={item.status === "fail" ? "text-coral" : item.status === "warn" ? "text-status-held" : "text-muted-foreground"}>
          {item.status === "fail" ? "✕" : item.status === "warn" ? "!" : "–"} {item.name}{item.detail ? `: ${item.detail}` : ""}
        </li>
      {:else}
        <li class="text-muted-foreground">Everything that is on worked.</li>
      {/each}
    </ul>
    {#if test.note}<p class="mt-1 text-meta text-muted-foreground">{test.note}</p>{/if}
  </details>
{/if}
