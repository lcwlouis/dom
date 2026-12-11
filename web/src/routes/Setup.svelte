<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import CircleAlert from "@lucide/svelte/icons/circle-alert";
  import CircleCheck from "@lucide/svelte/icons/circle-check";
  import CircleDashed from "@lucide/svelte/icons/circle-dashed";
  import CircleSlash from "@lucide/svelte/icons/circle-slash";
  import TriangleAlert from "@lucide/svelte/icons/triangle-alert";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import { onMount } from "svelte";
  import { getJSON, remembered, send, type ClaimState, type SetupCheck, type SetupData, type SetupRow } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import JobStarters from "$lib/components/setup/JobStarters.svelte";
  import Wizard from "$lib/components/setup/Wizard.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { navigate } from "$lib/router.svelte";
  import type { Destination, Tab } from "$lib/nav";

  // Settings → Setup: what is set up and what isn't, one row per part of Dom, each with Set up / Change (the wizard for
  // that part, /app/setup/<module>), a Check that asks the live services, and the command to run on the host where a
  // browser can't change it. `module` is set on the wizard's own page.
  let { destination, tab, module = undefined }: { destination: Destination; tab: Tab; module?: string } = $props();

  // What the last visit read shows at once while a fresh read runs (stale-while-revalidate, $lib/api).
  let data = $state<SetupData | null>(remembered("/api/setup"));
  let claim = $state<ClaimState | null>(remembered("/api/onboarding/state"));
  let failed = $state("");
  let checking = $state<string>("");
  let saves = $state(0); // bumped when a step saves, so what depends on it (the job starters) is read again
  let checks = $state<Record<string, SetupCheck[]>>({});

  async function load() {
    try {
      data = await getJSON<SetupData>("/api/setup", undefined, { keep: true });
      failed = "";
      claim = await getJSON<ClaimState>("/api/onboarding/state", undefined, { keep: true }).catch(() => null);
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  onMount(() => void (module ? undefined : load()));

  async function check(row: SetupRow) {
    checking = row.id;
    try {
      checks[row.id] = (await send<{ checks: SetupCheck[] }>("/api/setup/test", { module: row.id })).checks;
    } catch {
      // the toast says why
    } finally {
      checking = "";
    }
  }

  const TIERS = [
    ["required", "Required", "Dom can't run without these."],
    ["recommended", "Recommended", "Worth doing early."],
    ["optional", "Optional", "When you want them."],
  ] as const;
  const GLYPH = {
    done: { icon: CircleCheck, tone: "text-status-done", label: "Set up" },
    attention: { icon: CircleAlert, tone: "text-status-failed", label: "Needs attention" },
    not_set_up: { icon: CircleDashed, tone: "text-muted-foreground", label: "Not set up" },
    unavailable: { icon: CircleSlash, tone: "text-muted-foreground", label: "Not on this machine" },
  } as const;

  const title = $derived(module ? (data?.rows.find((row) => row.id === module)?.title ?? "Set up") : "Setup");
  // A row's help is the guide's section on GitHub, a link rather than a path to read (F-11).
  const DOCS = "https://github.com/lcwlouis/dom/blob/main";
</script>

<PageHeader
  kicker={destination.label}
  title={module ? title : "Setup"}
  subtitle={module ? "The same steps as dom setup, here in the dashboard." : "What is set up and what isn't. Nothing here shows a key; saving one only ever writes it."}
/>
<PageTabs {destination} {tab} />

{#if module}
  <Wizard {module} onfinish={() => navigate("/app/system/setup")} onsaved={() => saves++} finishLabel="Back to Setup" />
  {#if module === "jobs"}{#key saves}<JobStarters />{/key}{/if}
  <p class="mt-4"><a href="/app/system/setup" class="text-sm underline">Back to the checklist</a></p>
{:else if failed}
  <StatusNote tone="error" title="Couldn't load the checklist" detail={failed} />
{:else if !data}
  <Skeleton shape="rows" count={5} label="Loading the checklist…" />
{:else}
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

  {#each TIERS as [tier, label, blurb] (tier)}
    {@const rows = data.rows.filter((row) => row.tier === tier)}
    {#if rows.length}
      <section class="mb-7" aria-labelledby={`setup-${tier}`}>
        <h2 id={`setup-${tier}`} class="text-base font-semibold">{label} <span class="ml-1 text-meta font-normal text-muted-foreground">{blurb}</span></h2>
        <ul class="mt-2 divide-y rounded-xl border">
          {#each rows as row (row.id)}
            {@const glyph = GLYPH[row.status]}
            <li class="grid gap-2 px-3.5 py-3">
              <div class="flex flex-wrap items-center gap-x-3 gap-y-1">
                <span class={["inline-flex items-center gap-1.5", glyph.tone]}>
                  <glyph.icon class="size-4" aria-hidden="true" /><span class="sr-only">{glyph.label}</span>
                </span>
                <span class="min-w-0 flex-1 font-medium">{row.title}</span>
                {#if row.status !== "unavailable"}
                  <span class="flex flex-wrap items-center gap-2">
                    {#if row.can_test}
                      <Button size="sm" variant="ghost" onclick={() => check(row)} disabled={checking !== ""}>
                        {#if checking === row.id}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" />{/if} Check
                      </Button>
                    {/if}
                    {#if row.set_up}
                      <Button size="sm" variant="outline" href={row.set_up}>{row.status === "done" ? "Change" : "Set up"}</Button>
                    {:else if row.card_href}
                      <Button size="sm" variant="outline" href={row.card_href}>Open</Button>
                    {/if}
                  </span>
                {/if}
              </div>
              {#if row.detail}<p class="text-sm whitespace-pre-line text-muted-foreground">{row.detail}</p>{/if}
              {#if row.command}
                <p class="text-sm text-muted-foreground">On the machine Dom runs on: <code class="font-mono">{row.command}</code></p>
              {/if}
              {#if row.docs}<a class="w-fit text-meta text-muted-foreground underline underline-offset-4 hover:text-foreground" href={`${DOCS}/${row.docs}`} target="_blank" rel="noreferrer">What this means<span class="sr-only"> for {row.title}</span></a>{/if}
              {#if checks[row.id]}
                <ul class="grid gap-1 text-sm" aria-label={`${row.title} checks`}>
                  {#each checks[row.id] as item (item.id)}
                    <li class={item.status === "fail" ? "text-coral" : item.status === "warn" ? "text-status-held" : "text-muted-foreground"}>
                      {item.status === "ok" ? "✓" : item.status === "fail" ? "✕" : "!"} {item.name}{item.detail ? `: ${item.detail}` : ""}
                    </li>
                  {/each}
                </ul>
              {/if}
            </li>
          {/each}
        </ul>
      </section>
    {/if}
  {/each}
{/if}
