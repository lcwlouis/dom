<script lang="ts">
  // Only state reported by this integration belongs here. A saved key says nothing about a live connection.
  type Fact = string | boolean | null;
  let { configured, connected, permitted, working, restart }: {
    configured?: Fact; connected?: Fact; permitted?: Fact; working?: Fact; restart?: Fact;
  } = $props();
  const facts = $derived([
    ["Configured", configured], ["Connected", connected], ["Permitted", permitted],
    ["Working", working], ["Restart needed", restart],
  ] as const);
  // Omitted fields do not apply here. A reported null is genuinely unknown.
  const shown = $derived(facts.filter(([, value]) => value !== undefined));
</script>

<dl class="my-2 flex flex-wrap gap-x-4 gap-y-1 text-xs">
  {#each shown as [label, value]}
    <div class="flex flex-wrap gap-1">
      <dt class="text-muted-foreground">{label}</dt>
      <dd class="font-medium">{typeof value === "string" ? value : value == null ? "Unknown" : value ? "Yes" : "No"}</dd>
    </div>
  {/each}
</dl>
