<script lang="ts">
  import MobileSetting from "./MobileSetting.svelte";
  import { useLookScope } from "$lib/look.svelte";
  import Facts from "./Facts.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Activity from "@lucide/svelte/icons/activity";
  import AudioLines from "@lucide/svelte/icons/audio-lines";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import Pencil from "@lucide/svelte/icons/pencil";
  import Plus from "@lucide/svelte/icons/plus";
  import { onDestroy, onMount, untrack } from "svelte";
  import { getJSON, remembered, send, type SttView, type TestResult } from "$lib/api";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";
  import { toast } from "$lib/toast.svelte";
  import { host, seconds } from "./roles";

  // The local speech-to-text server (`[stt]` in config.toml), shown on the Providers tab as a provider like the others:
  // its card, then the editor in its place. Voice notes, audio files and video-note soundtracks try it first when the
  // chat model doesn't take audio, and fall back to the media model if it is offline. `editing` tells the page an edit
  // is open (one at a time); `locked` is another edit open elsewhere on the page.
  let {
    revision = $bindable(),
    editing = $bindable(false),
    locked = false,
  }: { revision: string; editing?: boolean; locked?: boolean } = $props();

  let view = $state<SttView | null>(null);
  let baseUrl = $state("");
  let model = $state("whisper-1");
  let language = $state("");
  let apiKeyEnv = $state("");
  let failed = $state("");
  let saving = $state(false);
  let testing = $state(false);
  let testResult = $state<TestResult | null>(null);
  let testTicket = 0;
  const scope = useLookScope();
  const id = "stt-provider";

  function sync(loaded: SttView) {
    view = loaded;
    baseUrl = loaded.base_url;
    model = loaded.model;
    language = loaded.language;
    apiKeyEnv = loaded.api_key_env;
  }

  async function load() {
    try {
      sync(await getJSON<SttView>("/api/media/stt", undefined, { keep: true }));
      failed = "";
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  // The last visit's read shows at once while a fresh one runs (stale-while-revalidate, $lib/api).
  const kept = remembered<SttView>("/api/media/stt");
  if (kept) sync(kept);
  onMount(load);

  $effect(() => {
    const current = revision;
    untrack(() => {
      if (view && current && current !== view.revision && !saving && !editing) void load();
    });
  });

  const changed = $derived(
    view !== null &&
      (baseUrl.trim() !== view.base_url ||
        model.trim() !== view.model ||
        language.trim() !== view.language ||
        apiKeyEnv.trim() !== view.api_key_env),
  );

  function clearTest() {
    testTicket += 1;
    testing = false;
    testResult = null;
  }

  onDestroy(clearTest);

  function open() {
    if (view) sync(view);
    clearTest();
    editing = true;
    queueMicrotask(() => document.getElementById(`${id}-url`)?.focus());
  }

  function cancel() {
    if (view) sync(view);
    clearTest();
    editing = false;
  }

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!view || !changed) return;
    saving = true;
    clearTest();
    try {
      const saved = await send<SttView>("/api/media/stt", {
        revision,
        base_url: baseUrl.trim(),
        model: model.trim() || "whisper-1",
        language: language.trim(),
        api_key_env: apiKeyEnv.trim(),
      });
      revision = saved.revision;
      sync(saved);
      editing = false;
      toast.show("ok", saved.base_url ? "Speech-to-text saved." : "Speech-to-text turned off.");
    } catch {
      // send() already showed why
    } finally {
      saving = false;
    }
  }

  /** Test what the form holds while editing, or the saved server from its card. */
  async function runTest() {
    if (!baseUrl.trim() || testing) return;
    const ticket = ++testTicket;
    testing = true;
    testResult = null;
    try {
      const answer = await send<TestResult>("/api/media/stt/test", {
        base_url: baseUrl.trim(),
        model: model.trim() || "whisper-1",
        language: language.trim(),
        api_key_env: apiKeyEnv.trim(),
      }, { quiet: true, reads: true });
      if (ticket !== testTicket) return;
      testResult = answer;
    } catch (error) {
      if (ticket === testTicket && error instanceof Error) toast.show("error", error.message);
    } finally {
      if (ticket === testTicket) testing = false;
    }
  }
</script>

{#snippet outcome()}
  <p class="min-h-5 text-sm empty:min-h-0" aria-live="polite">
    {#if testing}
      <span class="text-muted-foreground">Testing…</span>
    {:else if testResult?.ok}
      <Badge>OK · {seconds(testResult.latency_ms)}</Badge>
      <span class="ml-1 text-muted-foreground">{testResult.reply}</span>
    {:else if testResult}
      <span class="text-coral">{seconds(testResult.latency_ms)} · {testResult.error}</span>
    {/if}
  </p>
{/snippet}

{#if failed && !view}
  <StatusNote tone="error" title="Couldn't load speech-to-text" detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="secondary" onclick={load}>Retry</Button>
  </StatusNote>
{:else if !view}
  <Skeleton shape="cards" count={1} class="contents" label="Loading speech-to-text…" />
{:else if editing}
  <Card.Root class="col-span-full" aria-labelledby={`${id}-editor-title`}>
    <form onsubmit={save} class="contents">
      <Card.Header>
        <p class="kicker">{view.base_url ? "Editing" : "New provider"}</p>
        <Card.Title id={`${id}-editor-title`} class="text-xl">Speech-to-text</Card.Title>
        <Card.Description>
          An OpenAI-compatible <code class="font-mono">/audio/transcriptions</code> server, such as mlx-audio, whisper.cpp
          or faster-whisper-server. Leave the address empty to transcribe with the media model only.
        </Card.Description>
      </Card.Header>
      <Card.Content class="grid gap-3 sm:grid-cols-2">
        <div class="grid gap-1.5 sm:col-span-2">
          <Label for={`${id}-url`}>Base URL</Label>
          <Input
            id={`${id}-url`}
            type="url"
            placeholder="http://192.0.2.24:8000/v1"
            bind:value={baseUrl}
            class="font-mono"
            autocomplete="off"
            spellcheck={false}
            aria-describedby={`${id}-url-hint`}
          />
          <p id={`${id}-url-hint`} class="text-xs text-muted-foreground">
            <code class="font-mono">/audio/transcriptions</code> is added to it.
          </p>
        </div>
        <div class="grid content-start gap-1.5">
          <Label for={`${id}-model`}>Model ID</Label>
          <Input id={`${id}-model`} placeholder="whisper-1" bind:value={model} class="font-mono" autocomplete="off" spellcheck={false} />
        </div>
        <div class="grid content-start gap-1.5">
          <Label for={`${id}-language`}>Language</Label>
          <Input
            id={`${id}-language`}
            placeholder="Auto-detect"
            maxlength={16}
            bind:value={language}
            autocomplete="off"
            aria-describedby={`${id}-language-hint`}
          />
          <p id={`${id}-language-hint`} class="text-xs text-muted-foreground">An ISO-639-1 code such as en; empty for mixed languages.</p>
        </div>
        <div class="grid gap-1.5 sm:col-span-2">
          <Label for={`${id}-key`}>Key variable</Label>
          <Input
            id={`${id}-key`}
            placeholder="None"
            bind:value={apiKeyEnv}
            class="font-mono"
            autocomplete="off"
            spellcheck={false}
            aria-describedby={`${id}-key-hint`}
          />
          <p id={`${id}-key-hint`} class="text-xs text-muted-foreground">
            The name of an <code class="font-mono">STT_*</code> variable in <code class="font-mono">.env</code>, if your
            server needs a bearer token; never the key itself.
            {#if view.api_key_env}
              <Badge variant={view.key_set ? "secondary" : "destructive"} class="ml-1">{view.key_set ? "Key set" : "Key missing"}</Badge>
            {/if}
          </p>
        </div>
        <div class="flex flex-wrap items-center gap-2 sm:col-span-2">
          <Button type="button" variant="ghost" size="sm" onclick={runTest} disabled={!baseUrl.trim() || testing}>
            <Activity data-icon="inline-start" aria-hidden="true" /> Test these settings
          </Button>
          {@render outcome()}
        </div>
      </Card.Content>
      <Card.Footer class="flex flex-wrap justify-end gap-2">
        <Button type="button" variant="outline" onclick={cancel} disabled={saving}>Cancel</Button>
        <Button type="submit" disabled={!changed || saving}>
          {#if saving}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…{:else}Save speech-to-text{/if}
        </Button>
      </Card.Footer>
    </form>
  </Card.Root>
{:else if !view.base_url}
  <StatusNote class="col-span-full" title="No speech-to-text server" detail="Voice notes are transcribed by the media model. A home server is faster and keeps the audio at home.">
    <Button variant="secondary" size="sm" onclick={open} disabled={locked}>
      <Plus data-icon="inline-start" aria-hidden="true" /> Set up speech-to-text
    </Button>
  </StatusNote>
{:else}
  {@const missing = Boolean(view.api_key_env && !view.key_set)}
  <MobileSetting title="Speech-to-text" icon={AudioLines} warn={missing || testResult?.ok === false}
    summary={missing ? "Key missing" : testResult?.ok === false ? "Test failed" : host(view.base_url)}>
  <Card.Root aria-labelledby={`${id}-title`}>
    <Card.Header>
      <div class="flex items-center gap-3">
        <span class="grid size-9 shrink-0 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true">
          <AudioLines class="size-4" />
        </span>
        <div class="min-w-0">
          <span class="flex items-center gap-1">
            <Card.Title id={`${id}-title`} class="text-base break-all">Speech-to-text</Card.Title>
            <InfoGlyph label="About speech-to-text">
              Voice notes, audio files and video-note soundtracks try this server first when the chat model doesn't take
              audio, and fall back to the media model if it is offline.
            </InfoGlyph>
          </span>
          <div class="mt-1 flex flex-wrap gap-1">
            <Badge variant="secondary">Speech-to-text</Badge>
            <Badge variant="outline">OpenAI-compatible</Badge>
            <Badge>Local</Badge>
            {#if !view.api_key_env}
              <Badge variant="outline">No key needed</Badge>
            {:else if view.key_set}
              <Badge variant="secondary">Key set</Badge>
            {:else}
              <Badge variant="destructive">Key missing</Badge>
            {/if}
          </div>
        </div>
      </div>
    </Card.Header>
    <Card.Content class="flex flex-1 flex-col gap-3">
      <p class="rounded-lg bg-raised/60 px-3 py-2 font-mono text-xs break-all text-muted-foreground">
        {view.base_url} · {view.model}{view.language ? ` · ${view.language}` : ""}{view.api_key_env ? ` · ${view.api_key_env}` : ""}
      </p>
      {#if scope()}
        <Facts configured={!view.api_key_env || view.key_set} working={testResult?.ok} />
      {/if}
      {#if view.api_key_env && !view.key_set}<p class="text-sm text-coral">Add {view.api_key_env} to .env</p>{/if}
      <div>
        <p class="kicker">Used by</p>
        <p class="mt-1 text-sm">Voice notes · Audio files · Video soundtracks</p>
      </div>
      <div>
        <p class="kicker">If it fails</p>
        <p class="mt-1 text-sm text-muted-foreground">The Photos and voice model transcribes instead.</p>
      </div>
      {@render outcome()}
    </Card.Content>
    <Card.Footer class="flex-wrap gap-2">
      <Button variant="secondary" onclick={open} disabled={locked}>
        <Pencil data-icon="inline-start" aria-hidden="true" /> Edit <span class="sr-only">speech-to-text on {host(view.base_url)}</span>
      </Button>
      <Button variant="ghost" onclick={runTest} disabled={testing}>
        <Activity data-icon="inline-start" aria-hidden="true" /> Test <span class="sr-only">speech-to-text</span>
      </Button>
    </Card.Footer>
  </Card.Root>
  </MobileSetting>
{/if}
