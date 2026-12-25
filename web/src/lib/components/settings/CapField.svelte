<script lang="ts">
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Input } from "$lib/components/ui/input";

  // One cap's dollar field. Each look sets the input's own size.
  let { id, label, help, get, set, problem, disabled, inputClass }: {
    id: string; label: string; help: string; get: () => string; set: (text: string) => void;
    problem: string | undefined; disabled: boolean; inputClass: string;
  } = $props();
</script>

<div class="grid gap-1.5">
  <span class="flex items-center gap-1">
    <label for={id} class="text-sm">{label}</label>
    {#if help}<InfoGlyph label={`About the ${label.toLowerCase()}`}>{help}</InfoGlyph>{/if}
  </span>
  <div class="relative">
    <span class="pointer-events-none absolute top-1/2 left-3 -translate-y-1/2 text-sm text-muted-foreground" aria-hidden="true">$</span>
    <Input
      {id}
      type="text"
      inputmode="decimal"
      autocomplete="off"
      placeholder="Off"
      class={inputClass}
      aria-invalid={problem ? true : undefined}
      aria-describedby={problem ? `${id}-problem` : undefined}
      {disabled}
      bind:value={get, set}
    />
  </div>
  {#if problem}<p id={`${id}-problem`} role="alert" class="text-sm text-coral">{problem}</p>{/if}
</div>
