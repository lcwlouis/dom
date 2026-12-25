<script lang="ts">
  import PageAction from "$lib/components/kit/PageAction.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import MessagesSquare from "@lucide/svelte/icons/messages-square";
  import ImagePlus from "@lucide/svelte/icons/image-plus";
  import MapPin from "@lucide/svelte/icons/map-pin";
  import Pencil from "@lucide/svelte/icons/pencil";
  import Plus from "@lucide/svelte/icons/plus";
  import Sparkles from "@lucide/svelte/icons/sparkles";
  import Trash from "@lucide/svelte/icons/trash-2";
  import { onMount, tick } from "svelte";
  import { ApiError, getJSON, remembered, send, type WorldData, type WorldPlace } from "$lib/api";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import Markdown from "$lib/components/markdown/Markdown.svelte";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import PageTabs from "$lib/components/PageTabs.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";
  import { setMemoryTags, visibleLength } from "$lib/memory-tags";
  import type { Destination, Tab } from "$lib/nav";
  import { toast } from "$lib/toast.svelte";

  // `embedded`: shown inside Dom's own life (layered memory, M5), under that page's own header and tabs.
  let { destination, tab, embedded = false, library = false, dirty = $bindable(false) }: {
    destination: Destination; tab: Tab; embedded?: boolean; library?: boolean; dirty?: boolean;
  } = $props();

  let world = $state<WorldData | null>(remembered("/api/world")); // the last visit's, while a fresh read runs
  let failed = $state("");
  let busy = $state(false);
  // Keep the base of the edit even when a world refresh brings back a newer sheet.
  let draft = $state<string | null>(null);
  let sheetBase = $state<{ content: string; version: string } | null>(null);
  let sheetConflict = $state("");
  let newName = $state("");
  let newNote = $state("");
  let adding = $state(false);
  let places = $state<HTMLDivElement | null>(null);

  $effect(() => {
    dirty = (draft !== null && draft !== sheetBase?.content) || !!(newName.trim() || newNote.trim());
  });

  function beginSheetEdit() {
    if (!world) return;
    draft = world.sheet.content;
    sheetBase = { content: world.sheet.content, version: world.sheet.version };
    sheetConflict = "";
  }

  function discardSheet() {
    draft = null;
    sheetBase = null;
    sheetConflict = "";
  }

  async function startEditing(target: "sheet" | "place") {
    if (target === "sheet") beginSheetEdit();
    else adding = true;
    await tick();
    document.getElementById(target === "sheet" ? "world-sheet" : "new-place-name")?.focus();
  }
  // A photo's address carries a counter, so a replaced picture is fetched again.
  let photoVersion = $state(0);

  setMemoryTags(() => ({ chats: {}, entities: world?.sheet.entities ?? {} }));

  async function load(): Promise<boolean> {
    try {
      world = await getJSON<WorldData>("/api/world", undefined, { keep: true });
      failed = "";
      return true;
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
      return false;
    }
  }
  onMount(() => { void load(); });

  /** One write at a time; the answer replaces the page's data. A refusal toasts its reason and leaves the page as it was. */
  async function write(path: string, body: object, done: string): Promise<boolean> {
    if (busy) return false;
    busy = true;
    try {
      world = await send<WorldData>(path, body);
      toast.show("ok", done);
      return true;
    } catch {
      return false;
    } finally {
      busy = false;
    }
  }

  async function saveSheet() {
    if (!world || draft === null || sheetBase === null || busy) return;
    busy = true;
    try {
      const saved = await send<{ message: string; content: string; version: string; entities: Record<string, string> }>(
        "/api/memory/save",
        { file: world.sheet.file, version: sheetBase.version, content: draft },
      );
      world = { ...world, sheet: { ...world.sheet, content: saved.content, version: saved.version, entities: saved.entities } };
      discardSheet();
      toast.show("ok", "Saved the sheet.");
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) {
        sheetConflict = error.message;
        await load(); // refresh the server state and keep the edit based on its original version
      }
    } finally {
      busy = false;
    }
  }

  async function reloadSheetDraft() {
    if (busy) return;
    busy = true;
    try {
      if (await load()) beginSheetEdit();
      else {
        toast.show("error", "Couldn't reload the life sheet. Try again.");
      }
    } finally {
      busy = false;
    }
  }

  async function addPlace(event: SubmitEvent) {
    event.preventDefault();
    if (await write("/api/world/place", { name: newName.trim(), note: newNote.trim() }, "Added the place.")) {
      newName = newNote = "";
      adding = false;
    }
  }

  function bytes(file: File): Promise<string> {
    return new Promise((resolve, reject) => {
      const reader = new FileReader();
      reader.onload = () => resolve(String(reader.result).split(",")[1] ?? "");
      reader.onerror = () => reject(reader.error);
      reader.readAsDataURL(file);
    });
  }

  async function choosePhoto(place: WorldPlace, event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    input.value = ""; // the same file can be chosen again
    if (!file || !world) return;
    if (file.size > world.max_photo_mb * 1024 * 1024) {
      toast.show("error", `That picture is over ${world.max_photo_mb} MB.`);
      return;
    }
    let data: string;
    try {
      data = await bytes(file);
    } catch {
      toast.show("error", "Couldn't read that file. Choose it again.");
      return;
    }
    if (await write("/api/world/photo", { slug: place.slug, data }, `Saved the photo of ${place.name}.`)) photoVersion += 1;
  }

  const day = (iso: string) => new Date(iso + "T12:00:00Z").toLocaleDateString("en-GB", { day: "numeric", month: "long", year: "numeric", timeZone: "UTC" });
</script>

{#snippet placeForm()}
  <form class={library ? "grid min-w-0 gap-3 border-b pb-4" : "grid gap-3 rounded-lg border border-dashed p-3 sm:grid-cols-[12rem_1fr_auto] sm:items-end"} onsubmit={addPlace}>
    <div class="grid gap-1.5">
      <Label for="new-place-name">Place name</Label>
      <Input disabled={busy} id="new-place-name" bind:value={newName} maxlength={60} placeholder="The blue-door gym" required />
    </div>
    <div class="grid gap-1.5">
      <Label for="new-place-note">One line about it</Label>
      <Input disabled={busy} id="new-place-note" bind:value={newNote} maxlength={300} placeholder="Small climbing gym, open late" required />
    </div>
    {#if library}
      <p class="text-sm text-muted-foreground">This place stays pinned to Dom’s world. Dom may mention it in any chat.</p>
      <div class="flex flex-wrap gap-2 max-sm:[&>button]:min-h-11">
        <Button type="submit" disabled={busy || !newName.trim() || !newNote.trim()}>Add place</Button>
        <Button type="button" variant="outline" disabled={busy} onclick={() => { adding = false; newName = newNote = ""; }}>Cancel</Button>
      </div>
    {:else}
      <Button type="submit" disabled={busy || !newName.trim() || !newNote.trim()}><Plus aria-hidden="true" /> Add place</Button>
    {/if}
  </form>
{/snippet}

{#if !embedded}
<PageHeader kicker={destination.label} title={tab.label} subtitle={tab.blurb}>
  {#snippet aside()}
    <!-- The same conversation as SOUL.md's (E117), opened on WORLD.md; its Back returns here. -->
    <PageAction href="/app/memory?talk=world&from=world" variant="secondary" icon={Sparkles} label="Talk to Dom about his world" />
  {/snippet}
</PageHeader>
<PageTabs {destination} {tab} />
{/if}

{#if world === null && failed}
  <StatusNote tone="error" title="Couldn't load Dom's world" detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="secondary" onclick={load}>Retry</Button>
  </StatusNote>
{:else if world === null}
  <Skeleton shape="panels" count={3} />
{:else}
  <div class={library ? "grid items-start gap-4 @min-[45rem]:grid-cols-[minmax(0,1.55fr)_minmax(19rem,1fr)]" : "grid gap-6"}>
    <Card.Root class={library ? "min-w-0" : ""}>
      <Card.Header class={library ? "items-center" : ""}>
        <Card.Title class="flex items-center gap-2 text-lg" role={library ? "heading" : undefined} aria-level={library ? 2 : undefined}>
          Life sheet
          <InfoGlyph label="About the life sheet">
            Dom's own life: where he lives and works, his routine by weekday and part of the day, his regular spots and
            projects. It is the file WORLD.md. A line you write or change is pinned and Dom can't rewrite it. Dom may
            change the rest at most once every {world.interval_days} days, with a reason. In a turn he sees the sheet and the
            routine line for right now, so he doesn't repeat himself.
          </InfoGlyph>
        </Card.Title>
        {#if library}
          <Card.Action class="row-span-1 flex items-center gap-1">
            <Button variant="ghost" size="sm" class="h-11 @min-[45rem]/life:hidden" onclick={() => {
              places?.focus({ preventScroll: true });
              places?.scrollIntoView({block: "start"});
            }}><MapPin aria-hidden="true" />Places</Button>
            {#if draft === null}
              <Button variant="outline" size="sm" class="max-sm:h-11" onclick={() => startEditing("sheet")}><Pencil aria-hidden="true" />Edit<span class="sr-only"> sheet</span></Button>
            {/if}
          </Card.Action>
        {/if}
        <Card.Description class={library ? "col-span-full" : ""}>
          {#if world.last_change}
            Dom last changed it on {day(world.last_change.day)}: {world.last_change.reason}
          {:else}
            Dom hasn't changed it yet.
          {/if}
        </Card.Description>
      </Card.Header>
      <Card.Content>
        {#if draft !== null}
          {#if library}<p class="mb-2 text-sm text-muted-foreground">Lines you change stay pinned. Dom can’t rewrite them.</p>{/if}
          <Label for="world-sheet" class="sr-only">Life sheet, as text</Label>
          <textarea
            id="world-sheet"
            disabled={busy}
            bind:value={draft}
            rows="14"
            spellcheck="true"
            class="min-h-64 w-full rounded-lg border bg-raised p-3 font-mono text-sm leading-relaxed"
          ></textarea>
          <p class="mt-2 text-sm text-muted-foreground">
            {visibleLength(draft).toLocaleString("en-US")} of {world.sheet.limit?.toLocaleString("en-US")} characters, not counting tags.
          </p>
          {#if sheetConflict}
            <div role="alert" class="mt-3 rounded-lg border border-coral/45 bg-coral-tint px-3.5 py-3 text-sm text-coral">
              <p>{sheetConflict}</p>
              <Button variant="outline" size="sm" class="mt-2" disabled={busy} onclick={reloadSheetDraft}>Discard my edit and reload</Button>
            </div>
          {/if}
        {:else if world.sheet.content.trim()}
          <Markdown file text={world.sheet.content} class="text-[0.95rem]" />
        {:else}
          <p class="text-sm text-muted-foreground">Nothing yet. Edit it to give Dom a place to live, or wait for him to write his own.</p>
        {/if}
        {#if library && draft === null}
          <a href="/app/memory?talk=world&from=world" class="mt-3 inline-flex min-h-11 items-center gap-2 text-sm font-medium text-signal-strong hover:underline">
            <MessagesSquare class="size-4" aria-hidden="true" />Talk to Dom about his world
          </a>
        {/if}
      </Card.Content>
      {#if !library || draft !== null}
        <Card.Footer class="gap-2">
          {#if draft !== null}
            <Button onclick={saveSheet} disabled={busy}>Save sheet</Button>
            <Button variant="outline" onclick={discardSheet} disabled={busy}>Discard</Button>
          {:else}
            <Button variant="outline" onclick={beginSheetEdit}>
              <Pencil aria-hidden="true" /> Edit sheet
            </Button>
          {/if}
        </Card.Footer>
      {/if}
    </Card.Root>

    <Card.Root bind:ref={places} tabindex={library ? -1 : undefined} class={library ? "min-w-0 scroll-mt-3 outline-none" : ""}>
      <Card.Header class={library ? "items-center" : ""}>
        <Card.Title class="flex items-center gap-2 text-lg" role={library ? "heading" : undefined} aria-level={library ? 2 : undefined}>
          {#if library}<MapPin class="size-5 text-signal-strong" aria-hidden="true" />{/if}
          Places
          <InfoGlyph label="About places">
            {#if embedded}
              The places in Dom's own life: the ones his life sheet names, that have his photo, or that you added here.
              Your own places are on your pages in Memory.
            {:else}
              Real places Dom knows, from his notes.
            {/if}
            A reference photo is optional and yours to add: when Dom sends a picture
            set at the place, the image model sees it, if that model takes a reference. The photo is saved without its camera
            data, and only chats that know the place can use it.
          </InfoGlyph>
        </Card.Title>
        {#if library && !adding}
          <Card.Action>
            <Button size="sm" variant="outline" class="max-sm:h-11" onclick={() => startEditing("place")}><Plus aria-hidden="true" />Add place</Button>
          </Card.Action>
        {/if}
      </Card.Header>
      <Card.Content class="grid gap-4">
        {#if library && adding}{@render placeForm()}{/if}
        {#if world.places.length === 0 && !adding}
          <p class="text-sm text-muted-foreground">No places yet. Add one below, or Dom's notes will grow some.</p>
        {:else}
          <ul class={library ? "grid divide-y" : "grid gap-3"} aria-label="Places">
            {#each world.places as place (place.slug)}
              <li class={library ? "grid grid-cols-[3.25rem_minmax(0,1fr)] items-start gap-x-3 gap-y-2 py-3 first:pt-0 last:pb-0" : "flex flex-wrap items-center gap-3 rounded-lg border bg-surface p-3"}>
                {#if place.photo}
                  <img
                    src={`/api/world/places/${place.slug}/photo?v=${photoVersion}`}
                    alt={`Reference photo of ${place.name}`}
                    class="rounded-md border object-cover {library ? 'size-13' : 'size-20'}"
                    width="80"
                    height="80"
                  />
                {:else}
                  <div class="grid {library ? 'size-13' : 'size-20'} place-items-center rounded-md border bg-raised text-muted-foreground" aria-hidden="true">
                    <MapPin class="size-6" />
                  </div>
                {/if}
                <div class="min-w-0 flex-1">
                  <h3 class="font-medium capitalize">{place.name}</h3>
                  <p class="text-sm break-words text-muted-foreground">{place.note || "No notes yet."}</p>
                </div>
                <div class="flex flex-wrap items-center gap-1 {library ? 'col-start-2' : ''}">
                  <label class="inline-flex">
                    <span class="sr-only">{place.photo ? "Replace" : "Add"} the photo of {place.name}</span>
                    <input type="file" accept="image/jpeg,image/png,image/webp" class="peer sr-only" disabled={busy} onchange={(event) => choosePhoto(place, event)} />
                    <span
                      class="inline-flex h-9 {library ? 'max-sm:h-11' : ''} cursor-pointer items-center gap-2 rounded-md border bg-background px-3 text-sm font-medium peer-focus-visible:ring-2 peer-focus-visible:ring-focus"
                      aria-hidden="true"
                    >
                      <ImagePlus class="size-4" /> {place.photo ? "Replace photo" : "Add photo"}
                    </span>
                  </label>
                  {#if place.photo}
                    <IconButton
                      label={`Remove the photo of ${place.name}`}
                      icon={Trash} class={library ? "max-sm:size-11" : ""}
                      disabled={busy}
                      onclick={() => write("/api/world/photo/remove", { slug: place.slug }, `Removed the photo of ${place.name}.`)}
                    />
                  {/if}
                </div>
              </li>
            {/each}
          </ul>
        {/if}

        {#if !library}
          {@render placeForm()}
          <p class="text-sm text-muted-foreground">
            A place you add is pinned{#if embedded} and kept as his{/if}, and every chat that hears of it may know it.
          </p>
        {/if}
      </Card.Content>
    </Card.Root>
  </div>
{/if}
