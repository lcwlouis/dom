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

  async function saveFollowUps(value: string) {
    if (saving || value === followUps) return;
    saving = true;
    try {
      const result = await send<Permissions>("/api/permissions/between-chats/follow-ups", { revision, follow_ups: value });
      revision = result.revision;
      onsaved(result);
      toast.show("ok", `Follow-ups: ${FOLLOW_UP_MODES.find((mode) => mode.value === value)!.label.toLowerCase()}.`);
    } catch {
      // send() already showed why
    } finally {
      saving = false;
    }
  }

  async function savePassOn(value: string) {
    if (saving || value === passOn) return;
    saving = true;
    try {
      const result = await send<Permissions>("/api/permissions/between-chats/pass-on", { revision, pass_on: value });
      revision = result.revision;
      onsaved(result);
      toast.show("ok", `Passing news on: ${PASS_ON_MODES.find((mode) => mode.value === value)!.label.toLowerCase()}.`);
    } catch {
      // send() already showed why
    } finally {
      saving = false;
    }
  }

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
  description="When someone in a group or a friend's DM asks for you, Dom tells you in your DM and, in that chat, knows he did. With follow-ups, he checks back on something someone told him, in the chat where they said it. Passing news on: news from a group, for someone who missed it, never from a DM. Your rules and each chat's switch are on Today → Between chats."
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
  <div class="flex flex-wrap items-center gap-2">
    <span id="between-chats-follow-ups-label" class="text-sm font-medium">Follow-ups</span>
    <Select.Root type="single" value={followUps} onValueChange={saveFollowUps}>
      <Select.Trigger class="h-8 w-32" aria-labelledby="between-chats-follow-ups-label" disabled={saving}>
        {FOLLOW_UP_MODES.find((mode) => mode.value === followUps)?.label}
      </Select.Trigger>
      <Select.Content>
        {#each FOLLOW_UP_MODES as mode (mode.value)}
          <Select.Item value={mode.value} label={mode.label} />
        {/each}
      </Select.Content>
    </Select.Root>
  </div>
  <p class="text-sm text-muted-foreground">{FOLLOW_UP_MODES.find((mode) => mode.value === followUps)?.detail}</p>
  <div class="flex flex-wrap items-center gap-2">
    <span id="between-chats-pass-on-label" class="text-sm font-medium">Passing news on</span>
    <Select.Root type="single" value={passOn} onValueChange={savePassOn}>
      <Select.Trigger class="h-8 w-32" aria-labelledby="between-chats-pass-on-label" disabled={saving}>
        {PASS_ON_MODES.find((mode) => mode.value === passOn)?.label}
      </Select.Trigger>
      <Select.Content>
        {#each PASS_ON_MODES as mode (mode.value)}
          <Select.Item value={mode.value} label={mode.label} />
        {/each}
      </Select.Content>
    </Select.Root>
  </div>
  <p class="text-sm text-muted-foreground">{PASS_ON_MODES.find((mode) => mode.value === passOn)?.detail}</p>
</SettingCard>
