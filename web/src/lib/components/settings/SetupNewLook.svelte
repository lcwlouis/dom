<script lang="ts">
  import Facts from "./Facts.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import SettingsSurface from "./SettingsSurface.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import PendingPlugins from "$lib/components/setup/PendingPlugins.svelte";
  import JobStarters from "$lib/components/setup/JobStarters.svelte";
  import Wizard from "$lib/components/setup/Wizard.svelte";
  import { Button } from "$lib/components/ui/button";
  import SetupChecks from "./SetupChecks.svelte";
  import SetupSummary from "./SetupSummary.svelte";
  import { DOCS, GLYPH, needsYou, SetupPage, TIERS } from "./setup.svelte";
  import { navigate } from "$lib/router.svelte";
  import type { Destination, Tab } from "$lib/nav";

  // Settings → Setup: what is set up and what isn't, one row per part of Dom, each with Set up / Change (the wizard for
  // that part, /app/setup/<module>), a Check that asks the live services, and the command to run on the host where a
  // browser can't change it. `module` is set on the wizard's own page.
  let { destination, tab, module = undefined }: { destination: Destination; tab: Tab; module?: string } = $props();

  const setup = new SetupPage(() => module);

  const title = $derived(module ? (setup.data?.rows.find((row) => row.id === module)?.title ?? "Set up") : "Setup");
</script>

<PageHeader
  kicker={destination.label}
  title={module ? title : "Setup"}
  subtitle={module ? "The same steps as dom setup, here in the dashboard." : "What is set up and what isn't. Nothing here shows a key; saving one only ever writes it."}
/>
<SettingsSurface {destination} {tab}>

{#if module}
  <Wizard {module} onfinish={() => navigate("/app/system/setup")} onsaved={() => setup.saves++} finishLabel="Back to Setup" />
  {#if module === "jobs"}{#key setup.saves}<JobStarters />{/key}{/if}
  <p class="mt-4"><a href="/app/system/setup" class="text-sm underline">Back to the checklist</a></p>
{:else if setup.failed}
  <StatusNote tone="error" title="Couldn't load the checklist" detail={setup.failed} />
{:else if !setup.data}
  <Skeleton shape="rows" count={5} label="Loading the checklist…" />
{:else}
  <SetupSummary claim={setup.claim} data={setup.data} />

  {#each TIERS as [tier, label, blurb] (tier)}
    {@const rows = setup.data.rows.filter((row) => row.tier === tier)}
    {#if rows.length}
      <section class="mb-7" aria-labelledby={`setup-${tier}`}>
        <h2 id={`setup-${tier}`} class="text-base font-semibold">{label} <span class="ml-1 text-meta font-normal text-muted-foreground">{blurb}</span></h2>
        <ul class="mt-2 divide-y rounded-2xl border bg-surface">
          {#each rows as row (row.id)}
            {@const glyph = GLYPH[row.status]}
            {@const folds = !needsYou(row)}
            {@const open = !folds || setup.opened.includes(row.id)}
            <li class={["grid grid-cols-1 gap-2 px-3.5", folds ? "py-2" : "py-3"]}>
              <div class="flex items-center gap-x-3 gap-y-1 {folds ? '' : 'flex-wrap'}">
                <span class={["inline-flex items-center gap-1.5", glyph.tone]}>
                  <glyph.icon class="size-4" aria-hidden="true" /><span class="sr-only">{glyph.label}</span>
                </span>
                {#if folds}
                  <button
                    type="button"
                    class="flex min-h-9 min-w-0 flex-1 items-center gap-2 rounded-md text-left outline-none focus-visible:ring-3 focus-visible:ring-ring/50"
                    aria-expanded={open}
                    aria-controls={`setup-row-${row.id}`}
                    onclick={() => setup.toggle(row.id)}
                  >
                    <span class="min-w-0 font-medium [overflow-wrap:anywhere]">{row.title}</span>
                    {#if row.detail && !open}<span class="hidden min-w-0 truncate text-sm text-muted-foreground sm:block">{row.detail.split("\n")[0]}</span>{/if}
                    <ChevronDown class={["ml-auto size-4 shrink-0 text-muted-foreground transition-transform duration-(--motion-quick)", open && "rotate-180"]} aria-hidden="true" />
                  </button>
                {:else}
                  <span class="min-w-0 flex-1 font-medium">{row.title}</span>
                {/if}
                {#if row.status !== "unavailable"}
                  <span class="flex shrink-0 flex-wrap items-center gap-2">
                    {#if row.can_test}
                      <Button size="sm" variant="ghost" onclick={() => setup.check(row)} disabled={setup.checking !== ""}>
                        {#if setup.checking === row.id}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" />{/if} Check
                        <span class="sr-only">{row.title}</span>
                      </Button>
                    {/if}
                    {#if row.set_up}
                      <Button size="sm" variant="outline" href={row.set_up}>{row.status === "done" ? "Change" : "Set up"}<span class="sr-only"> {row.title}</span></Button>
                    {:else if row.card_href}
                      <Button size="sm" variant="outline" href={row.card_href}>Open<span class="sr-only"> {row.title}</span></Button>
                    {/if}
                  </span>
                {/if}
              </div>
              <div id={`setup-row-${row.id}`} hidden={!open} class="grid gap-2">
                <Facts configured={row.status === "done" ? true : row.status === "not_set_up" ? false : undefined}
                  working={setup.checks[row.id]?.length ? setup.checks[row.id].every(item => item.status === "ok") : undefined} />
                {#if row.detail}<p class="text-sm whitespace-pre-line text-muted-foreground">{row.detail}</p>{/if}
                {#if row.command}
                  <p class="text-sm text-muted-foreground">On the machine Dom runs on: <code class="font-mono">{row.command}</code></p>
                {/if}
                {#if row.docs}<a class="w-fit text-meta text-muted-foreground underline underline-offset-4 hover:text-foreground" href={`${DOCS}/${row.docs}`} target="_blank" rel="noreferrer">What this means<span class="sr-only"> for {row.title}</span></a>{/if}
              </div>
              <SetupChecks checks={setup.checks[row.id]} title={row.title} />
            </li>
          {/each}
          {#if tier === "optional" && setup.data.plugins_pending}
            <PendingPlugins complete={(result) => setup.data = result} />
          {/if}
        </ul>
      </section>
    {/if}
  {/each}
{/if}

</SettingsSurface>
