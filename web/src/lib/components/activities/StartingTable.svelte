<script lang="ts">
  import type { ActivitiesData, PacChat } from "$lib/api";
  import Segmented from "$lib/components/kit/Segmented.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { familyName } from "./pac";

  // Turning a chat on (PAC §2): its starting table, once. Each kind of activity at the level its class (Groups or
  // Friends) gives it; the owner can change any here, and only the rows they change are saved for this chat, so the
  // rest keep following the class. Turning on is held behind the note like any new line, and Undo turns it off again.
  let {
    chat = $bindable(),
    data,
    hold,
    busy = false,
    onconfirm,
  }: {
    chat: PacChat | null;
    data: ActivitiesData;
    hold: number;
    busy?: boolean;
    onconfirm: (chat: PacChat, setup: Record<string, "general" | "nothing">) => void;
  } = $props();

  let changes = $state<Record<string, "general" | "nothing">>({});
  $effect(() => {
    if (chat) changes = {};
  });

  const classLevel = (family: string): "general" | "nothing" => {
    const row = data.levels.rows.find((item) => item.family === family);
    return row?.cells[chat?.class ?? "groups"]?.level === "nothing" ? "nothing" : "general";
  };
  const classWord = $derived(chat?.class === "friends" ? "friend DMs" : "groups");
</script>

<AlertDialog.Root open={chat !== null} onOpenChange={(open) => !open && (chat = null)}>
  <AlertDialog.Content class="max-h-[90dvh] overflow-y-auto sm:max-w-lg">
    {#if chat}
      {@const current = chat}
      <AlertDialog.Header>
        <AlertDialog.Title>Turn on {current.title}?</AlertDialog.Title>
        <AlertDialog.Description>
          It hears each kind of activity at the level {classWord} have. Change any here: only what you change is saved
          for {current.title}. It hears nothing until your note arrives and {hold} s pass, and Undo turns it off again.
        </AlertDialog.Description>
      </AlertDialog.Header>
      <ul class="grid divide-y rounded-lg border" aria-label={`What ${current.title} would hear`}>
        {#each data.families as family (family.family)}
          {@const level = changes[`f:${family.family}`] ?? classLevel(family.family)}
          <li class="flex flex-wrap items-center justify-between gap-x-3 gap-y-2 px-3 py-2.5">
            <div class="min-w-0">
              <p class="text-sm font-medium">{familyName(family.family)}{#if changes[`f:${family.family}`]}<span class="ml-1.5 text-meta font-normal text-signal-strong">changed</span>{/if}</p>
              <p class="text-meta text-muted-foreground">{level === "nothing" ? "Hears nothing of it" : family.general.sentence}</p>
            </div>
            <Segmented
              name={`setup-${family.family}`}
              label={`${familyName(family.family)} in ${current.title}`}
              size="sm"
              class="w-44"
              value={level}
              options={[{ value: "general", label: "General" }, { value: "nothing", label: "Nothing" }]}
              onchange={(next) => {
                const copy = { ...changes };
                if (next === classLevel(family.family)) delete copy[`f:${family.family}`];
                else copy[`f:${family.family}`] = next;
                changes = copy;
              }}
            />
          </li>
        {/each}
      </ul>
      <AlertDialog.Footer>
        <AlertDialog.Cancel variant="outline">Not now</AlertDialog.Cancel>
        <AlertDialog.Action variant="default" disabled={busy} onclick={() => { onconfirm(current, changes); chat = null; }}>Turn on</AlertDialog.Action>
      </AlertDialog.Footer>
    {/if}
  </AlertDialog.Content>
</AlertDialog.Root>
