<script lang="ts">
  import CircleAlert from "@lucide/svelte/icons/circle-alert";
  import { Button } from "$lib/components/ui/button";
  import { cleanPredicate, SHAPE, SHAPE_REASON } from "./pac";

  // An activity sentence the owner types (Edit wording, Add activity): "The owner" stays fixed in front, the shape
  // check (V1) runs as they type, and the code checks' answer on save shows here in plain words ("copies your words"),
  // never as a toast. `onsave` answers whether it was saved, and the checks' reason when they refused it.
  let {
    id,
    label,
    value = "",
    action = "Save",
    busy = false,
    onsave,
    oncancel,
  }: {
    id: string;
    label: string;
    value?: string;
    action?: string;
    busy?: boolean;
    onsave: (predicate: string) => Promise<{ ok: boolean; error?: string }>;
    oncancel?: () => void;
  } = $props();

  // svelte-ignore state_referenced_locally
  let text = $state(value);
  let refused = $state("");
  const predicate = $derived(cleanPredicate(text));
  const shape = $derived(predicate && !SHAPE.test(predicate) ? SHAPE_REASON : "");
  const unchanged = $derived(predicate === cleanPredicate(value));
  // A check's reason reads after "it" ("copies your words"); anything else stands as it came.
  const reason = (text: string) => (/^[a-z]/.test(text) ? `Not saved: it ${text}.` : `Not saved: ${text}`);

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (busy || !predicate || shape || unchanged) return;
    const outcome = await onsave(predicate);
    refused = outcome.ok ? "" : (outcome.error ?? "");
    if (outcome.ok && !value) text = "";
  }
</script>

<form class="grid gap-2" onsubmit={submit}>
  <label for={id} class="sr-only">{label}</label>
  <div class="flex flex-wrap items-center gap-2">
    <div class="flex h-9 min-w-0 flex-1 basis-56 items-center rounded-lg border border-input bg-canvas/50 pl-3 focus-within:border-ring focus-within:ring-3 focus-within:ring-ring/50" class:border-coral={!!(shape || refused)}>
      <span class="shrink-0 text-sm text-muted-foreground" aria-hidden="true">The owner</span>
      <input
        {id}
        bind:value={text}
        oninput={() => (refused = "")}
        onkeydown={(event) => event.key === "Escape" && oncancel?.()}
        maxlength={80}
        autocomplete="off"
        spellcheck="true"
        placeholder="is at a concert"
        aria-invalid={!!(shape || refused)}
        aria-describedby={`${id}-check`}
        class="h-full min-w-0 flex-1 bg-transparent px-1.5 text-sm outline-none placeholder:text-muted-foreground"
      />
    </div>
    <div class="flex items-center gap-2">
      <Button type="submit" size="sm" disabled={busy || !predicate || !!shape || unchanged}>{action}</Button>
      {#if oncancel}<Button type="button" size="sm" variant="outline" onclick={oncancel}>Cancel</Button>{/if}
    </div>
  </div>
  <p id={`${id}-check`} class="min-h-5 text-meta empty:min-h-0" aria-live="polite">
    {#if refused}
      <span role="alert" class="flex items-start gap-1.5 text-coral"><CircleAlert class="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />{reason(refused)}</span>
    {:else if shape}
      <span class="flex items-start gap-1.5 text-coral"><CircleAlert class="mt-0.5 size-3.5 shrink-0" aria-hidden="true" />It {shape}.</span>
    {:else if predicate && !unchanged}
      <span class="text-muted-foreground">Chats would hear “The owner {predicate}”, with the part of the day or the time added by Dom. Dom checks it for names, your own words, health and times when you save.</span>
    {/if}
  </p>
</form>
