<script lang="ts">
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import Moon from "@lucide/svelte/icons/moon";
  import Plus from "@lucide/svelte/icons/plus";
  import X from "@lucide/svelte/icons/x";
  import { untrack } from "svelte";
  import type { ScheduledJob } from "$lib/api";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Input } from "$lib/components/ui/input";
  import { cn } from "$lib/utils";

  export type JobDraft = {
    title: string;
    instruction: string;
    queries: string[];
    days: number;
    at: string;
  };

  let {
    initial = null,
    timezone,
    sleep,
    nowLocalTime,
    nowWeekday,
    searchAvailable,
    busy = false,
    onsubmit,
    oncancel,
  }: {
    initial?: ScheduledJob | null;
    timezone: string;
    sleep: { start: string; end: string };
    nowLocalTime: string;
    nowWeekday: number;
    searchAvailable: boolean;
    busy?: boolean;
    onsubmit: (draft: JobDraft) => Promise<void> | void;
    oncancel: () => void;
  } = $props();

  const DAYS = [
    { bit: 1, short: "Mon", name: "Monday" },
    { bit: 2, short: "Tue", name: "Tuesday" },
    { bit: 4, short: "Wed", name: "Wednesday" },
    { bit: 8, short: "Thu", name: "Thursday" },
    { bit: 16, short: "Fri", name: "Friday" },
    { bit: 32, short: "Sat", name: "Saturday" },
    { bit: 64, short: "Sun", name: "Sunday" },
  ] as const;

  let title = $state(untrack(() => initial?.title ?? ""));
  let instruction = $state(untrack(() => initial?.instruction ?? ""));
  let queries = $state<string[]>(untrack(() => (initial?.queries.length ? [...initial.queries] : [])));
  let days = $state<number>(untrack(() => initial?.days ?? 31));
  let at = $state<string>(untrack(() => initial?.at ?? "08:00"));

  const isEdit = $derived(initial !== null);
  const idPrefix = $derived(initial ? `job-edit-${initial.id}` : "job-new");

  function inSleepHours(clock: string): boolean {
    if (!/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(clock)) return false;
    const { start, end } = sleep;
    if (start === end) return false;
    if (start < end) return clock >= start && clock < end;
    return clock >= start || clock < end;
  }

  const codePointLength = (text: string) => Array.from(text).length;

  const trimmedTitle = $derived(title.trim());
  const trimmedInstruction = $derived(instruction.trim());
  const titleLength = $derived(codePointLength(trimmedTitle));
  const instructionLength = $derived(codePointLength(trimmedInstruction));
  const cleanedQueries = $derived(queries.map((q) => q.trim()).filter((q) => q.length > 0));
  const clockValid = $derived(/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(at));
  const sleepWarning = $derived(clockValid && inSleepHours(at));
  const needsSearchWarning = $derived(cleanedQueries.length > 0 && !searchAvailable);
  const waitsForTomorrow = $derived(
    Boolean(
      initial?.today_slot_done &&
        clockValid &&
        (days & (1 << nowWeekday)) !== 0 &&
        at > nowLocalTime,
    ),
  );

  const titleError = $derived(
    titleLength > 60 ? "Title must be 60 characters or fewer." : "",
  );
  const instructionError = $derived(
    instructionLength > 1000 ? "Instruction must be 1,000 characters or fewer." : "",
  );
  const queryError = $derived(
    cleanedQueries.some((q) => codePointLength(q) > 120) ? "Each search query must be 120 characters or fewer." : "",
  );
  const valid = $derived(
    titleLength > 0 &&
      titleLength <= 60 &&
      instructionLength > 0 &&
      instructionLength <= 1000 &&
      days >= 1 &&
      days <= 127 &&
      clockValid &&
      !queryError &&
      cleanedQueries.length <= 2,
  );

  function toggleDay(bit: number) {
    days = days & bit ? days & ~bit : days | bit;
  }

  function addQuery() {
    if (queries.length < 2) queries = [...queries, ""];
  }

  function removeQuery(index: number) {
    queries = queries.filter((_, i) => i !== index);
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    if (!valid || busy) return;
    await onsubmit({
      title: trimmedTitle,
      instruction: trimmedInstruction,
      queries: cleanedQueries,
      days,
      at,
    });
  }
</script>

<Card.Root class="border-signal/35">
  <form onsubmit={submit} novalidate class="grid gap-4">
    <Card.Header>
      <Card.Title class="text-base">{isEdit ? `Edit “${initial!.title}”` : "New scheduled job"}</Card.Title>
      <Card.Description>
        {isEdit
          ? "Changes apply straight away. Dom only searches the queries listed here and sends one screened text message to your DM."
          : "Runs on your schedule in your DM. Leave search queries empty for a job that doesn't search the web."}
      </Card.Description>
    </Card.Header>
    <Card.Content class="grid gap-4">
      <div class="grid gap-1.5">
        <div class="flex items-center justify-between gap-2">
          <label for={`${idPrefix}-title`} class="text-sm font-medium">Title</label>
          <span class="font-mono text-xs text-muted-foreground">{titleLength}/60</span>
        </div>
        <Input
          id={`${idPrefix}-title`}
          type="text"
          placeholder="Morning tech brief"
          disabled={busy}
          aria-invalid={titleError ? true : undefined}
          bind:value={title}
        />
        {#if titleError}<p role="alert" class="text-xs text-coral">{titleError}</p>{/if}
      </div>

      <div class="grid gap-3 sm:grid-cols-[minmax(0,25rem)_minmax(8rem,14rem)] sm:items-start sm:gap-6">
        <fieldset class="grid min-w-0 gap-2">
          <legend class="sr-only">Days</legend>
          <div class="flex flex-wrap items-center gap-3">
            <span class="text-sm font-medium" aria-hidden="true">Days</span>
            <div class="flex flex-wrap gap-1">
              <Button type="button" aria-pressed={days === 127} variant={days === 127 ? "secondary" : "ghost"} size="xs" disabled={busy} onclick={() => (days = 127)}>Daily</Button>
              <Button type="button" aria-pressed={days === 31} variant={days === 31 ? "secondary" : "ghost"} size="xs" disabled={busy} onclick={() => (days = 31)}>Weekdays</Button>
              <Button type="button" aria-pressed={days === 96} variant={days === 96 ? "secondary" : "ghost"} size="xs" disabled={busy} onclick={() => (days = 96)}>Weekends</Button>
            </div>
          </div>
          <div class="flex flex-wrap gap-1.5" role="group" aria-label="Days of the week">
            {#each DAYS as day (day.bit)}
              {@const active = (days & day.bit) !== 0}
              <button
                type="button"
                aria-pressed={active}
                aria-label={day.name}
                disabled={busy}
                onclick={() => toggleDay(day.bit)}
                class={cn(
                  "h-8 min-w-11 rounded-lg border px-2.5 text-xs font-medium transition-colors",
                  active
                    ? "border-signal bg-signal/15 text-signal-strong"
                    : "border-border bg-raised/40 text-muted-foreground hover:text-foreground",
                )}
              >
                {day.short}
              </button>
            {/each}
          </div>
          {#if days === 0}<p role="alert" class="text-xs text-coral">Pick at least one day.</p>{/if}
        </fieldset>

        <div class="grid gap-1.5">
          <span class="flex items-center gap-1">
            <label for={`${idPrefix}-at`} class="text-sm font-medium">Time</label>
            <InfoGlyph label="About job time">Local time in {timezone}. If Dom is down, asleep or busy, a job runs up to 3 hours late and is skipped after that.</InfoGlyph>
          </span>
          <div class="flex items-center gap-2">
            <Input
              id={`${idPrefix}-at`}
              type="time"
              class="w-32 font-mono"
              disabled={busy}
              aria-invalid={!clockValid || undefined}
              bind:value={at}
            />
            {#if sleepWarning}
              <InfoGlyph icon={Moon} label="Inside Dom's sleep hours" class="text-amber">
                Inside Dom's sleep hours ({sleep.start}–{sleep.end}). He waits until he wakes to send it, within 3 hours of this time.
              </InfoGlyph>
            {/if}
          </div>
        </div>
      </div>

      {#if sleepWarning}
        <p class="flex items-center gap-2 rounded-lg border border-amber/35 bg-amber/10 px-3 py-2 text-xs text-foreground">
          <Moon class="size-3.5 shrink-0 text-amber" aria-hidden="true" />
          <span>{at} falls inside Dom's sleep hours ({sleep.start}–{sleep.end}). This job will wait until he wakes, up to 3 hours late.</span>
        </p>
      {/if}

      {#if waitsForTomorrow}
        <p class="rounded-lg border border-signal/35 bg-signal/10 px-3 py-2 text-xs text-foreground">
          Today's slot already ran, so moving this to a later time today takes effect on the next scheduled day.
        </p>
      {/if}

      <div class="grid gap-1.5">
        <div class="flex items-center justify-between gap-2">
          <span class="flex items-center gap-1">
            <label for={`${idPrefix}-instruction`} class="text-sm font-medium">Instruction</label>
            <InfoGlyph label="About job instruction">
              Tell Dom what to write in his own voice, and when to stay quiet (for example “only tell me if it moved more than 1%”).
            </InfoGlyph>
          </span>
          <span class="font-mono text-xs text-muted-foreground">{instructionLength}/1000</span>
        </div>
        <textarea
          id={`${idPrefix}-instruction`}
          rows={3}
          placeholder="Summarise the top three tech headlines in 2–3 short sentences."
          disabled={busy}
          aria-invalid={instructionError ? true : undefined}
          bind:value={instruction}
          class="border-input bg-background ring-offset-background placeholder:text-muted-foreground focus-visible:border-ring focus-visible:ring-ring/50 flex min-h-20 w-full rounded-md border px-3 py-2 text-sm shadow-xs outline-none focus-visible:ring-[3px] disabled:cursor-not-allowed disabled:opacity-50"
        ></textarea>
        {#if instructionError}<p role="alert" class="text-xs text-coral">{instructionError}</p>{/if}
      </div>

      <div class="grid gap-2">
        <div class="flex flex-wrap items-center justify-between gap-2">
          <span class="flex items-center gap-1 text-sm font-medium">
            Web search queries
            <InfoGlyph label="About search queries">
              Up to 2 fixed queries sent to your search provider before Dom writes. Use {"{today}"} for the local date. Leave empty for no web search.
            </InfoGlyph>
          </span>
          {#if queries.length < 2}
            <Button type="button" variant="ghost" size="xs" disabled={busy} onclick={addQuery}>
              <Plus data-icon="inline-start" aria-hidden="true" /> Add search query
            </Button>
          {/if}
        </div>
        {#if queries.length === 0}
          <p class="text-xs text-muted-foreground">No web search. Dom writes from his notes and your instruction alone.</p>
        {:else}
          <div class="grid gap-2">
            {#each queries as _, index (index)}
              <div class="flex items-center gap-2">
                <Input
                  id={`${idPrefix}-query-${index}`}
                  type="text"
                  placeholder={`Search query ${index + 1}, e.g. top tech headlines {today}`}
                  aria-label={`Search query ${index + 1}`}
                  disabled={busy}
                  bind:value={queries[index]}
                />
                <IconButton
                  icon={X}
                  label={`Remove search query ${index + 1}`}
                  disabled={busy}
                  onclick={() => removeQuery(index)}
                />
              </div>
            {/each}
          </div>
        {/if}
        {#if queryError}<p role="alert" class="text-xs text-coral">{queryError}</p>{/if}
        {#if needsSearchWarning}
          <p class="text-xs text-coral">Web search isn't configured yet. Set up Search under Settings → Models, or remove the queries.</p>
        {/if}
      </div>
    </Card.Content>
    <Card.Footer class="flex-wrap gap-2">
      <Button type="submit" disabled={!valid || busy}>
        {#if busy}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…{:else}{isEdit ? "Save changes" : "Create job"}{/if}
      </Button>
      <Button type="button" variant="ghost" disabled={busy} onclick={oncancel}>Cancel</Button>
    </Card.Footer>
  </form>
</Card.Root>
