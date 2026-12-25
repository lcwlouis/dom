<script lang="ts">
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import { send, type Permissions } from "$lib/api";
  import * as Select from "$lib/components/ui/select";
  import { toast } from "$lib/toast.svelte";
  import SettingCard from "./SettingCard.svelte";

  // Pings, follow-ups and passing news on between chats (`[between_chats] pings`, `follow_ups`, `pass_on`). Saved to config.toml with the page's
  // revision, which a save moves, so `revision` is bound to the page's. Dom reads them on every use.
  let {
    revision = $bindable(),
    pings,
    followUps,
    passOn,
    onsaved,
  }: {
    revision: string;
    pings: Permissions["between_chats_pings"];
    followUps: Permissions["between_chats_follow_ups"];
    passOn: Permissions["between_chats_pass_on"];
    onsaved: (result: Permissions) => void;
  } = $props();
  const FOLLOW_UP_MODES: { value: Permissions["between_chats_follow_ups"]; label: string; detail: string }[] = [
    { value: "off", label: "Off", detail: "Dom never checks back on what people told him." },
    {
      value: "shadow",
      label: "Shadow",
      detail: "Dom notes what he would check back on, and when; Between chats shows it. He sends nothing.",
    },
    {
      value: "on",
      label: "On",
      detail: "Dom checks back in the chat where it was said: in a reply when he is already talking there, or at a quiet moment.",
    },
  ];
  const PASS_ON_MODES: { value: Permissions["between_chats_pass_on"]; label: string; detail: string }[] = [
    { value: "off", label: "Off", detail: "Dom never passes on what he heard in one chat to another." },
    {
      value: "shadow",
      label: "Shadow",
      detail:
        "Dom notes news from a group he would pass on (to someone who was there and missed it, or to another group, on a card for you), and Between chats shows it. He sends nothing and asks you nothing.",
    },
    {
      value: "on",
      label: "On",
      detail:
        "Dom drafts news from a group in his own words and asks you on a card, at most two a day. Nothing goes until you approve it, and who may hear it is checked again at the send.",
    },
  ];
  const MODES: { value: Permissions["between_chats_pings"]; label: string; detail: string }[] = [
    { value: "off", label: "Off", detail: "Only the short alert when someone mentions you or replies to you." },
    { value: "shadow", label: "Shadow", detail: "The same alert; Between chats shows what Dom would have done." },
    { value: "on", label: "On", detail: "Dom tells you in his words, knows he did, and passes your answer back." },
  ];
  let saving = $state(false);

  type Mode = { value: string; label: string; detail: string };

  async function saveMode(path: string, key: string, current: string, value: string, modes: Mode[], prefix: string) {
    if (saving || value === current) return;
    saving = true;
    try {
      const result = await send<Permissions>(path, { revision, [key]: value });
      revision = result.revision;
      onsaved(result);
      toast.show("ok", `${prefix}: ${modes.find((mode) => mode.value === value)!.label.toLowerCase()}.`);
    } catch {
      // send() already showed why
    } finally {
      saving = false;
    }
  }
</script>

{#snippet modeRow(id: string, label: string, value: string, modes: Mode[], choose: (value: string) => void, showSaving = false)}
  <div class="flex flex-wrap items-center gap-2">
    <span {id} class="text-sm font-medium">{label}</span>
    <Select.Root type="single" {value} onValueChange={choose}>
      <Select.Trigger class="h-8 w-32" aria-labelledby={id} disabled={saving}>
        {modes.find((mode) => mode.value === value)?.label}
      </Select.Trigger>
      <Select.Content>
        {#each modes as mode (mode.value)}
          <Select.Item value={mode.value} label={mode.label} />
        {/each}
      </Select.Content>
    </Select.Root>
    {#if showSaving}
      <span role="status" class="flex items-center gap-1.5 text-xs text-muted-foreground">
        <LoaderCircle class="size-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…
      </span>
    {/if}
  </div>
  <p class="text-sm text-muted-foreground">{modes.find((mode) => mode.value === value)?.detail}</p>
{/snippet}

<SettingCard
  id="between-chats-card"
  title="When someone asks for you"
  description="When someone in a group or a friend's DM asks for you, Dom tells you in your DM and, in that chat, knows he did. With follow-ups, he checks back on something someone told him, in the chat where they said it. Passing news on: news from a group, for someone who missed it, never from a DM. Your rules and each chat's switch are on Today → Between chats."
>
  {@render modeRow("between-chats-pings-label", "Pings", pings, MODES,
    (value) => saveMode("/api/permissions/between-chats", "pings", pings, value, MODES, "Pings between chats"), saving)}
  {@render modeRow("between-chats-follow-ups-label", "Follow-ups", followUps, FOLLOW_UP_MODES,
    (value) => saveMode("/api/permissions/between-chats/follow-ups", "follow_ups", followUps, value, FOLLOW_UP_MODES, "Follow-ups"))}
  {@render modeRow("between-chats-pass-on-label", "Passing news on", passOn, PASS_ON_MODES,
    (value) => saveMode("/api/permissions/between-chats/pass-on", "pass_on", passOn, value, PASS_ON_MODES, "Passing news on"))}
</SettingCard>
