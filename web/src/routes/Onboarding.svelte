<script lang="ts">
  import CircleCheck from "@lucide/svelte/icons/circle-check";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import { onMount } from "svelte";
  import { ApiError, getJSON, send, type ClaimState } from "$lib/api";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import Wizard from "$lib/components/setup/Wizard.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";

  // Setup mode's page (/app/onboarding): a home nobody has set up yet. Just the wizard, then Start. It runs before
  // Dom has a bot, a model or a database, so it has no sidebar and asks for nothing but the setup server's own steps.
  let finished = $state(false);
  let starting = $state(false);
  let problem = $state("");
  let started = $state<(ClaimState & { handover: "local" | "access" | "off" }) | null>(null);
  let claimed = $state(false);

  onMount(async () => {
    try {
      claimed = (await getJSON<ClaimState>("/api/onboarding/state")).claimed;
    } catch {
      // the wizard shows its own error
    }
  });

  async function start() {
    starting = true;
    problem = "";
    try {
      started = await send("/api/onboarding/start", {}, { quiet: true });
    } catch (error) {
      problem = error instanceof ApiError ? error.message : "Couldn't start Dom. Try again.";
    } finally {
      starting = false;
    }
  }
</script>

<div class="mx-auto min-h-dvh max-w-[40rem] px-4 py-10 sm:px-6">
  <p class="kicker">Dom</p>
  <h1 tabindex="-1" class="mt-2 text-[2rem] leading-tight font-semibold tracking-tight outline-none">Set up Dom</h1>
  <p class="mt-2 mb-7 text-[0.95rem] text-muted-foreground">
    The same steps as <code class="font-mono">dom setup</code> in a terminal. Keys you type here go straight to this machine's
    <code class="font-mono">.env</code> and are never shown again.
  </p>

  {#if started}
    <Card.Root>
      <Card.Header>
        <Card.Title class="flex items-center gap-2 text-lg"><CircleCheck class="size-5 text-status-done" aria-hidden="true" /> Dom is starting</Card.Title>
        <Card.Description>
          {#if started.handover === "local"}This page closes and the dashboard opens on the same address, still signed in.
          {:else if started.handover === "access"}The dashboard is at its Cloudflare Access address.
          {:else}The dashboard is off. Turn it on later with <code class="font-mono">dom setup &lt;home&gt; dashboard</code>.{/if}
        </Card.Description>
      </Card.Header>
      <Card.Content class="grid gap-3 text-sm">
        {#if !started.claimed && started.claim_line}
          <p>Last step: open Telegram{#if started.bot}, find <b>@{started.bot}</b>{/if} and send it this, so Dom knows you are the owner:</p>
          <pre class="overflow-x-auto rounded-lg border bg-raised/40 px-3 py-2 font-mono text-sm select-all">{started.claim_line}</pre>
        {:else if !started.claimed}
          <p>Last step: send the <code class="font-mono">/claim</code> line from <code class="font-mono">dom run</code>'s terminal output to the bot on Telegram.</p>
        {/if}
        {#if started.handover === "local"}
          <div><Button href="/app" variant="outline">Open the dashboard</Button></div>
        {/if}
      </Card.Content>
    </Card.Root>
  {:else if finished}
    <Card.Root>
      <Card.Header>
        <Card.Title class="text-lg">Start Dom</Card.Title>
        <Card.Description>Dom checks the required steps once more, then starts in this same terminal. Everything else can wait: Settings → Setup lists it.</Card.Description>
      </Card.Header>
      <Card.Content class="grid gap-3">
        {#if problem}<StatusNote tone="error" title="Dom isn't ready yet" detail={problem} />{/if}
        <div class="flex flex-wrap items-center gap-3">
          <Button onclick={start} disabled={starting}>
            {#if starting}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Starting…{:else}Start Dom{/if}
          </Button>
          <Button variant="ghost" onclick={() => (finished = false)} disabled={starting}>Back to the steps</Button>
        </div>
        {#if claimed}<p class="text-sm text-muted-foreground">This home already has an owner.</p>{/if}
      </Card.Content>
    </Card.Root>
  {:else}
    <Wizard onfinish={() => (finished = true)} finishLabel="Review and start" />
  {/if}
</div>
