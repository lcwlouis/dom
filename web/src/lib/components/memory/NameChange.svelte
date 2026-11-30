<script lang="ts">
  import PenLine from "@lucide/svelte/icons/pen-line";
  import { ApiError } from "$lib/api";
  import { Button } from "$lib/components/ui/button";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";

  // One small inline form for an owner-only rename: a button opens a field with the current name, Save runs `apply`,
  // and a refusal (a taken name, a bad name) shows beside the field, so the owner can change the name and try again.
  let {
    label,
    current,
    help,
    maxlength,
    disabled = false,
    apply,
  }: {
    label: string; // "Preferred name", "Rename"
    current: string;
    help?: string; // what a save changes, shown under the field
    maxlength: number; // the server's own limit for this name
    disabled?: boolean;
    apply: (name: string) => Promise<void>;
  } = $props();

  let open = $state(false);
  let name = $state("");
  let busy = $state(false);
  let error = $state("");
  const id = $props.id();

  function show() {
    name = current;
    error = "";
    open = true;
  }

  async function save(event: SubmitEvent) {
    event.preventDefault();
    const next = name.trim();
    if (busy || !next) return;
    busy = true;
    error = "";
    try {
      await apply(next);
      open = false;
    } catch (failure) {
      error = failure instanceof ApiError ? failure.message : "Couldn't save that. Try again.";
    } finally {
      busy = false;
    }
  }
</script>

{#if open}
  <form class="grid w-full min-w-0 gap-2 sm:w-80" onsubmit={save}>
    <Label for={id}>{label}</Label>
    <Input {id} bind:value={name} {maxlength} autocomplete="off" spellcheck="false" aria-invalid={error ? true : undefined} aria-describedby={`${id}-note`} />
    <p id={`${id}-note`} class={error ? "text-sm text-coral" : "text-sm text-muted-foreground"} role={error ? "alert" : undefined}>
      {error || (disabled ? "Save or discard the note's changes first." : help) || ""}
    </p>
    <div class="flex flex-wrap gap-2">
      <Button type="submit" size="sm" disabled={disabled || busy || !name.trim() || name.trim() === current}>{busy ? "Saving…" : "Save"}</Button>
      <Button type="button" variant="outline" size="sm" disabled={busy} onclick={() => (open = false)}>Cancel</Button>
    </div>
  </form>
{:else}
  <Button variant="secondary" size="sm" {disabled} onclick={show}>
    <PenLine aria-hidden="true" /> {label}
  </Button>
{/if}
