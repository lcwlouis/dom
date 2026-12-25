<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import { onMount, untrack } from "svelte";
  import { getJSON, send, type AssistantView } from "$lib/api";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Button } from "$lib/components/ui/button";
  import { Input } from "$lib/components/ui/input";
  import { toast } from "$lib/toast.svelte";
  import SettingCard from "./SettingCard.svelte";

  // Assistant mode's schedule ([assistant] morning and evening) and what became of each message's last day. The switch
  // itself is the row above, in "What Dom may do". A save takes the revision that came with the times shown and hands
  // the page the one it returns; the scheduler reads the times on every tick, so a save applies at once.
  let { revision = $bindable(), enabled }: { revision: string; enabled: boolean } = $props();

  const NAMES = { morning: "Morning plan", evening: "Evening wrap-up" } as const;
  let view = $state<AssistantView | null>(null);
  let failed = $state("");
  let draft = $state<Record<"morning" | "evening", string>>({ morning: "", evening: "" });
  let saving = $state(false);
  const changed = $derived(view !== null && view.messages.some((message) => message.time !== draft[message.id]));

  let newest = 0; // the last read started: an earlier one that answers after it is out of date
  let reading: Promise<void> = Promise.resolve();

  async function load() {
    const turn = ++newest;
    try {
      const loaded = await getJSON<AssistantView>("/api/assistant");
      if (turn !== newest) return;
      if (view === null || !changed) {
        draft = Object.fromEntries(loaded.messages.map((message) => [message.id, message.time])) as typeof draft;
      }
      view = loaded;
      failed = "";
    } catch (error) {
      if (turn !== newest) return;
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }
  onMount(() => void (reading = load()));
  // Another save on the page, or the switch above, moved the file: read the schedule and the outcomes again. The switch
  // shows its new side before it is saved, so only the revision says that it was.
  $effect(() => {
    void revision;
    untrack(() => { if (view !== null) reading = load(); });
  });

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!view || !changed || saving) return;
    saving = true;
    try {
      await reading; // with the revision from before the switch, the save would be refused as out of date
      if (failed) return;
      const result = await send<AssistantView>("/api/assistant/schedule", {
        revision: view.revision, morning: draft.morning, evening: draft.evening,
      });
      view = result;
      revision = result.revision;
      toast.show("ok", "Assistant schedule saved.");
    } catch {
      // send() already showed why
    } finally {
      saving = false;
    }
  }

  const when = (iso: string) => new Date(iso).toLocaleString(undefined, { weekday: "short", hour: "2-digit", minute: "2-digit" });
</script>

{#snippet description()}
  The time of each message in your timezone{view ? ` (${view.timezone})` : ""}. Leave one empty to turn it off.
  A message goes out once a day, and late only within three hours of its time. It waits while Dom is asleep, and
  says nothing on a day with nothing to say.
{/snippet}

{#snippet footer()}
  <Button type="submit" disabled={!changed || saving}>
    {#if saving}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…{:else}Save schedule{/if}
  </Button>
  <p class="text-sm text-muted-foreground">Applies at once.</p>
{/snippet}

<SettingCard
  id="assistant-schedule"
  title="Assistant schedule"
  {description}
  form={view && !failed ? { onsubmit: save } : undefined}
  footer={view && !failed ? footer : undefined}
>
  {#if failed}
    <StatusNote title="Could not load the schedule" detail={failed} />
  {:else if view}
    {#each view.messages as message (message.id)}
      <div class="grid gap-1.5 sm:grid-cols-[12rem_auto_1fr] sm:items-center sm:gap-4">
        <label for={`assistant-${message.id}`} class="text-sm font-medium">{NAMES[message.id]}</label>
        <Input id={`assistant-${message.id}`} class="w-32" type="time" bind:value={draft[message.id]} />
        <p class="text-sm text-muted-foreground" aria-live="polite">
          {#if !enabled}
            Assistant mode is off.
          {:else if message.last}
            Last, {message.last.day}: {message.last.label.charAt(0).toLowerCase() + message.last.label.slice(1)}
            ({when(message.last.at)})
          {:else if message.time}
            Not sent yet.
          {:else}
            Off.
          {/if}
        </p>
      </div>
    {/each}
  {:else}
    <Skeleton shape="lines" />
  {/if}
</SettingCard>
