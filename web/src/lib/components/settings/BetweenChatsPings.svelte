<script lang="ts">
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import { send, type Permissions } from "$lib/api";
  import * as Select from "$lib/components/ui/select";
  import { toast } from "$lib/toast.svelte";
  import SettingCard from "./SettingCard.svelte";

  // Pings between chats (`[between_chats] pings`): off, shadow or on. Saved to config.toml with the page's revision,
  // which a save moves, so `revision` is bound to the page's. Dom reads it on every use.
  let {
    revision = $bindable(),
    pings,
    onsaved,
  }: {
    revision: string;
    pings: Permissions["between_chats_pings"];
    onsaved: (result: Permissions) => void;
  } = $props();
  const MODES: { value: Permissions["between_chats_pings"]; label: string; detail: string }[] = [
    { value: "off", label: "Off", detail: "Only the short alert when someone mentions you or replies to you." },
    { value: "shadow", label: "Shadow", detail: "The same alert; Between chats shows what Dom would have done." },
    { value: "on", label: "On", detail: "Dom tells you in his words, knows he did, and passes your answer back." },
  ];
  let saving = $state(false);

  async function save(value: string) {
    if (saving || value === pings) return;
    saving = true;
    try {
      const result = await send<Permissions>("/api/permissions/between-chats", { revision, pings: value });
      revision = result.revision;
      onsaved(result);
      toast.show("ok", `Pings between chats: ${MODES.find((mode) => mode.value === value)!.label.toLowerCase()}.`);
    } catch {
      // send() already showed why
    } finally {
      saving = false;
    }
  }
</script>

<SettingCard
  id="between-chats-card"
  title="When someone asks for you"
  description="When someone in a group or a friend's DM asks for you, Dom tells you in your DM and, in that chat, knows he did. Your rules and each chat's switch are on Today → Between chats."
>
  <div class="flex flex-wrap items-center gap-2">
    <span id="between-chats-pings-label" class="text-sm font-medium">Pings</span>
    <Select.Root type="single" value={pings} onValueChange={save}>
      <Select.Trigger class="h-8 w-32" aria-labelledby="between-chats-pings-label" disabled={saving}>
        {MODES.find((mode) => mode.value === pings)?.label}
      </Select.Trigger>
      <Select.Content>
        {#each MODES as mode (mode.value)}
          <Select.Item value={mode.value} label={mode.label} />
        {/each}
      </Select.Content>
    </Select.Root>
    {#if saving}
      <span role="status" class="flex items-center gap-1.5 text-xs text-muted-foreground">
        <LoaderCircle class="size-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…
      </span>
    {/if}
  </div>
  <p class="text-sm text-muted-foreground">{MODES.find((mode) => mode.value === pings)?.detail}</p>
</SettingCard>
