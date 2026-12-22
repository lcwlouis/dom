<script lang="ts">
  import ArrowLeft from "@lucide/svelte/icons/arrow-left";
  import Copy from "@lucide/svelte/icons/copy";
  import Download from "@lucide/svelte/icons/download";
  import History from "@lucide/svelte/icons/history";
  import Pencil from "@lucide/svelte/icons/pencil";
  import Trash from "@lucide/svelte/icons/trash-2";
  import { onMount, tick } from "svelte";
  import { ApiError, getJSON, send } from "$lib/api";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import Code from "$lib/components/code/Code.svelte";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Markdown from "$lib/components/markdown/Markdown.svelte";
  import DiffLines from "$lib/components/memory/DiffLines.svelte";
  import { guardDraft } from "$lib/components/memory/draft";
  import { Button } from "$lib/components/ui/button";
  import { toast } from "$lib/toast.svelte";
  import { byline, changes, conversation, download, kind, path, validId, validVersion, type Card, type Document } from "./artifacts";

  // Each selected version mounts a fresh reader. Late responses belong only to this instance.
  let { id, version, prominent = false, chat = false, onversion, onclose, onreply }: {
    id: string; version: number | null; prominent?: boolean; chat?: boolean;
    onversion: (card: Card) => void; onclose: () => void; onreply?: (card: Card) => void;
  } = $props();

  let doc = $state<Document | null>(null);
  let unavailable = $state(false);
  const refreshError = "Couldn’t check this version. Try again.";
  let refreshFailed = $state(false);
  let failure = $state("");
  let mode = $state<"preview" | "source" | "edit" | "history" | "compare" | "restore" | "delete">("preview");
  let draft = $state("");
  let busy = $state(false);
  let conflict = $state<Document | null>(null);
  let other = $state<number>(0);
  let compared = $state<Document | null>(null);
  let closeButton = $state<HTMLElement | null>(null);
  let footerAction = $state<HTMLElement | null>(null);
  let question = $state<HTMLParagraphElement | null>(null);
  const history = $derived(doc ? [...doc.history].sort((a, b) => b.version - a.version) : []);
  const dirty = $derived(mode === "edit" && !!doc && draft !== doc.body);
  const tooLarge = $derived(new TextEncoder().encode(draft).length > 128 * 1024);
  const controller = new AbortController();
  let operation: { input: string; id: string } | undefined;

  function lostAccess() {
    stopCheck();
    controller.abort();
    doc = conflict = compared = null;
    draft = failure = "";
    operation = undefined;
    unavailable = true;
  }

  async function read(v: number | null, signal = controller.signal) {
    const result = await getJSON<Document>(path(id) + (v === null ? "" : "?version=" + v), signal);
    if (result.id !== id || (v !== null && result.version !== v)) throw new Error("Version mismatch");
    return result;
  }

  async function checkVersion(pinned: Document, signal = controller.signal) {
    const update = await getJSON<Omit<Document, "body">>(path(id) + "?version=" + pinned.version + "&metadata=true", signal);
    if (update.id !== pinned.id || update.version !== pinned.version) throw new Error("Version mismatch");
    return { ...update, body: pinned.body };
  }

  let flight: AbortController | null = null;
  function stopCheck() {
    flight?.abort();
    flight = null;
  }

  async function load() {
    if (document.hidden) return stopCheck();
    if (busy || flight || controller.signal.aborted) return;
    if (!validId(id) || (version !== null && !validVersion(version))) return lostAccess();
    const checking = flight = new AbortController();
    const timer = setTimeout(() => checking.abort(), 45_000);
    try {
      const result = doc ? await checkVersion(doc, checking.signal) : await read(version, checking.signal);
      if (flight !== checking) return;
      refreshFailed = false;
      // Keep a pending edit or confirmation bound to its original base.
      if (!["edit", "restore", "delete"].includes(mode)) doc = result;
    } catch (error) {
      if (flight !== checking) return;
      if (error instanceof Error && /^(401|403|404)\b/.test(error.message)) return lostAccess();
      refreshFailed = true;
    } finally {
      clearTimeout(timer);
      if (flight === checking) flight = null;
    }
  }

  onMount(() => {
    if (chat) closeButton?.focus({ preventScroll: true });
    void load();
    const refresh = setInterval(load, 30_000);
    document.addEventListener("visibilitychange", load);
    return () => {
      stopCheck();
      controller.abort();
      clearInterval(refresh);
      document.removeEventListener("visibilitychange", load);
    };
  });

  $effect(() => { if (dirty) return guardDraft(); });
  $effect(() => {
    // A version is immutable. Refreshing its history must not blank the comparison.
    if (mode !== "compare" || unavailable) return;
    const abort = new AbortController();
    compared = null;
    failure = "";
    read(other, abort.signal).then(result => {
      if (!abort.signal.aborted && !controller.signal.aborted) compared = result;
    }).catch(error => {
      if (abort.signal.aborted) return;
      if (error instanceof Error && /^(401|403|404)\b/.test(error.message)) lostAccess();
      else failure = "Couldn’t load the comparison.";
    });
    return () => abort.abort();
  });

  function leave() {
    if (!busy && (!dirty || window.confirm("Discard unsaved changes?"))) onclose();
  }

  async function confirmAction(action: "restore" | "delete") {
    mode = action;
    await tick();
    // The footer can be many screens below the prompt. Focus the question, never the destructive action.
    question?.focus({ preventScroll: true });
    question?.scrollIntoView({ block: "center" });
  }

  async function cancel() {
    if (dirty && !window.confirm("Discard unsaved changes?")) return;
    const returnToFooter = !conflict && (mode === "restore" || mode === "delete");
    if (conflict) onversion(conflict);
    mode = "preview";
    failure = draft = "";
    conflict = null;
    operation = undefined;
    if (returnToFooter) {
      await tick();
      footerAction?.focus();
    }
  }

  async function write(action: "edit" | "restore" | "delete") {
    if (!doc || busy) return;
    stopCheck();
    busy = true;
    failure = "";
    const base_version = conflict?.version ?? doc.current_version;
    const data = { base_version, ...(action === "edit" ? { body: draft } : { version: doc.version }) };
    const input = JSON.stringify(data);
    // A retry after a lost response must replay the same operation, even for restore.
    if (operation?.input !== input) {
      operation = { input, id: Array.from(crypto.getRandomValues(new Uint8Array(16)), b => b.toString(16).padStart(2, "0")).join("") };
    }
    try {
      const result = await send<Document>(path(id) + "/" + action,
        action === "delete" ? { base_version } : { ...data, operation_id: operation.id }, { quiet: true });
      if (controller.signal.aborted) return;
      if (action === "delete") {
        lostAccess();
        onclose();
        toast.show("ok", "Artifact deleted.");
      } else {
        mode = "preview";
        onversion(result);
        toast.show("ok", "Saved v" + result.version + ".");
      }
    } catch (error) {
      if (controller.signal.aborted) return;
      if (error instanceof ApiError && [401, 404].includes(error.status)) return lostAccess();
      if (error instanceof ApiError && error.status === 403) {
        // Refusing this write need not revoke read access. Session expiry is handled by the API client.
        try {
          await checkVersion(doc);
        } catch (check) {
          if (check instanceof Error && /^(401|403|404)\b/.test(check.message)) return lostAccess();
        }
        failure = action === "edit" ? "Save was refused. Copy your draft or try again." : "Change refused. Try again.";
        return;
      }
      if (error instanceof ApiError && error.status === 409) {
        try {
          const latest = await read(null);
          if (!controller.signal.aborted) conflict = latest;
        } catch (refreshError) {
          if (refreshError instanceof Error && /^(401|403|404)\b/.test(refreshError.message)) return lostAccess();
          failure = "A newer version exists. Couldn’t load it yet. Try again.";
        }
      } else {
        failure = error instanceof ApiError && !error.lost ? error.message : "No confirmation received. Check your connection and try again.";
      }
    } finally {
      busy = false;
    }
  }

  async function copy(text: string) {
    try {
      await navigator.clipboard.writeText(text);
      toast.show("ok", "Source copied.");
    } catch {
      toast.show("error", "Couldn’t copy. Select the source to copy it.");
    }
  }
</script>

<section data-artifact-reader aria-label="Artifact reader"
  class={["min-w-0 rounded-2xl border bg-surface text-body [overflow-wrap:anywhere]", chat && "h-full overflow-y-auto overscroll-contain"]}>
  <div class="flex flex-wrap items-center justify-between gap-1 border-b p-2">
    <Button bind:ref={closeButton} variant="ghost" size="sm" onclick={leave} disabled={busy}><ArrowLeft />{chat ? "Back to chat" : "All artifacts"}</Button>
    {#if doc}
      <div class="flex gap-1">
        <IconButton label="Copy source" icon={Copy} onclick={() => doc && copy(doc.body)} />
        <Button href={download(doc)} variant={prominent ? "default" : "outline"} size="sm"><Download />Download v{doc.version}</Button>
      </div>
    {/if}
  </div>
  {#if unavailable}
    <StatusNote class="m-4" title="Artifact unavailable" detail="This version was deleted or you don’t have access." />
  {:else if !doc}
    {#if refreshFailed}
      <StatusNote class="m-4" title={refreshError} tone="error"><Button onclick={load}>Try again</Button></StatusNote>
    {:else}
      <Skeleton shape="lines" class="p-5" label="Opening artifact…" />
    {/if}
  {:else}
    {@const item = doc}
    {@const latest = item.current_version === item.version}
    <header class="grid gap-2 px-4 py-3">
      <div class="flex items-start justify-between gap-2">
        <h2 class="min-w-0 text-title font-semibold tracking-tight">{item.title}</h2>
        {#if !latest && !["restore", "delete"].includes(mode)}
          <Button variant="secondary" size="sm" onclick={() => onversion({ ...item, version: item.current_version })}>Latest v{item.current_version}</Button>
        {/if}
      </div>
      <p class="text-caption text-muted-foreground">{kind(item)} · v{item.version} · {byline(item)}</p>
      {#if mode === "edit" || mode === "restore" || mode === "delete"}
        {#if conflict}
          <div role="alert" class="grid gap-2 rounded-xl border bg-raised p-3 text-meta">
            <p><strong>v{conflict.version} was saved elsewhere.</strong> {mode === "edit" ? "Your draft is still below. Review the latest source before saving." : "Review it before trying again."}</p>
            <pre class="max-h-40 overflow-auto whitespace-pre-wrap">{conflict.body}</pre>
          </div>
        {/if}
        {#if mode === "edit"}
          <textarea aria-label="Artifact source" class="min-h-64 w-full rounded-xl border bg-raised p-3 font-mono text-body" bind:value={draft} disabled={busy} spellcheck="false"></textarea>
          {#if tooLarge}<p role="alert" class="text-meta text-coral">Source exceeds 128 KiB in UTF-8.</p>{/if}
        {:else if mode === "delete"}
          <p tabindex="-1" bind:this={question}>Delete this artifact and all its versions? This can’t be undone. Downloads and backup copies may remain.</p>
        {:else}
          <p tabindex="-1" bind:this={question}>Restore v{item.version} as a new version? Existing versions will remain in history.</p>
        {/if}
        <div class="flex flex-wrap gap-2">
          {#if mode === "edit"}
            <Button disabled={busy || !dirty || tooLarge || !draft.trim()} onclick={() => write("edit")}>
              {conflict ? "Save mine as v" + (conflict.version + 1) : "Save version"}
            </Button>
            {#if dirty}<Button variant="outline" disabled={busy} onclick={() => copy(draft)}><Copy />Copy draft</Button>{/if}
          {:else if !conflict && mode === "delete"}
            <Button disabled={busy} variant="destructive-solid" onclick={() => write("delete")}>Delete all versions</Button>
          {:else if !conflict}
            <Button disabled={busy} onclick={() => write("restore")}>Create v{item.current_version + 1}</Button>
          {/if}
          <Button disabled={busy} variant="outline" onclick={cancel}>{conflict ? "View latest" : "Cancel"}</Button>
        </div>
      {:else}
        <div class="flex flex-wrap items-center gap-1">
          {#if mode !== "preview"}
            <Button size="sm" variant="outline" onclick={cancel}>{item.kind === "markdown" ? "Preview" : "Code"}</Button>
          {/if}
          {#if item.kind === "markdown" && mode !== "source"}
            <Button size="sm" variant="outline" onclick={() => mode = "source"}>Source</Button>
          {/if}
          <Button size="sm" variant={mode === "history" ? "secondary" : "outline"} onclick={() => mode = "history"}><History />History</Button>
          {#if history.length > 1}
            <Button size="sm" variant={mode === "compare" ? "secondary" : "outline"} onclick={() => {
              other = latest ? item.version - 1 : item.current_version;
              mode = "compare";
            }}>Compare</Button>
          {/if}
          {#if latest}
            <Button size="sm" variant="secondary" onclick={() => { draft = item.body; mode = "edit"; }}><Pencil />Edit</Button>
          {/if}
        </div>
      {/if}
      {#if failure}<p role="alert" class="text-meta text-coral">{failure}</p>{/if}
      {#if refreshFailed}<p role="alert" class="text-meta text-coral">{refreshError}</p>{/if}
    </header>
    {#if mode !== "edit"}
      <div class="min-w-0 border-t p-4 sm:p-5">
        {#if mode === "history"}
          <ul class="divide-y">
            {#each history as entry (entry.version)}
              <li>
                <button class="flex w-full items-center gap-3 rounded-lg px-2 py-3 text-left text-meta hover:bg-raised disabled:bg-tint"
                  disabled={item.version === entry.version} onclick={() => onversion({ ...item, version: entry.version })}>
                  <strong>v{entry.version}</strong> {byline(entry)}
                  {#if entry.version === item.current_version}<span class="ml-auto text-caption text-signal-strong">Latest</span>{/if}
                </button>
              </li>
            {/each}
          </ul>
        {:else if mode === "compare"}
          <div class="mb-3 flex flex-wrap items-center gap-2 text-meta">
            Compare v{item.version} with
            <NativeSelect size="sm" aria-label="Other version" bind:value={other}>
              {#each history as entry (entry.version)}
                {#if entry.version !== item.version}<option value={entry.version}>v{entry.version}</option>{/if}
              {/each}
            </NativeSelect>
          </div>
          {#if compared}
            {@const [from, to] = item.version > compared.version ? [compared, item] : [item, compared]}
            {@const lines = changes(from.body, to.body)}
            <p class="mb-3 text-caption text-muted-foreground">v{from.version} → v{to.version}</p>
            {#if lines.length}<DiffLines all {lines} label="Version changes" />{:else}<p>No changes to the source.</p>{/if}
          {:else if !failure}<Skeleton shape="lines" label="Comparing versions…" />{/if}
        {:else if mode === "source"}
          <pre class="whitespace-pre-wrap font-mono text-meta">{item.body}</pre>
        {:else if item.kind === "code"}
          <Code text={item.body} language={item.language} focusable class="overflow-auto text-meta" />
        {:else}
          <svelte:boundary>
            <Markdown text={item.body} inertLinks />
            {#snippet failed()}<pre class="whitespace-pre-wrap text-meta">{item.body}</pre>{/snippet}
          </svelte:boundary>
        {/if}
      </div>
    {/if}
    {#if !["edit", "restore", "delete"].includes(mode)}
      <footer class="flex flex-wrap items-center justify-between gap-2 border-t p-3">
        {#if !chat}<Button size="sm" variant="ghost" href={conversation(item)}>Conversation</Button>
        {:else if latest && onreply}
          <Button size="sm" variant="ghost" onclick={() => onreply?.({ id, version: item.version, title: item.title })}>Ask Dom to revise</Button>
        {/if}
        {#if latest}
          <IconButton bind:ref={footerAction} label="Delete artifact" icon={Trash} class="ml-auto" onclick={() => confirmAction("delete")} />
        {:else}
          <Button bind:ref={footerAction} size="sm" variant="secondary" class="ml-auto" onclick={() => confirmAction("restore")}>Restore v{item.version}</Button>
        {/if}
      </footer>
    {/if}
  {/if}
</section>
