<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Download from "@lucide/svelte/icons/download";
  import FileText from "@lucide/svelte/icons/file-text";
  import Image from "@lucide/svelte/icons/image";
  import Mic from "@lucide/svelte/icons/mic";
  import Video from "@lucide/svelte/icons/video";
  import { onMount } from "svelte";
  import { LibraryExtras } from "$lib/components/work/library-extras.svelte";
  import { getJSON, onWrite, type MediaFile, type MediaFiles, type MediaPart, type MediaUsage } from "$lib/api";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import Panel from "$lib/components/kit/Panel.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import LibraryTabs from "$lib/components/memory/LibraryTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Progress } from "$lib/components/ui/progress";
  import type { Destination, Tab } from "$lib/nav";
  import { shell } from "$lib/shell.svelte";

  // R9: what Dom made and kept, in one place. Media comes from the owner-only /api/media/files (same origin, so the
  // CSP's img-src and media-src 'self' allow it); the rest links to where it already lives.
  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  let files = $state<MediaFile[]>([]);
  let next = $state<string | null>(null);
  let usage = $state<MediaUsage | null>(null);
  const extras = new LibraryExtras();
  let links: HTMLDivElement;
  let failed = $state("");
  let loaded = $state(false);
  let selected = $state<string | null>(null);

  let missing = $state<Record<string, boolean>>({});
  let filter = $state("");
  const visible = $derived(files.filter(file => [file.chat, label(file), file.text].join(" ").toLocaleLowerCase().includes(filter.trim().toLocaleLowerCase())));
  let read: AbortController | undefined;
  let pages = 1;
  function clear() {
    read?.abort();
    files = [];
    selected = next = null;
    missing = {};
    loaded = false;
  }

  // Refresh loaded pages together. A late pagination response must never restore a revoked preview.
  async function load() {
    read?.abort();
    const controller = new AbortController();
    read = controller;
    // A hung poll must not keep previously authorised media on screen indefinitely.
    const deadline = setTimeout(() => {
      if (controller.signal.aborted) return;
      clear();
      failed = "Media refresh timed out";
      loaded = true;
    }, 10000);
    const fresh: MediaFile[] = [];
    let cursor: string | null = null;
    try {
      for (let i = 0; i < pages; i++) {
        const path: string = "/api/media/files" + (cursor ? "?before=" + encodeURIComponent(cursor) : "");
        const page: MediaFiles = await getJSON<MediaFiles>(path, controller.signal);
        if (controller.signal.aborted) return;
        fresh.push(...page.files);
        cursor = page.next;
        if (!cursor) break;
      }
      const previous = files.find(file => key(file) === selected);
      if (!fresh.some(file => key(file) === selected && file.stored === previous?.stored)) selected = null;
      files = fresh;
      next = cursor;
      failed = "";
    } catch (error) {
      if (controller.signal.aborted) return;
      clear();
      failed = error instanceof Error ? error.message : "Unknown error";
    } finally {
      clearTimeout(deadline);
    }
    loaded = true;
  }

  onMount(() => {
    const refresh = () => {
      clear();
      if (!document.hidden) void load();
    };
    refresh();
    window.addEventListener("focus", refresh);
    document.addEventListener("visibilitychange", refresh);
    const unsubscribe = onWrite(refresh);
    const timer = setInterval(() => { if (!document.hidden && loaded) void load(); }, 30000);
    getJSON<MediaUsage>("/api/media/usage").then((value) => (usage = value), () => (usage = null));
    return () => {
      read?.abort();
      unsubscribe();
      clearInterval(timer);
      window.removeEventListener("focus", refresh);
      document.removeEventListener("visibilitychange", refresh);
    };
  });

  $effect(() => {
    if (loaded) return extras.observe(links);
  });

  const KIND: Record<string, { label: string; icon: typeof Image }> = {
    photo: { label: "Photo", icon: Image },
    voice: { label: "Voice note", icon: Mic },
    video_note: { label: "Video note", icon: Video },
  };
  const kindOf = (file: MediaFile) => KIND[file.kind] ?? { label: file.kind, icon: FileText };
  const label = (file: MediaFile) => `${file.special ? "Special " : ""}${kindOf(file).label.toLowerCase()}`.replace(/^./, (c) => c.toUpperCase());
  const key = (file: MediaFile) => `${file.chat_id}:${file.msg_id}`;

  function unavailable(file: MediaFile) {
    missing[key(file)] = true;
    if (selected === key(file)) selected = null;
  }

  function size(bytes: number): string {
    if (bytes < 1024) return `${bytes} B`;
    if (bytes < 1024 ** 2) return `${(bytes / 1024).toFixed(0)} KB`;
    if (bytes < 1024 ** 3) return `${(bytes / 1024 ** 2).toFixed(1)} MB`;
    return `${(bytes / 1024 ** 3).toFixed(2)} GB`;
  }
  const money = (cost: number) => `$${cost.toFixed(cost < 0.1 ? 3 : 2)}`;
  // What a generation cost: free when the local studio made it; a cost not reported yet (OpenRouter can be late) says so.
  const spend = (part: Pick<MediaPart, "cost" | "pending" | "free">) =>
    part.free ? "local, free" : part.pending ? (part.cost > 0 ? `${money(part.cost)} so far, more pending` : "cost pending") : money(part.cost);
  const source = (part: MediaPart) => (part.source === "local" ? "Local studio" : `Cloud backup${part.host ? ` · ${part.host}` : ""}`);
  const lasted = (seconds: number) => (seconds < 60 ? `${seconds.toFixed(1)} s` : `${Math.floor(seconds / 60)} min ${Math.round(seconds % 60)} s`);
  const when = (at: string) => new Date(at).toLocaleString("en-GB", { dateStyle: "medium", timeStyle: "short" });
  const taskFiles = $derived((extras.own?.tasks ?? []).filter((task) => task.files.length));
  // Build nights that ended done, re-checked and kept: Dom's finished pieces.
  const pieces = $derived((extras.own?.tasks ?? []).filter((task) => task.build?.piece));
  const fileUrl = (task: { id: string }, name: string) => `/api/work/own/${task.id}/files/${encodeURIComponent(name)}`;
</script>

<PageHeader kicker={tab.label} title={destination.label} />
<LibraryTabs {destination} {tab} />

{#if usage}
  <section aria-labelledby="library-disk" class="mb-5 rounded-xl border bg-surface p-4">
    <div class="flex flex-wrap items-baseline justify-between gap-2">
      <h2 id="library-disk" class="flex items-center gap-1 font-medium">
        Disk use
        <InfoGlyph label="About disk use">
          Dom keeps what he sends up to this size. Past it, the oldest files leave the disk; Telegram still has them, so
          they open from there.
        </InfoGlyph>
      </h2>
      <p class="text-sm text-muted-foreground">
        <span class="font-mono">{size(usage.bytes)}</span>{#if usage.cap_bytes > 0}{" "}of <span class="font-mono">{size(usage.cap_bytes)}</span>{/if}
        · {usage.files} {usage.files === 1 ? "file" : "files"}
      </p>
    </div>
    {#if usage.cap_bytes > 0}
      <Progress class="mt-3" value={Math.min(usage.bytes, usage.cap_bytes)} max={usage.cap_bytes} aria-label="Disk use against the cap" />
    {:else}
      <p class="mt-2 text-sm text-muted-foreground">Keeping is off: the cap is 0, so new media stays only in Telegram.</p>
    {/if}
  </section>
{/if}

<section aria-labelledby="library-media" class="mb-8">
  <h2 id="library-media" class="mb-3 text-lg font-semibold">Media Dom sent</h2>
  {#if !loaded}
    <Skeleton shape="panels" count={3} label="Loading the library…" />
  {:else if failed && files.length === 0}
    <StatusNote tone="error" title="Couldn't load the library" detail={`Dom's dashboard answered: ${failed}.`}>
      <Button variant="outline" onclick={load}>Try again</Button>
    </StatusNote>
  {:else if files.length === 0}
    <StatusNote title="Nothing kept yet" detail="Photos, voice notes and video notes Dom sends show here." />
  {:else}
    <Panel id="media-results" title="Media" count={visible.length} what="shown">
      <input type="search" aria-label="Filter media" placeholder="Find media…" bind:value={filter} class="my-3 min-h-11 w-full rounded-xl border px-3" />
      <ul class="grid grid-cols-2 gap-3 pb-3 sm:grid-cols-3">
        {#each visible as file (key(file))}
          {@const meta = kindOf(file)}
          <li class="min-w-0 [overflow-wrap:anywhere]" class:col-span-full={selected === key(file)}>
            <button class="grid w-full gap-1 rounded-xl border p-2 text-left hover:bg-raised" disabled={missing[key(file)]} aria-expanded={selected === key(file)}
              onclick={() => (selected = selected === key(file) ? null : key(file))}>
              {#if missing[key(file)]}
                <span class="py-4">Media unavailable</span>
              {:else if file.stored && file.kind === "photo" && selected !== key(file)}
                <img src={file.url} onerror={() => unavailable(file)} alt={file.text || label(file) + " in " + file.chat} loading="lazy" class="aspect-video w-full rounded-lg object-cover" />
              {:else}
                <meta.icon aria-hidden="true" class="my-3 size-6" />
              {/if}
              <strong>{label(file)} · {file.chat}</strong>
              <span class="text-meta text-muted-foreground">{file.text || when(file.at)}</span>
              {#if !file.stored}<span class="text-meta">No local preview</span>{/if}
            </button>
            {#if selected === key(file) && !missing[key(file)]}
              <div class="grid min-w-0 grid-cols-1 gap-4 py-4">
                {#if file.kind === "photo"}
                  <img src={file.url} onerror={() => unavailable(file)} alt={file.text || "A photo Dom sent"} class="max-h-96 w-full rounded-lg border bg-raised object-contain" />
                {:else if file.kind === "voice"}
                  <audio controls preload="none" src={file.url} onerror={() => unavailable(file)} class="w-full" aria-label={`Voice note in ${file.chat}`}></audio>
                {:else if file.kind === "video_note"}
                  <!-- svelte-ignore a11y_media_has_caption -->
                  <video controls preload="metadata" src={file.url} onerror={() => unavailable(file)} class="aspect-square max-h-80 max-w-full rounded-full border bg-raised object-cover" aria-label={`Video note in ${file.chat}`}></video>
                {/if}
                <dl class="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 text-body">
                  {#if file.text}<dt class="text-muted-foreground">Scene</dt><dd class="break-words">{file.text}</dd>{/if}
                  <dt class="text-muted-foreground">Chat</dt><dd>{file.chat}</dd>
                  <dt class="text-muted-foreground">Sent</dt><dd>{when(file.at)}</dd>
                  {#if file.bytes}<dt class="text-muted-foreground">Size</dt><dd class="font-mono">{size(file.bytes)}</dd>{/if}
                </dl>
                {#if file.made}
                  {@const made = file.made}
                  <dl aria-label="How it was made" class="grid grid-cols-[auto_minmax(0,1fr)] gap-x-4 gap-y-1.5 border-t pt-3 text-body">
                    <dt class="text-muted-foreground">Made by</dt><dd>{source(made)}</dd>
                    <dt class="text-muted-foreground">Model</dt><dd class="font-mono break-all">{made.model}</dd>
                    {#if made.outfit}<dt class="text-muted-foreground">Outfit</dt><dd>{made.outfit}</dd>{/if}
                    {#if made.preset}<dt class="text-muted-foreground">Preset</dt><dd>{made.preset}</dd>{/if}
                    {#if made.duration}<dt class="text-muted-foreground">Length</dt><dd>{lasted(made.duration)}</dd>{/if}
                    {#if made.seconds}<dt class="text-muted-foreground">Took</dt><dd>{lasted(made.seconds)}</dd>{/if}
                    {#if made.redo}
                      <dt class="text-muted-foreground">Redone</dt>
                      <dd>Once, after looking; the {made.redo.kept} try was sent · {spend(made.redo)}</dd>
                    {/if}
                    {#if made.voice}
                      <dt class="text-muted-foreground">Voice</dt>
                      <dd><span class="font-mono break-all">{made.voice.model}</span> · {source(made.voice)} · {spend(made.voice)}</dd>
                    {/if}
                    {#if made.still}
                      <dt class="text-muted-foreground">Still</dt>
                      <dd>
                        <span class="font-mono break-all">{made.still.model}</span> · {source(made.still)} · {spend(made.still)}
                        {#if made.still.redo} · redone, the {made.still.redo.kept} try was used · {spend(made.still.redo)}{/if}
                        {#if file.still_url}· <a href={file.still_url} target="_blank" rel="noopener" class="font-medium text-signal-strong underline underline-offset-2">open</a>{/if}
                      </dd>
                    {/if}
                    <dt class="text-muted-foreground">Cost</dt><dd class="font-medium">{spend(made)}</dd>
                  </dl>
                {/if}
                {#if !file.stored}
                  <p class="text-sm text-muted-foreground">No longer on disk: it opens from Telegram.</p>
                {/if}
                <div>
                  <Button variant="outline" size="sm" href={file.url} download>
                    <Download data-icon="inline-start" aria-hidden="true" /> Download
                  </Button>
                </div>
              </div>
            {/if}
          </li>
        {:else}
          <li class="col-span-full">No matching media.</li>
        {/each}
      </ul>
      {#if next}<Button variant="outline" onclick={() => { pages++; void load(); }}>More media</Button>{/if}
    </Panel>
  {/if}
</section>

<div bind:this={links} class="grid gap-4 md:grid-cols-2">
  {#if pieces.length}
    <Card.Root aria-labelledby="library-pieces" class="md:col-span-2">
      <Card.Header>
        <Card.Title id="library-pieces" class="flex items-center gap-1 text-lg">
          Finished pieces
          <InfoGlyph label="About finished pieces">
            Things Dom built on his own build nights. Each passed his checks twice on the same commit; the download is
            that commit's files. The README is his own words, not checked.
          </InfoGlyph>
        </Card.Title>
      </Card.Header>
      <Card.Content>
        <ul class="grid gap-4 md:grid-cols-2">
          {#each pieces as task (task.id)}
            {@const piece = task.build!.piece!}
            {@const shot = task.files.find((name) => name.endsWith(".png"))}
            <li class="grid gap-2 rounded-lg border bg-raised/40 p-3">
              {#if shot}
                <a href={fileUrl(task, shot)} target="_blank" rel="noopener" class="block">
                  <img src={fileUrl(task, shot)} alt={`Screenshot of ${task.goal}`} loading="lazy" class="max-h-48 w-full rounded-md border object-cover object-top" />
                </a>
              {/if}
              <p class="text-sm font-medium">{task.goal}</p>
              <p class="font-mono text-meta text-muted-foreground">{task.build!.project}</p>
              {#if piece.readme}
                <p class="max-h-40 overflow-auto text-sm wrap-anywhere whitespace-pre-wrap text-muted-foreground">{piece.readme}</p>
              {/if}
              <div class="flex flex-wrap gap-x-4 gap-y-1 text-sm">
                <a href={fileUrl(task, piece.archive)} download class="inline-flex items-center gap-1.5 font-medium text-signal-strong underline underline-offset-2">
                  <Download class="size-3.5" aria-hidden="true" /> Download
                </a>
                <a href={`/app/work/own-work?own=${task.id}`} class="text-signal-strong underline underline-offset-2">Receipt</a>
              </div>
            </li>
          {/each}
        </ul>
      </Card.Content>
    </Card.Root>
  {/if}
  <Card.Root aria-labelledby="library-own-files" class="md:col-span-2">
    <Card.Header>
      <Card.Title id="library-own-files" class="text-lg">Dom's own files</Card.Title>
    </Card.Header>
    <Card.Content class="grid gap-2 text-sm">
      <p class="text-muted-foreground">Read them where they live; nothing is copied here.</p>
      <ul class="flex flex-wrap gap-x-5 gap-y-1">
        <li><a href="/app/memory?file=SOUL.md" class="font-medium text-signal-strong underline underline-offset-2">SOUL.md</a> <span class="text-muted-foreground">who he is</span></li>
        {#if shell.layered}
          <li><a href="/app/memory" class="font-medium text-signal-strong underline underline-offset-2">Memory</a> <span class="text-muted-foreground">what he remembers</span></li>
        {:else}
          <li><a href="/app/memory?file=memory/MEMORY.md" class="font-medium text-signal-strong underline underline-offset-2">MEMORY.md</a> <span class="text-muted-foreground">what he remembers</span></li>
        {/if}
        <li><a href="/app/work/own-work" class="font-medium text-signal-strong underline underline-offset-2">Skills</a> <span class="text-muted-foreground">procedures he learned</span></li>
      </ul>
    </Card.Content>
  </Card.Root>

  <Card.Root aria-labelledby="library-task-files">
    <Card.Header>
      <Card.Title id="library-task-files" class="text-lg">Files from Dom's own work</Card.Title>
    </Card.Header>
    <Card.Content>
      {#if extras.own === undefined}
        <p class="text-sm text-muted-foreground">Loading files…</p>
      {:else if !extras.own}
        <a class="text-sm underline" href="/app/work/own-work">Open Dom’s own work</a>
      {:else if taskFiles.length}
        <ul class="grid gap-3">
          {#each taskFiles as task (task.id)}
            <li>
              <p class="text-sm font-medium">{task.goal}</p>
              <ul class="mt-1 flex flex-wrap gap-2">
                {#each task.files as name (name)}
                  {@const url = `/api/work/own/${task.id}/files/${encodeURIComponent(name)}`}
                  <li>
                    <a href={url} target="_blank" rel="noopener" class="flex items-center gap-2 rounded-lg border bg-raised/40 p-1.5 pr-3 text-sm hover:bg-raised">
                      {#if /\.(png|jpe?g|webp)$/i.test(name)}
                        <img src={url} alt="" loading="lazy" class="size-9 rounded-md object-cover" />
                      {:else if name.endsWith(".tar.gz")}
                        <Download class="size-4 text-muted-foreground" aria-hidden="true" />
                      {:else}
                        <FileText class="size-4 text-muted-foreground" aria-hidden="true" />
                      {/if}
                      <span class="font-mono break-all">{name}</span>
                    </a>
                  </li>
                {/each}
              </ul>
            </li>
          {/each}
        </ul>
      {:else}
        <p class="text-sm text-muted-foreground">Dom's own tasks haven't saved any files yet.</p>
      {/if}
    </Card.Content>
  </Card.Root>

  <Card.Root aria-labelledby="library-docs">
    <Card.Header>
      <Card.Title id="library-docs" class="text-lg">Briefs and exports</Card.Title>
    </Card.Header>
    <Card.Content class="grid gap-3 text-sm">
      <p>
        {#if extras.briefCount !== null}{extras.briefCount} {extras.briefCount === 1 ? "brief" : "briefs"} for a coding agent.{:else}Briefs for a coding agent.{/if}
        <a href="/app/work/briefs" class="font-medium text-signal-strong underline underline-offset-2">Open briefs</a>
      </p>
      <p class="flex flex-wrap items-center gap-2">
        Everything Dom remembers, as a zip.
        <Button variant="outline" size="sm" href="/api/memory/export/dom-memory.zip" download>
          <Download data-icon="inline-start" aria-hidden="true" /> Export memory
        </Button>
      </p>
    </Card.Content>
  </Card.Root>
</div>
