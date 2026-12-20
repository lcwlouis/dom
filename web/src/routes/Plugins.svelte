<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import { onMount } from "svelte";
  import { send, type PluginRow, type PluginShare, type PluginsData } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import Notices from "$lib/components/system/Notices.svelte";
  import PluginPanel from "$lib/components/system/PluginPanel.svelte";
  import TrialNote from "$lib/components/system/TrialNote.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import Confirm from "$lib/components/work/Confirm.svelte";
  import type { Destination, Tab } from "$lib/nav";
  import { toast } from "$lib/toast.svelte";
  import { WorkPage } from "$lib/work.svelte";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  const page = new WorkPage<PluginsData>("/api/system/plugins");
  let retiring = $state<PluginRow | null>(null);
  let deleting = $state<PluginRow | null>(null);
  let reopening = $state<PluginRow | null>(null);
  let stopping = $state<PluginShare | null>(null);
  let wiping = $state<PluginRow | null>(null);
  const megabytes = (bytes: number) => `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
  const until = (iso: string) => new Date(iso).toLocaleDateString(undefined, { day: "numeric", month: "short" });

  onMount(() => page.load());

  // A page opens on the apps origin with a single-use link. The tab is opened at the tap (so no popup blocker stops
  // it) and sent to the link once Dom gives it; it gets no handle back to the dashboard.
  let opening = $state("");
  async function openPage(name: string, share_id?: string) {
    if (opening) return;
    const tab = window.open("about:blank", "_blank");
    if (!tab) {
      toast.show("error", "Allow this dashboard to open a new tab, then try again.");
      return;
    }
    opening = share_id ?? name;
    tab.opener = null;
    try {
      const { url } = await send<{ url: string }>("/api/system/plugins/page-link", { name, share_id });
      tab.location.replace(url);
    } catch {
      tab.close(); // send() already said why
    } finally {
      opening = "";
    }
  }

  const tone = (status: string) => (status === "pending" ? "secondary" : status === "approved" ? "default" : "outline");
  // A disabled plugin was either rejected before it ever ran or retired after it was approved.
  const stateLabel = (row: PluginRow) =>
    row.status === "disabled" ? (row.ended === "retired" ? "Retired" : "Rejected") : row.status === "pending" ? "Waiting for review" : "Approved";
</script>

<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb} />
<PageTabs {destination} {tab} />

{#if page.data === null && page.failed}
  <StatusNote tone="error" title="Couldn't load plugins" detail={`Dom's dashboard answered: ${page.failed}.`}>
    <Button variant="outline" onclick={() => page.load()}>Try again</Button>
  </StatusNote>
{:else if page.data === null}
  <Skeleton shape="panels" />
{:else}
  {@const data = page.data}
  {#if data.shares.length}
    <section aria-labelledby="shares" class="mb-6">
      <h2 id="shares" class="mb-2 text-lg font-semibold">Shared pages</h2>
      <ul class="divide-y rounded-2xl border bg-card" aria-label="Pages shared into chats">
        {#each data.shares as share (share.id)}
          {@const canOpen = data.pages_on && share.scope === "group" && data.plugins.some(row =>
            row.name === share.plugin && row.available && row.group_page && row.status === "approved")}
          <li class="flex flex-wrap items-center justify-between gap-3 px-4 py-3">
            <div class="min-w-0 [overflow-wrap:anywhere]">
              <div class="font-medium">{share.plugin} · {share.chat}</div>
              <p class="text-xs text-muted-foreground">{canOpen ? "Edits are shared with the group. " : ""}Open until {until(share.expires_at)}</p>
            </div>
            <div class="flex flex-wrap gap-2">
              {#if canOpen}
                <Button size="sm" disabled={page.busy || !!opening} aria-label={`Open ${share.plugin} in ${share.chat}`}
                  onclick={() => openPage(share.plugin, share.id)}>{opening === share.id ? "Checking…" : "Open page"}</Button>
              {/if}
              <Button variant="outline" size="sm" disabled={page.busy || !!opening} aria-label={`Stop sharing ${share.plugin} in ${share.chat}`} onclick={() => (stopping = share)}>Stop sharing</Button>
            </div>
          </li>
        {/each}
      </ul>
    </section>
  {/if}

  {#if data.plugins.length === 0}
    <StatusNote title="No plugins are installed" detail="Ask Dom in your DM to write a plugin for something he does often. Review the code here before enabling it." />
  {:else}
    <ul class="grid gap-3 lg:grid-cols-2" aria-label="Plugins">
      {#each data.plugins as row (row.name)}
        <li>
          <Card.Root class="h-full">
            <Card.Header>
              <Card.Title class="flex flex-wrap items-center gap-2 text-base">
                <span class="font-mono">{row.name}</span>
                <Badge variant={tone(row.status)}>{stateLabel(row)}</Badge>
                {#if !row.available}<Badge variant="destructive">Files unavailable</Badge>{/if}
              </Card.Title>
            </Card.Header>
            <Card.Content class="grid gap-3">
              <Notices network={row.network} storage={row.storage} notices={data.notices} />
              <TrialNote trial={row.test_run} pending={row.available && row.status !== "disabled"} />
              {#if data.pages_on && row.group_page && row.available && row.status === "approved" && !data.shares.some(s => s.plugin === row.name && s.scope === "group")}
                <p class="text-sm text-muted-foreground">Ask Dom to share this page in an approved group. You can then open it here as a group member.</p>
              {/if}
              <div class="flex flex-wrap gap-2">
                {#if row.available}
                  <Button href={`/app/system/plugins/${row.name}/${row.hash}`} variant="secondary" size="sm" aria-label={`Review code of ${row.name}`}>Review code</Button>
                {/if}
                {#if data.pages_on && row.page && row.status === "approved" && row.available}
                  <Button variant="secondary" size="sm" aria-label={`Open the page of ${row.name}`} disabled={opening !== ""} onclick={() => openPage(row.name)}>Open page</Button>
                {/if}
                {#if row.status !== "disabled"}
                  <Button variant="outline" size="sm" disabled={page.busy} aria-label={`Retire ${row.name}`} onclick={() => (retiring = row)}>Retire</Button>
                {:else if row.available}
                  <Button variant="outline" size="sm" disabled={page.busy} aria-label={`Review ${row.name} again`} onclick={() => (reopening = row)}>Review again</Button>
                {/if}
                {#if row.uploads > 0}
                  <Button variant="outline" size="sm" disabled={page.busy} aria-label={`Wipe the uploads to ${row.name}'s page`} onclick={() => (wiping = row)}>Wipe uploads ({megabytes(row.uploads)})</Button>
                {/if}
                <Button variant="destructive" size="sm" disabled={page.busy} aria-label={`Delete ${row.name}`} onclick={() => (deleting = row)}>Delete</Button>
              </div>
            </Card.Content>
          </Card.Root>
        </li>
      {/each}
    </ul>
  {/if}

  {#if data.panels.length}
    <section aria-labelledby="panels" class="mt-8">
      <h2 id="panels" class="kicker mb-3">Plugin panels</h2>
      <div class="grid gap-4 lg:grid-cols-2">
        {#each data.panels as panel (panel.plugin + "/" + panel.id)}
          <PluginPanel plugin={panel.plugin} id={panel.id} title={panel.title} />
        {/each}
      </div>
    </section>
  {/if}
{/if}

<Confirm
  bind:open={() => retiring !== null, (open) => !open && (retiring = null)}
  title={`Retire plugin ${retiring?.name}?`}
  description="Its files stay on disk, and its tools, commands and panels turn off."
  keep="Keep it"
  action="Retire plugin"
  onconfirm={() => retiring && page.write("/api/system/plugins/decide", { name: retiring.name, digest: retiring.hash, decision: "disable" })}
/>
<Confirm
  bind:open={() => stopping !== null, (open) => !open && (stopping = null)}
  title={`Stop sharing ${stopping?.plugin} in ${stopping?.chat}?`}
  description="Its button in that chat opens nothing from now on, and anyone with it open is closed out. Dom can share it again."
  keep="Keep sharing"
  action="Stop sharing"
  onconfirm={() => stopping && page.write("/api/system/plugins/stop-share", { id: stopping.id })}
/>
<Confirm
  bind:open={() => wiping !== null, (open) => !open && (wiping = null)}
  title={`Wipe the uploads to ${wiping?.name}'s page?`}
  description="Every photo and PDF people added to its page, in every chat, is deleted for good. Backups never held them."
  keep="Keep them"
  action="Wipe uploads"
  onconfirm={() => wiping && page.write("/api/system/plugins/wipe-uploads", { name: wiping.name })}
/>
<Confirm
  bind:open={() => reopening !== null, (open) => !open && (reopening = null)}
  title={`Review ${reopening?.name} again?`}
  description="It goes back to Waiting for you, unreviewed. It stays off until you read its code and approve this exact version."
  keep="Leave it off"
  action="Review again"
  destructive={false}
  onconfirm={() => reopening && page.write("/api/system/plugins/review-again", { name: reopening.name, digest: reopening.hash })}
/>
<Confirm
  bind:open={() => deleting !== null, (open) => !open && (deleting = null)}
  title={`Delete plugin ${deleting?.name}?`}
  description="Its files and database state are moved to the deletion archive before removal."
  keep="Keep it"
  action="Delete plugin"
  onconfirm={() => deleting && page.write("/api/system/plugins/delete", { name: deleting.name, expected: deleting.hash })}
/>
