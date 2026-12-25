<script lang="ts">
  import Ban from "@lucide/svelte/icons/ban";
  import RotateCcw from "@lucide/svelte/icons/rotate-ccw";
  import Trash from "@lucide/svelte/icons/trash";
  import type { Reminder } from "$lib/api";
  import RowMenu from "$lib/components/kit/RowMenu.svelte";
  import { Badge } from "$lib/components/ui/badge";
  import * as Card from "$lib/components/ui/card";
  import { Checkbox } from "$lib/components/ui/checkbox";
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu";
  import { LINKED } from "$lib/deep-link";
  import type { ReminderSelection } from "./reminder-selection.svelte";

  // One named group of reminders, a row each with its menu.
  let { name, items, reminders, linked, dueLabel, disabled }: {
    name: string; items: Reminder[]; reminders: ReminderSelection; linked: string | null;
    dueLabel: (row: Reminder) => string; disabled: boolean;
  } = $props();
</script>

<Card.Root class="py-0">
  <ul class="divide-y" aria-label={name}>
    {#each items as row (row.id)}
      <li id={`reminder-row-${row.id}`} tabindex="-1" class={row.id === linked ? LINKED : "outline-none"}>
        <div class={["flex items-center gap-3 px-4 py-3", reminders.selected.includes(row.id) && "bg-signal/8"]}>
          {#if reminders.selecting}
            <Checkbox
              id={`reminder-${row.id}`}
              aria-label={`Select reminder ${row.text}`}
              checked={reminders.selected.includes(row.id)}
              onCheckedChange={(on) => reminders.toggle(row.id, on === true)}
            />
          {/if}
          <div class="min-w-0 flex-1">
            <p class="font-medium break-words">{row.text}</p>
            <p class="mt-0.5 flex flex-wrap items-center gap-x-2 gap-y-1 text-sm text-muted-foreground">
              <time datetime={row.due_at ?? row.due}>{dueLabel(row)}</time>
              {#if row.importance !== "normal" || row.repeat}<span>{[row.importance !== "normal" ? row.importance : "", row.repeat].filter(Boolean).join(", ")}</span>{/if}
              {#if row.undeliverable}<Badge variant={row.status === "active" ? "destructive" : "outline"}>{row.status === "active" ? "undeliverable" : row.status}</Badge>{/if}
            </p>
          </div>
          <RowMenu label={`Actions for reminder ${row.text}`} {disabled}>
            {#if row.status === "active"}
              <DropdownMenu.Item onSelect={() => (reminders.cancelling = row)}><Ban aria-hidden="true" /> Cancel reminder</DropdownMenu.Item>
            {:else}
              <DropdownMenu.Item onSelect={() => reminders.reinstate(row)}><RotateCcw aria-hidden="true" /> Reinstate reminder</DropdownMenu.Item>
            {/if}
            <DropdownMenu.Item variant="destructive" onSelect={() => (reminders.deleting = row)}><Trash aria-hidden="true" /> Delete reminder</DropdownMenu.Item>
          </RowMenu>
        </div>
      </li>
    {/each}
  </ul>
</Card.Root>
