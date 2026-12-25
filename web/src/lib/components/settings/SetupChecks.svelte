<script lang="ts">
  import type { SetupCheck } from "$lib/api";

  // One row's live check results.
  let { checks, title }: { checks: SetupCheck[] | undefined; title: string } = $props();
</script>

{#if checks}
  <ul class="grid gap-1 text-sm" aria-label={`${title} checks`}>
    {#each checks as item (item.id)}
      <li class={item.status === "fail" ? "text-coral" : item.status === "warn" ? "text-status-held" : "text-muted-foreground"}>
        {item.status === "ok" ? "✓" : item.status === "fail" ? "✕" : "!"} {item.name}{item.detail ? `: ${item.detail}` : ""}
      </li>
    {/each}
  </ul>
{/if}
