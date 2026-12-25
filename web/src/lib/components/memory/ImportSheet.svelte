<script lang="ts">
  import CircleCheck from "@lucide/svelte/icons/circle-check";
  import ClipboardPaste from "@lucide/svelte/icons/clipboard-paste";
  import Copy from "@lucide/svelte/icons/copy";
  import FileUp from "@lucide/svelte/icons/file-up";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import Upload from "@lucide/svelte/icons/upload";
  import X from "@lucide/svelte/icons/x";
  import type { Snippet } from "svelte";
  import { ApiError, send, type ImportLimits, type ImportParsed, type MemoryWaiting } from "$lib/api";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import ScrollRegion from "$lib/components/kit/ScrollRegion.svelte";
  import { Button } from "$lib/components/ui/button";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";
  import * as Select from "$lib/components/ui/select";
  import * as Sheet from "$lib/components/ui/sheet";
  import * as Tabs from "$lib/components/ui/tabs";
  import { reveal } from "$lib/deep-link";
  import { toast } from "$lib/toast.svelte";

  // Import memories from another assistant, in three steps: ask it with Dom's prompt, bring its answer back (pasted
  // or as a file), and check what changes before anything is filed. The check runs the server's own parser without
  // filing (POST /api/memory/import-preview), so what it shows is what the import files. Facts then wait on the
  // Memory page for review; approved ones are organized into the notes during Dom's downtime.
  //
  // A fact that disagrees with a note (Dom asking back which is right) is classified by the same server step as a
  // duplicate, so it will arrive in `ImportParsed` and show in step 3 beside the skipped ones.
  let {
    open = $bindable(false),
    services,
    exportPrompt,
    limits,
    onimported,
    onreview,
  }: {
    open: boolean;
    services: { id: string; label: string }[];
    exportPrompt: string;
    limits: ImportLimits;
    onimported: (waiting: MemoryWaiting) => void;
    /** Close the sheet and bring the new import's review into view. */
    onreview: () => void;
  } = $props();

  let service = $state("chatgpt");
  let mode = $state<"paste" | "file">("paste");
  let pasted = $state("");
  let file = $state<File | null>(null);
  let fileInput = $state<HTMLInputElement | null>(null);
  type ImportBody = { filename: string; data: string };
  let checked = $state<{ parsed: ImportParsed; body: ImportBody } | null>(null);
  let revision = 0; // an edit invalidates any preview still in flight
  let working = $state<"" | "checking" | "importing">("");
  let error = $state("");
  let done = $state<ImportParsed | null>(null);
  let announced = $state(""); // the check's result in one sentence, for a screen reader (the sheet's live region)

  const label = (id: string) => services.find((item) => item.id === id)?.label ?? id;
  const plural = (n: number, one: string, many: string) => `${n.toLocaleString("en-US")} ${n === 1 ? one : many}`;
  const ready = $derived(mode === "paste" ? pasted.trim() !== "" : file !== null);

  // Anything that changes the answer makes the check stale.
  function changed() {
    revision++;
    checked = null;
    error = "";
    announced = "";
    if (working === "checking") working = "";
  }

  // Closing after an import starts the next one afresh; closing before keeps what was pasted.
  $effect(() => {
    if (!open && done) {
      revision++;
      done = null;
      checked = null;
      pasted = "";
      file = null;
      if (fileInput) fileInput.value = "";
    }
  });

  async function answerBody(): Promise<{ body: ImportBody } | { error: string }> {
    const upload = mode === "paste" ? null : file;
    const bytes = upload ? new Uint8Array(await upload.arrayBuffer()) : new TextEncoder().encode(pasted);
    if (bytes.length > limits.max_bytes) {
      return { error: `The answer must be ${Math.round(limits.max_bytes / 1024 / 1024)} MB or smaller.` };
    }
    let binary = "";
    for (let at = 0; at < bytes.length; at += 0x8000) binary += String.fromCharCode(...bytes.subarray(at, at + 0x8000));
    // A pasted answer goes as a .txt file, so it meets the same checks as an uploaded one.
    return { body: { filename: upload?.name ?? "pasted.txt", data: btoa(binary) } };
  }

  async function check() {
    if (!ready || working) return;
    const current = revision;
    error = "";
    working = "checking";
    try {
      const encoded = await answerBody();
      if (current !== revision) return;
      if ("error" in encoded) {
        error = encoded.error;
        return;
      }
      const parsed = await send<ImportParsed>("/api/memory/import-preview", encoded.body, { quiet: true });
      if (current !== revision) return;
      checked = { parsed, body: encoded.body };
      const left = skipped(parsed).length;
      announced = `${parsed.facts.length ? `${plural(parsed.facts.length, "new fact", "new facts")} to add` : "Nothing new to import"}${left ? `, some left out` : ""}. See step 3.`;
      // The result lands below the button, often off-screen on a phone: bring its step up and start there.
      void reveal("import-step-3", "start");
    } catch (failure) {
      if (current !== revision) return;
      error = failure instanceof ApiError ? failure.message : "Couldn't read that answer.";
    } finally {
      if (current === revision) working = "";
    }
  }

  async function run() {
    if (!checked?.parsed.facts.length || working) return;
    const { body } = checked;
    error = "";
    working = "importing";
    try {
      const answer = await send<{ message: string; result: ImportParsed } & MemoryWaiting>(
        "/api/memory/import",
        { service, ...body },
        { quiet: true },
      );
      onimported(answer);
      done = answer.result;
      checked = null;
      announced = "";
    } catch (failure) {
      error = failure instanceof ApiError ? failure.message : "Couldn't import that answer.";
    } finally {
      working = "";
    }
  }

  async function copyPrompt() {
    try {
      await navigator.clipboard.writeText(exportPrompt);
      toast.show("ok", "Prompt copied.");
    } catch {
      toast.show("error", "Couldn't copy. Open the prompt below and copy it by hand.");
    }
  }

  /** What the import leaves out, by reason, each with what to do about it. */
  function skipped(parsed: ImportParsed): string[] {
    return [
      parsed.duplicates ? `${plural(parsed.duplicates, "fact", "facts")} already known, in your notes or waiting for review` : "",
      parsed.rejected ? `${plural(parsed.rejected, "fact", "facts")} you rejected before, in an earlier import` : "",
      parsed.too_long ? `${plural(parsed.too_long, "fact", "facts")} over ${limits.max_fact_length} characters` : "",
      parsed.ignored ? `${plural(parsed.ignored, "line that isn't a fact", "lines that aren't facts")}: each fact is one line starting with "- "` : "",
      parsed.over_limit ? `${plural(parsed.over_limit, "fact", "facts")} past the ${limits.max_facts}-fact limit: import the same answer again now, while these wait for review, to add the next ones` : "",
    ].filter(Boolean);
  }
</script>

{#snippet step(n: number, title: string, body: Snippet)}
  <section aria-labelledby={`import-step-${n}`} class="grid gap-3 border-t px-4 py-4 first-of-type:border-t-0">
    <h3 id={`import-step-${n}`} tabindex="-1" class="flex scroll-mt-16 items-baseline gap-2.5 font-medium outline-none">
      <span class="font-mono text-xs text-muted-foreground" aria-hidden="true">{String(n).padStart(2, "0")}</span>{title}
    </h3>
    {@render body()}
  </section>
{/snippet}

{#snippet ask()}
  <div class="grid gap-1.5">
    <Label id="import-service-label">Where are your memories?</Label>
    <Select.Root type="single" bind:value={service}>
      <Select.Trigger class="h-9 w-full" aria-labelledby="import-service-label">{label(service)}</Select.Trigger>
      <Select.Content>
        {#each services as item (item.id)}<Select.Item value={item.id} label={item.label} />{/each}
      </Select.Content>
    </Select.Root>
  </div>
  <p class="text-sm text-muted-foreground">Copy Dom's prompt, send it to {service === "other" ? "the assistant" : label(service)} and copy its whole answer.</p>
  <div><Button variant="secondary" onclick={copyPrompt}><Copy data-icon="inline-start" aria-hidden="true" /> Copy prompt</Button></div>
  <details class="rounded-lg border bg-canvas/50 px-3 py-2 text-sm">
    <summary class="cursor-pointer font-medium">Show the prompt</summary>
    <pre class="mt-2 max-h-64 overflow-auto font-mono text-[0.8rem] leading-relaxed break-words whitespace-pre-wrap">{exportPrompt}</pre>
  </details>
{/snippet}

{#snippet bring()}
  <Tabs.Root bind:value={mode} onValueChange={changed}>
    <Tabs.List class="w-full">
      <Tabs.Trigger value="paste"><ClipboardPaste aria-hidden="true" /> Paste it</Tabs.Trigger>
      <Tabs.Trigger value="file"><FileUp aria-hidden="true" /> Upload a file</Tabs.Trigger>
    </Tabs.List>
    <Tabs.Content value="paste" class="mt-3 grid gap-1.5">
      <Label for="import-answer">The assistant's answer</Label>
      <textarea
        id="import-answer"
        rows="7"
        placeholder={"- [food] Prefers tea to coffee\n- [routine] Walks on Saturday mornings"}
        aria-describedby="import-format"
        class="min-h-32 w-full resize-y rounded-[0.65rem] border border-input bg-canvas/50 px-3 py-2.5 font-mono text-[0.8rem] leading-relaxed outline-none transition-colors placeholder:text-muted-foreground hover:border-muted-foreground/60 focus-visible:border-ring focus-visible:ring-3 focus-visible:ring-ring/50"
        bind:value={pasted}
        oninput={changed}
      ></textarea>
    </Tabs.Content>
    <Tabs.Content value="file" class="mt-3 grid gap-1.5">
      <Label for="import-file">A .txt or .md file</Label>
      <Input
        id="import-file"
        type="file"
        accept=".txt,.md,text/plain,text/markdown"
        aria-describedby="import-format"
        bind:ref={fileInput}
        onchange={(event) => {
          file = event.currentTarget.files?.[0] ?? null;
          changed();
        }}
      />
    </Tabs.Content>
  </Tabs.Root>
  <p id="import-format" class="text-meta text-muted-foreground">
    One fact per line, starting with "- ", up to {limits.max_fact_length} characters each. Up to {limits.max_facts} facts and
    {Math.round(limits.max_bytes / 1024 / 1024)} MB at a time.
  </p>
  <div>
    <Button disabled={!ready || working !== ""} onclick={check}>
      {#if working === "checking"}<LoaderCircle data-icon="inline-start" class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Checking…{:else}Check what changes{/if}
    </Button>
  </div>
{/snippet}

{#snippet review()}
  {@const parsed = checked!.parsed}
  {#if parsed.facts.length}
    <p class="text-sm">
      <span class="font-medium">{plural(parsed.facts.length, "new fact", "new facts")}</span> will wait for your review. Nothing is saved
      to your notes until you approve it.
    </p>
    <ScrollRegion label="New facts" class="max-h-64 rounded-xl border bg-raised/40 p-3">
      <ul class="grid gap-1.5 text-sm">
        {#each parsed.facts as fact, index (index)}
          <li class="flex min-w-0 gap-2"><span class="text-signal" aria-hidden="true">+</span><span class="min-w-0 [overflow-wrap:anywhere]">{fact.text}</span></li>
        {/each}
      </ul>
    </ScrollRegion>
  {:else}
    <p class="text-sm">Nothing new to import: there is no fact here that Dom doesn't already have.</p>
  {/if}
  {#if skipped(parsed).length}
    <div class="grid gap-1">
      <p class="kicker">Left out</p>
      <ul class="grid gap-1 text-sm text-muted-foreground">
        {#each skipped(parsed) as line (line)}<li class="min-w-0 [overflow-wrap:anywhere]">{line}</li>{/each}
      </ul>
    </div>
  {/if}
  {#if parsed.facts.length}
    <div>
      <Button disabled={working !== ""} onclick={run}>
        {#if working === "importing"}
          <LoaderCircle data-icon="inline-start" class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Importing…
        {:else}
          <Upload data-icon="inline-start" aria-hidden="true" /> Add {plural(parsed.facts.length, "fact", "facts")} for review
        {/if}
      </Button>
    </div>
  {/if}
{/snippet}

{#snippet finished()}
  {@const result = done!}
  <div role="status" class="grid gap-2 rounded-xl border border-signal/45 bg-tint p-4 text-sm">
    <p class="flex items-center gap-2 font-medium text-signal-strong">
      <CircleCheck class="size-4" aria-hidden="true" /> {plural(result.facts.length, "fact waits", "facts wait")} for your review
    </p>
    <p class="text-foreground">Approve the ones to keep on the Memory page. Dom organizes them into your notes while he's offline or asleep.</p>
    {#if skipped(result).length}<p class="text-muted-foreground">Left out: {skipped(result).join("; ")}.</p>{/if}
  </div>
  <div class="flex flex-wrap gap-2">
    <Button onclick={onreview}>Review them</Button>
    <Button variant="outline" onclick={() => (done = null, pasted = "", file = null, fileInput && (fileInput.value = ""))}>Import more</Button>
  </div>
{/snippet}

<Sheet.Root bind:open>
  <Sheet.Content class="w-[min(32rem,100vw)] overflow-y-auto bg-overlay" onswipe={() => (open = false)}>
    <div class="sticky top-0 z-10 flex items-center gap-2 border-b bg-overlay px-4 py-3">
      <Sheet.Title class="min-w-0 flex-1 text-title font-semibold">Import memories</Sheet.Title>
      <Sheet.Close>
        {#snippet child({ props })}<IconButton {...props} label="Close import" icon={X} />{/snippet}
      </Sheet.Close>
    </div>
    <Sheet.Description class="px-4 pt-3 text-body text-muted-foreground">
      Bring in what another assistant knows about you. You check every fact before Dom keeps it.
    </Sheet.Description>
    <!-- Present before any check, so a screen reader hears each check's result; the finished step has its own. -->
    {#if !done}<p class="sr-only" role="status">{announced}</p>{/if}
    <div aria-busy={working !== ""}>
      {#if done}
        <div class="grid gap-3 px-4 py-4">{@render finished()}</div>
      {:else}
        {@render step(1, "Ask your assistant", ask)}
        {@render step(2, "Bring its answer", bring)}
        {#if checked}{@render step(3, "Check what changes", review)}{/if}
        {#if error}<p role="alert" class="mx-4 mb-4 rounded-lg border border-coral/45 bg-coral-tint px-3 py-2 text-sm text-coral">{error}</p>{/if}
      {/if}
    </div>
  </Sheet.Content>
</Sheet.Root>
