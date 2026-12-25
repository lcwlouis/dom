<script lang="ts">
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";
  import Confirm from "./Confirm.svelte";
  import { plural, type ReminderSelection } from "./reminder-selection.svelte";

  // Every question Reminders asks before it writes. `contentClass` sizes the new-time dialog for its look.
  let { reminders, contentClass = undefined }: { reminders: ReminderSelection; contentClass?: string } = $props();
</script>

<Confirm
  bind:open={() => reminders.cancelling !== null, (open) => !open && (reminders.cancelling = null)}
  title="Cancel this reminder?"
  description="Dom won't remind you of this. It stays in the list as cancelled."
  keep="Keep it"
  action="Cancel reminder"
  onconfirm={() => reminders.cancelling && reminders.page.write("/api/work/reminders/cancel", { id: reminders.cancelling.id, expected: reminders.cancelling.created_at })}
/>
<Confirm
  bind:open={() => reminders.deleting !== null, (open) => !open && (reminders.deleting = null)}
  title="Delete this reminder?"
  description="A copy is saved to the deletion archive."
  keep="Keep it"
  action="Delete reminder"
  onconfirm={() => reminders.deleting && reminders.page.write("/api/work/reminders/delete", { id: reminders.deleting.id, expected: reminders.deleting.created_at })}
/>
<Confirm
  bind:open={() => reminders.bulk !== null, (open) => !open && (reminders.bulk = null)}
  title={reminders.bulk === "cancel" ? `Cancel ${plural(reminders.active.length)}?` : reminders.bulk === "reinstate" ? `Reinstate ${plural(reminders.revivable.length)}?` : `Delete ${plural(reminders.chosen.length)}?`}
  description={reminders.bulk === "cancel"
    ? `Dom won't remind you of these. They stay in the list as cancelled.${reminders.active.length < reminders.chosen.length ? " Selected reminders that are already done or cancelled are left as they are." : ""}`
    : reminders.bulk === "reinstate"
      ? `Dom will remind you of these again, at the same time. A repeating one picks up at its next time.${reminders.settled.length > reminders.revivable.length ? " A one-off whose time has passed needs a new time, so reinstate it by itself." : ""}${reminders.active.length ? " Selected reminders that are already active are left as they are." : ""}`
      : "A copy of each is saved to the deletion archive."}
  keep="Keep them"
  action={reminders.bulk === "cancel" ? "Cancel reminders" : reminders.bulk === "reinstate" ? "Reinstate reminders" : "Delete reminders"}
  destructive={reminders.bulk !== "reinstate"}
  onconfirm={() => reminders.bulk && reminders.runBulk(reminders.bulk)}
/>
<AlertDialog.Root bind:open={() => reminders.rescheduling !== null, (open) => !open && (reminders.rescheduling = null)}>
  <AlertDialog.Content class={contentClass}>
    <AlertDialog.Header>
      <AlertDialog.Title>Reinstate this reminder?</AlertDialog.Title>
      <AlertDialog.Description>Its time has passed. Pick a new time and Dom will remind you of it then.</AlertDialog.Description>
    </AlertDialog.Header>
    <div class="grid gap-2">
      <Label for="reminder-new-time">New time</Label>
      <Input id="reminder-new-time" type="datetime-local" bind:value={reminders.newTime} />
    </div>
    <AlertDialog.Footer>
      <AlertDialog.Cancel variant="outline">Keep it as it is</AlertDialog.Cancel>
      <AlertDialog.Action
        disabled={!reminders.newTime}
        onclick={() => {
          const row = reminders.rescheduling;
          reminders.rescheduling = null;
          if (row) reminders.page.write("/api/work/reminders/reinstate", { id: row.id, expected: row.created_at, when: reminders.newTime });
        }}
      >
        Reinstate reminder
      </AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
