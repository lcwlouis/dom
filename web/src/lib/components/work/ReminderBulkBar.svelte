<script lang="ts">
  import { Button } from "$lib/components/ui/button";
  import { Checkbox } from "$lib/components/ui/checkbox";
  import { plural, type ReminderSelection } from "./reminder-selection.svelte";

  // The actions on what is selected among the reminders shown.
  let { reminders, shown }: { reminders: ReminderSelection; shown: { id: string }[] } = $props();

  const all = $derived(shown.length > 0 && shown.every((row) => reminders.selected.includes(row.id)));
</script>

{#if reminders.selecting}
  <!-- Sticky on a phone, so the bulk actions stay in reach while picking from a long list. -->
  <div
    role="toolbar"
    aria-label="Selected reminders"
    class="sticky top-0 z-10 mb-3 flex flex-wrap items-center gap-x-4 gap-y-2 rounded-xl border bg-surface/95 px-4 py-2.5 backdrop-blur"
  >
    <label class="flex items-center gap-2 text-sm font-medium">
      <Checkbox
        checked={all}
        indeterminate={reminders.chosen.length > 0 && !all}
        disabled={shown.length === 0}
        onCheckedChange={(on) => (reminders.selected = on ? shown.map((row) => row.id) : [])}
      />
      Select all
    </label>
    <span class="text-sm text-muted-foreground" role="status">{reminders.chosen.length ? `${reminders.chosen.length} selected` : "None selected"}</span>
    <div class="ml-auto flex flex-wrap gap-2">
      {#if reminders.view === "upcoming"}
        <Button variant="outline" size="sm" disabled={reminders.page.busy || reminders.active.length === 0} aria-label={`Cancel ${plural(reminders.active.length)} selected`} onclick={() => (reminders.bulk = "cancel")}>
          Cancel{reminders.active.length ? ` ${reminders.active.length}` : ""}
        </Button>
      {:else}
        <Button variant="outline" size="sm" disabled={reminders.page.busy || reminders.revivable.length === 0} aria-label={`Reinstate ${plural(reminders.revivable.length)} selected`} onclick={() => (reminders.bulk = "reinstate")}>
          Reinstate{reminders.revivable.length ? ` ${reminders.revivable.length}` : ""}
        </Button>
      {/if}
      <Button variant="destructive" size="sm" disabled={reminders.page.busy || reminders.chosen.length === 0} aria-label={`Delete ${plural(reminders.chosen.length)} selected`} onclick={() => (reminders.bulk = "delete")}>
        Delete{reminders.chosen.length ? ` ${reminders.chosen.length}` : ""}
      </Button>
    </div>
  </div>
{/if}
