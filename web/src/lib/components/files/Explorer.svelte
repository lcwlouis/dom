<script lang="ts">
  import { tick, type Snippet } from "svelte";
  import { MediaQuery } from "svelte/reactivity";
  import ArrowLeft from "@lucide/svelte/icons/arrow-left";
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import Download from "@lucide/svelte/icons/download";
  import FileCode from "@lucide/svelte/icons/file-code";
  import FileImage from "@lucide/svelte/icons/file-image";
  import FileText from "@lucide/svelte/icons/file-text";
  import Folder from "@lucide/svelte/icons/folder";
  import FolderOpen from "@lucide/svelte/icons/folder-open";
  import HardDrive from "@lucide/svelte/icons/hard-drive";
  import House from "@lucide/svelte/icons/house";
  import Monitor from "@lucide/svelte/icons/monitor";
  import PanelsTopLeft from "@lucide/svelte/icons/panels-top-left";
  import RefreshCw from "@lucide/svelte/icons/refresh-cw";
  import * as Drawer from "$lib/components/ui/sheet";
  import PanelLeft from "@lucide/svelte/icons/panel-left";
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import Copy from "@lucide/svelte/icons/copy";
  import { toast } from "$lib/toast.svelte";
  import Sheet from "@lucide/svelte/icons/sheet";
  import Trash2 from "@lucide/svelte/icons/trash-2";
  import Upload from "@lucide/svelte/icons/upload";
  import X from "@lucide/svelte/icons/x";
  import Markdown from "$lib/components/markdown/Markdown.svelte";
  import Code from "$lib/components/code/Code.svelte";
  import Pages from "$lib/components/files/Pages.svelte";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import GuestFiles from "$lib/components/work/GuestFiles.svelte";
  import { Button } from "$lib/components/ui/button";
  import { AREAS, size, when, type Area, type Listing, type Entry, type Preview } from "./files";

  let {
    area, path, folders, listing, selected, preview, previewFailed, pending, previewPending, busy,
    failed, project, switchArea, collapse, open, load, raw, retry, more, remove, upload, closeFile,
  }: {
    area: Area; path: string; folders: ReadonlyMap<string, Listing>; listing: Listing | null;
    selected: string | null; preview: Preview | null; previewFailed: string;
    pending: boolean; previewPending: boolean; busy: boolean; failed: string;
    project: Snippet; switchArea: (id: Area) => void; collapse: (rel: string) => void;
    open: (entry: Entry, parent?: string) => void; load: (path: string) => void;
    raw: (rel: string, download?: boolean) => string; retry: () => void; more: () => void;
    remove: (rel: string) => void; upload: () => void; closeFile: () => void;
  } = $props();

  const wide = new MediaQuery("(min-width: 768px)");
  const icons = { workspace: HardDrive, projects: PanelsTopLeft, home: House, guest: Monitor };
  const location = $derived(AREAS.find(item => item.id === area)!);
  const crumbs = $derived(path ? path.split("/") : []);
  const file = $derived(selected?.split("/").at(-1));
  const parent = (rel: string) => rel.split("/").slice(0, -1).join("/");
  const join = (dir: string, name: string) => dir ? dir + "/" + name : name;

  function fileIcon(name: string) {
    const ext = name.split(".").at(-1)?.toLowerCase();
    if (["png", "jpg", "jpeg", "webp", "gif"].includes(ext ?? "")) return FileImage;
    if (["csv", "tsv", "xlsx"].includes(ext ?? "")) return Sheet;
    if (["ts", "js", "json", "py", "html", "css", "toml", "yaml", "sh"].includes(ext ?? "")) return FileCode;
    return FileText;
  }

  let tree = $state<HTMLUListElement>();
  let pane = $state<HTMLDivElement>();
  let wrap = $state(true);
  const markdown = $derived(/\.(md|markdown|mdown)$/i.test(file ?? ""));
  let source = $state(false);
  $effect(() => {
    void area; void selected;
    source = false;
  });
  let brokenImage = $state(false);
  let rootClosed = $state(false);
  let drawer = $state(false);
  let crumbsBar = $state<HTMLElement>();
  $effect(() => {
    if (wide.current) drawer = false;
  });
  $effect(() => {
    void path;
    void selected;
    if (crumbsBar) crumbsBar.scrollLeft = crumbsBar.scrollWidth;
  });

  async function copyPreview(text: string) {
    try {
      await navigator.clipboard.writeText(text);
      toast.show("ok", "Copied preview.");
    } catch {
      toast.show("error", "Couldn't copy the preview. Select the text to copy it.");
    }
  }
  // Navigation resets the reading position. Fetching more of the same file leaves it alone.
  $effect(() => {
    void area; void path; void selected;
    pane?.scrollTo(0, 0);
    brokenImage = false;
    rootClosed = false;
    if (!wide.current && pane && pane.getBoundingClientRect().top < 0) {
      pane.closest(".explorer")?.scrollIntoView({block:"start"});
    }
  });

  async function back() {
    const old = file;
    closeFile();
    await tick();
    const rows = wide.current ? tree : pane;
    if (!rows) return;
    Array.from(rows.querySelectorAll<HTMLButtonElement>("button[data-file]"))
      .find(row => row.dataset.file === old && (!wide.current || row.dataset.parent === path))?.focus();
  }

  function move(event: KeyboardEvent) {
    const node = event.currentTarget as HTMLButtonElement;
    if (!tree) return;
    const buttons = Array.from(tree.querySelectorAll("button"));
    const i = buttons.indexOf(node);
    const expanded = node.getAttribute("aria-expanded");
    let to: HTMLButtonElement | undefined;
    switch (event.key) {
      case "ArrowDown": to = buttons[i + 1]; break;
      case "ArrowUp": to = buttons[i - 1]; break;
      case "Home": to = buttons[0]; break;
      case "End": to = buttons.at(-1); break;
      case "ArrowRight":
        if (expanded === "false") node.click();
        else if (expanded === "true") to = node.nextElementSibling?.querySelector("button") ?? undefined;
        break;
      case "ArrowLeft":
        if (expanded === "true") node.click();
        else to = node.closest("ul")?.parentElement?.querySelector(":scope > button") ?? undefined;
        break;
      default: return;
    }
    event.preventDefault();
    to?.focus();
  }
</script>

{#snippet icon(entry: Entry, expanded = false)}
  {@const Glyph = entry.kind === "dir" ? (expanded ? FolderOpen : Folder) : fileIcon(entry.name)}
  <Glyph aria-hidden="true" class={entry.kind === "dir" ? "size-4 shrink-0 text-signal" : "size-4 shrink-0 text-muted-foreground"} />
{/snippet}

{#snippet branch(dir: string, listing: Listing)}
  <ul class="ml-4 border-l pl-1">
    {#each listing.entries as entry (entry.name)}
      {@const rel = join(dir, entry.name)}
      {@const folder = entry.kind === "dir"}
      {@const child = folder ? folders.get(rel) : undefined}
      <li>
        <button type="button" class="node" title={entry.name}
          data-dir={folder ? rel : undefined} data-file={folder ? undefined : entry.name} data-parent={dir}
          aria-expanded={folder ? !!child : undefined}
          aria-current={(selected ?? path) === rel ? "true" : undefined}
          onkeydown={move} onclick={() => {
            if (child) collapse(rel);
            else open(entry, dir);
            if (!folder) drawer = false;
          }}>
          {#if folder}<ChevronRight class={child ? "size-3 shrink-0 rotate-90" : "size-3 shrink-0"} aria-hidden="true" />
          {:else}<span class="w-3 shrink-0"></span>{/if}
          {@render icon(entry, !!child)}
          <span class="truncate">{entry.name}</span>
        </button>
        {#if child}{@render branch(rel, child)}{/if}
      </li>
    {:else}
      <li class="px-4 py-1 text-xs text-muted-foreground">Empty folder</li>
    {/each}
    {#if listing.truncated}<li class="p-2 text-xs">First {listing.entries.length} entries only</li>{/if}
  </ul>
{/snippet}

{#snippet roots()}
  <ul bind:this={tree} class="min-h-0 flex-1 overflow-auto p-2">
    {#each AREAS as item (item.id)}
      {@const active = area === item.id}
      {@const Glyph = icons[item.id]}
      {@const root = active && !rootClosed ? folders.get("") : undefined}
      <li>
        <button type="button" class="node font-medium" aria-pressed={active}
          aria-expanded={item.id === "guest" ? undefined : !!root}
          aria-current={active && !selected && !path ? "true" : undefined}
          onkeydown={move} onclick={() => {
            if (!active) switchArea(item.id);
            else if (item.id !== "guest") {
              if (path || selected || failed) load("");
              else rootClosed = !rootClosed;
            }
            if (item.id === "guest") drawer = false;
          }}>
          <ChevronRight class={root ? "size-3 shrink-0 rotate-90" : "size-3 shrink-0"} aria-hidden="true" />
          <Glyph class="size-4 shrink-0 text-signal" aria-hidden="true" />{item.label}
        </button>
        {#if root}{@render branch("", root)}{/if}
      </li>
    {/each}
  </ul>
{/snippet}

{#snippet actions(rel: string, name: string)}
  {#if preview?.kind === "text"}
    {@const text = preview.text}
    {#if markdown}
      <Button size="sm" variant="secondary" onclick={() => source = !source}>{source ? "Preview" : "Source"}</Button>
    {:else}
      <Button size="sm" variant={wrap ? "secondary" : "ghost"} aria-pressed={wrap} onclick={() => wrap = !wrap}>Wrap</Button>
    {/if}
    <IconButton label="Copy preview" icon={Copy} onclick={() => copyPreview(text)} />
  {/if}
  <IconButton label={`Download ${name}`} icon={Download} href={raw(rel,true)} download={name} />
  {#if listing?.writable}
    <IconButton label={`Delete ${name}`} icon={Trash2} disabled={busy} onclick={() => remove(rel)} />
  {/if}
  {#if wide.current}<IconButton label="Close preview" icon={X} onclick={back} />{/if}
{/snippet}

<div class="explorer overflow-hidden rounded-xl border bg-surface text-sm">
  {#if wide.current}
    <nav aria-label="File explorer" class="flex min-h-0 flex-col border-r bg-rail/45">
      <h2 class="flex h-12 shrink-0 items-center border-b px-4 font-semibold">Explorer</h2>
      {@render roots()}
    </nav>
  {:else}
    <div class="flex items-center gap-1 border-b bg-raised px-2">
      <Drawer.Root bind:open={drawer}>
        <Drawer.Trigger class="flex min-h-11 items-center gap-2 px-2 font-medium text-signal-strong" aria-label="Open file explorer">
          <PanelLeft class="size-4" aria-hidden="true" />Explorer
        </Drawer.Trigger>
        <Drawer.Content class="w-[min(22rem,92vw)]" onswipe={() => drawer = false}>
          <div class="flex items-center justify-between border-b px-4 py-2">
            <Drawer.Title class="font-semibold">Explorer</Drawer.Title>
            <Drawer.Close class="grid size-11 place-items-center" aria-label="Close file explorer"><X class="size-4" /></Drawer.Close>
          </div>
          <Drawer.Description class="sr-only">Expand folders and select a file to preview it.</Drawer.Description>
          <nav aria-label="File explorer" class="flex min-h-0 flex-1 flex-col">
            {@render roots()}
          </nav>
          {#if failed}<p role="alert" class="p-3 text-coral">Couldn't open folder. {failed}</p>{/if}
          <Button variant="secondary" class="m-3" onclick={() => drawer = false}>Return to Files</Button>
        </Drawer.Content>
      </Drawer.Root>
      <div class="relative ml-auto min-w-0">
        <select class="h-11 w-full appearance-none bg-transparent pl-3 pr-8 font-medium" aria-label="File location" value={area}
          onchange={(event) => switchArea(event.currentTarget.value as Area)}>
          {#each AREAS as item (item.id)}<option value={item.id}>{item.label}</option>{/each}
        </select>
        <ChevronDown aria-hidden="true" class="pointer-events-none absolute top-3.5 right-2 size-4" />
      </div>
    </div>
  {/if}

  <div class="flex min-h-0 min-w-0 flex-col">
    {#if area !== "guest"}
      <div class="flex min-h-12 shrink-0 items-center gap-1 border-b px-2">
        {#if !wide.current && (selected || path)}
          <IconButton icon={ArrowLeft} label={selected ? "Back to folder" : "Up one folder"} onclick={() => selected ? back() : load(parent(path))} />
        {/if}
        <nav bind:this={crumbsBar} class="no-scrollbar flex min-w-0 flex-1 items-center gap-x-1 overflow-x-auto px-1 py-1" aria-label="Folder">
          <button type="button" class="crumb" onclick={() => load("")}>{location.label}</button>
          {#each crumbs as crumb, i}
            <ChevronRight class="size-3 shrink-0 text-muted-foreground" aria-hidden="true" />
            <button type="button" class="crumb" title={crumb} onclick={() => load(crumbs.slice(0,i+1).join("/"))}>{crumb}</button>
          {/each}
          {#if wide.current && selected && file}
            <ChevronRight class="size-3 shrink-0 text-muted-foreground" aria-hidden="true" />
            <span class="max-w-full shrink-0 truncate font-semibold" title={file}>{file}</span>
          {:else if wide.current && listing && !path && !pending}
            <span class="truncate text-xs text-muted-foreground">{area === "workspace" ? "Shared with Dom and his desktop" : location.blurb}</span>
          {/if}
        </nav>
        {#if wide.current && selected && file}{@render actions(selected, file)}{/if}
        {#if listing?.writable && !selected}
          <Button variant="outline" size="sm" disabled={busy || pending || listing.full} onclick={upload}><Upload aria-hidden="true" />Upload</Button>
        {/if}
        <IconButton label="Refresh folder" icon={RefreshCw} disabled={pending || busy} onclick={() => load(path)} />
      </div>
    {/if}
    {#if failed}
      <div role="alert" class="border-b p-3 text-coral">
        Couldn't open folder. {failed} <Button size="sm" variant="outline" onclick={retry}>Try again</Button>
      </div>
    {/if}
    <div bind:this={pane} class="min-h-0 flex-1 overflow-auto" aria-busy={pending}>
      {#if area === "guest"}
        <div class="p-4"><GuestFiles /></div>
      {:else if pending}
        <Skeleton shape="rows" count={4} />
      {:else if selected && file}
        {@const rel = selected}
        {@const Glyph = fileIcon(file)}
        <section aria-label={`Preview of ${rel}`} aria-live="polite">
          {#if !wide.current}
            <div class="flex items-center gap-1 border-b bg-surface px-3 py-1.5">
              <Glyph class="mr-1 size-4 shrink-0 text-signal" aria-hidden="true" />
              <h2 class="min-w-0 flex-1 truncate font-semibold" title={file}>{file}</h2>
              {@render actions(rel, file)}
            </div>
          {/if}
          {#key rel}
          <Pages {area} path={rel} hasText={!previewFailed && preview?.kind === "text"}>
            {#if previewFailed}
              <p role="alert" class="p-4 text-coral">Couldn't open this file. {previewFailed}</p>
            {:else if !preview}
              <Skeleton shape="rows" count={3} />
            {:else if preview.kind === "image"}
              {#if brokenImage}
                <p role="alert" class="p-4">The image couldn't be displayed. Download the file to open it.</p>
              {:else}
                <img src={raw(rel)} alt={`Preview of ${file}`} class="mx-auto max-w-full p-3" onerror={() => brokenImage = true} />
              {/if}
            {:else if preview.kind === "text"}
              {#if preview.text && markdown && !source}
                <Markdown text={preview.text} file class="p-4 text-sm leading-6 wrap-anywhere" />
              {:else if preview.text}
                <Code text={preview.text} path={preview.text.length < 64000 ? file : null} focusable
                  class={`p-4 text-[0.83rem] leading-6 ${markdown || wrap ? "wrap-anywhere whitespace-pre-wrap" : "min-w-max whitespace-pre"}`} />
              {:else}<p class="p-4 text-muted-foreground">This file is empty.</p>{/if}
              {#if preview.next_offset !== null}
                <Button class="m-3" size="sm" variant="outline" disabled={previewPending} onclick={more}>Show more</Button>
              {/if}
            {:else}
              <p class="p-4 text-muted-foreground">No preview for this kind of file. Download it to open it.</p>
            {/if}
          </Pages>
          {/key}
        </section>
      {:else if listing}
        {#if !wide.current}
          <div class="px-4 py-3 text-xs text-muted-foreground">
            {area === "workspace" ? "Shared with Dom and his desktop" : location.blurb}
          </div>
        {/if}
        {#if listing.entries.length}
          <div class="entry labels border-y bg-rail/40 text-xs font-medium text-muted-foreground">
            <span>Name</span><span class="max-lg:hidden">Modified</span><span>Size</span>
          </div>
          <ul aria-label="Files and folders" class="divide-y">
            {#each listing.entries as entry (entry.name)}
              {@const rel = join(path,entry.name)}
              <li class="entry hover:bg-raised">
                <button type="button" data-file={entry.kind === "file" ? entry.name : undefined}
                  class="flex min-w-0 items-center gap-2 self-stretch text-left font-medium"
                  aria-label={entry.kind === "dir" ? `${entry.name}, folder` : entry.name}
                  title={entry.name} onclick={() => open(entry)}>
                  {@render icon(entry)}
                  <span class="truncate">{entry.name}</span>
                </button>
                <span class="text-xs text-muted-foreground max-lg:hidden">{when(entry.modified)}</span>
                <span class="text-xs text-muted-foreground">{size(entry.size)}</span>
                <div class="flex justify-end">
                  {#if entry.kind === "file"}
                    <IconButton label={`Download ${entry.name}`} icon={Download} href={raw(rel,true)} download={entry.name} />
                  {/if}
                  {#if listing.writable}
                    <IconButton label={`Delete ${entry.name}`} icon={Trash2} disabled={busy} onclick={() => remove(rel)} />
                  {/if}
                </div>
              </li>
            {/each}
          </ul>
          {#if listing.truncated}<p role="status" class="p-3">Only the first {listing.entries.length} entries are shown.</p>{/if}
        {:else}
          <p class="border-t p-5 text-muted-foreground">This folder is empty.</p>
        {/if}
        <div class="px-4">{@render project()}</div>
      {/if}
    </div>
  </div>
</div>

<style>
  .explorer { display: grid; grid-template-columns: minmax(0, 1fr); }
  .node, .crumb { border-radius: .375rem; text-align: left; }
  .node { display: flex; align-items: center; gap: .4rem; width: 100%; min-height: 2.1rem; padding: .2rem .4rem; }
  .crumb { color: var(--text-muted); padding: .3rem; max-width: 100%; flex-shrink: 0; white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
  @media (max-width: 767px) { .node { min-height: 2.75rem; } }
  .node:hover, .crumb:hover { background: var(--hover); }
  .node[aria-current] { background: var(--selected); color: var(--signal-strong); font-weight: 600; }
  .entry { display: grid; grid-template-columns: minmax(0,1fr) 3.5rem 4.5rem; gap: .5rem; align-items: center; min-height: 2.8rem; padding: .35rem .5rem .35rem 1rem; }
  .labels { min-height: 2rem; }
  @media (min-width: 768px) {
    .explorer { grid-template-columns: clamp(14rem, 26%, 19rem) minmax(0, 1fr); height: max(21rem, calc(100dvh - 14rem)); }
  }
  @media (min-width: 1024px) {
    .entry { grid-template-columns: minmax(0,1fr) 10rem 4rem 5rem; }
  }
</style>
