<script lang="ts">
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import { untrack } from "svelte";
  import { send, type JobSpendLimit, type JobsLimits, type Permissions } from "$lib/api";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { Button } from "$lib/components/ui/button";
  import { Input } from "$lib/components/ui/input";
  import { Switch } from "$lib/components/ui/switch";
  import { toast } from "$lib/toast.svelte";
  import SettingCard from "./SettingCard.svelte";

  // Scheduled-job limits (`[jobs]` in config.toml): daily budget, per-run budget and active job count.
  // Each limit can be set to a number or "No limit" (saved as "unlimited"). Read per tick, so saves apply at once.
  let {
    revision = $bindable(),
    limits,
    onsaved,
  }: {
    revision: string;
    limits: JobsLimits;
    onsaved: (result: Permissions) => void;
  } = $props();

  const DEFAULTS = { day: "0.30", run: "0.10", active: "10" } as const;

  let dayUnlimited = $state(untrack(() => limits.day_usd === "unlimited"));
  let runUnlimited = $state(untrack(() => limits.run_usd === "unlimited"));
  let activeUnlimited = $state(untrack(() => limits.active_limit === "unlimited"));

  let dayText = $state(untrack(() => (limits.day_usd === "unlimited" ? DEFAULTS.day : formatUsd(limits.day_usd))));
  let runText = $state(untrack(() => (limits.run_usd === "unlimited" ? DEFAULTS.run : formatUsd(limits.run_usd))));
  let activeText = $state(untrack(() => (limits.active_limit === "unlimited" ? DEFAULTS.active : String(limits.active_limit))));
  let saving = $state(false);

  function formatUsd(value: number): string {
    return Number.isInteger(value) ? String(value) : value.toFixed(Math.max(2, (String(value).split(".")[1] ?? "").length));
  }

  function syncFrom(source: JobsLimits) {
    dayUnlimited = source.day_usd === "unlimited";
    runUnlimited = source.run_usd === "unlimited";
    activeUnlimited = source.active_limit === "unlimited";
    if (source.day_usd !== "unlimited") dayText = formatUsd(source.day_usd);
    else if (!dayText.trim()) dayText = DEFAULTS.day;
    if (source.run_usd !== "unlimited") runText = formatUsd(source.run_usd);
    else if (!runText.trim()) runText = DEFAULTS.run;
    if (source.active_limit !== "unlimited") activeText = String(source.active_limit);
    else if (!activeText.trim()) activeText = DEFAULTS.active;
  }

  function parseUsd(text: string): number | null {
    const trimmed = text.trim();
    if (!trimmed) return null;
    const value = Number(trimmed);
    return Number.isFinite(value) && value >= 0 && value <= limits.max_usd ? Math.round(value * 10000) / 10000 : null;
  }

  function parseCount(text: string): number | null {
    const trimmed = text.trim();
    if (!/^\d+$/.test(trimmed)) return null;
    const value = Number(trimmed);
    return Number.isInteger(value) && value >= 0 && value <= limits.max_active ? value : null;
  }

  const dayValue = $derived<JobSpendLimit | null>(dayUnlimited ? "unlimited" : parseUsd(dayText));
  const runValue = $derived<JobSpendLimit | null>(runUnlimited ? "unlimited" : parseUsd(runText));
  const activeValue = $derived<JobSpendLimit | null>(activeUnlimited ? "unlimited" : parseCount(activeText));

  const dayError = $derived(
    dayUnlimited || dayValue !== null ? "" : `Enter a USD amount from 0 to ${limits.max_usd.toLocaleString("en-US")}.`,
  );
  const runError = $derived(
    runUnlimited || runValue !== null ? "" : `Enter a USD amount from 0 to ${limits.max_usd.toLocaleString("en-US")}.`,
  );
  const activeError = $derived(
    activeUnlimited || activeValue !== null ? "" : `Enter a whole number from 0 to ${limits.max_active.toLocaleString("en-US")}.`,
  );
  const valid = $derived(dayValue !== null && runValue !== null && activeValue !== null);

  const same = (a: JobSpendLimit, b: JobSpendLimit) =>
    a === "unlimited" || b === "unlimited" ? a === b : Math.abs(a - b) < 1e-9;

  const changed = $derived(
    valid && (!same(dayValue!, limits.day_usd) || !same(runValue!, limits.run_usd) || !same(activeValue!, limits.active_limit)),
  );

  async function save(event: SubmitEvent) {
    event.preventDefault();
    if (!valid || !changed || saving) return;
    saving = true;
    try {
      const result = await send<Permissions>("/api/permissions/jobs", {
        revision,
        day_usd: dayValue,
        run_usd: runValue,
        active_limit: activeValue,
      });
      revision = result.revision;
      syncFrom(result.jobs_limits);
      onsaved(result);
      toast.show("ok", "Scheduled job limits saved.");
    } catch {
      // send() already showed why
    } finally {
      saving = false;
    }
  }
</script>

{#snippet footer()}
  <Button type="submit" disabled={!valid || !changed || saving}>
    {#if saving}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…{:else}Save limits{/if}
  </Button>
  {#if changed}
    <Button type="button" variant="ghost" onclick={() => syncFrom(limits)} disabled={saving}>Undo changes</Button>
  {/if}
  <p class="text-sm text-muted-foreground">Applies at once.</p>
{/snippet}

<SettingCard
  id="jobs-limits"
  title="Job limits"
  description="No limit removes only the job limit; Dom's overall spend cap still applies."
  form={{ onsubmit: save, novalidate: true }}
  {footer}
>
  <ul class="divide-y -my-2">
    <li class="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-3.5">
      <div class="min-w-0 flex-1 basis-52">
        <span class="flex items-center gap-1">
          <label for="jobs-day-usd" class="text-sm font-medium">Daily budget</label>
          <InfoGlyph label="About daily job budget">
            Total USD all scheduled jobs and previews may spend in one day. Zero blocks every run. Default $0.30.
          </InfoGlyph>
        </span>
        {#if dayError}
          <p id="jobs-day-usd-error" role="alert" class="mt-1 text-xs text-coral">{dayError}</p>
        {/if}
      </div>
      <div class="flex flex-wrap items-center gap-3">
        <div class="relative">
          <span class="pointer-events-none absolute top-1/2 left-3 -translate-y-1/2 text-sm text-muted-foreground" aria-hidden="true">$</span>
          <Input
            id="jobs-day-usd"
            type="text"
            inputmode="decimal"
            autocomplete="off"
            placeholder={dayUnlimited ? "No limit" : DEFAULTS.day}
            class="h-9 w-28 pl-7 font-mono"
            disabled={saving || dayUnlimited}
            aria-invalid={dayError ? true : undefined}
            aria-describedby={dayError ? "jobs-day-usd-error" : undefined}
            bind:value={() => (dayUnlimited ? "" : dayText), (value) => (dayText = value)}
          />
        </div>
        <div class="flex items-center gap-2">
          <Switch id="jobs-day-unlimited" bind:checked={dayUnlimited} disabled={saving} aria-label="No limit for daily job budget" />
          <label for="jobs-day-unlimited" class="text-sm text-muted-foreground">No limit</label>
        </div>
      </div>
    </li>

    <li class="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-3.5">
      <div class="min-w-0 flex-1 basis-52">
        <span class="flex items-center gap-1">
          <label for="jobs-run-usd" class="text-sm font-medium">Per-run budget</label>
          <InfoGlyph label="About per-run job budget">
            USD cap for one scheduled slot or preview. Zero blocks every run. Default $0.10.
          </InfoGlyph>
        </span>
        {#if runError}
          <p id="jobs-run-usd-error" role="alert" class="mt-1 text-xs text-coral">{runError}</p>
        {/if}
      </div>
      <div class="flex flex-wrap items-center gap-3">
        <div class="relative">
          <span class="pointer-events-none absolute top-1/2 left-3 -translate-y-1/2 text-sm text-muted-foreground" aria-hidden="true">$</span>
          <Input
            id="jobs-run-usd"
            type="text"
            inputmode="decimal"
            autocomplete="off"
            placeholder={runUnlimited ? "No limit" : DEFAULTS.run}
            class="h-9 w-28 pl-7 font-mono"
            disabled={saving || runUnlimited}
            aria-invalid={runError ? true : undefined}
            aria-describedby={runError ? "jobs-run-usd-error" : undefined}
            bind:value={() => (runUnlimited ? "" : runText), (value) => (runText = value)}
          />
        </div>
        <div class="flex items-center gap-2">
          <Switch id="jobs-run-unlimited" bind:checked={runUnlimited} disabled={saving} aria-label="No limit for per-run job budget" />
          <label for="jobs-run-unlimited" class="text-sm text-muted-foreground">No limit</label>
        </div>
      </div>
    </li>

    <li class="flex flex-wrap items-center justify-between gap-x-4 gap-y-2 py-3.5">
      <div class="min-w-0 flex-1 basis-52">
        <span class="flex items-center gap-1">
          <label for="jobs-active-limit" class="text-sm font-medium">Active jobs</label>
          <InfoGlyph label="About active job limit">
            Maximum active scheduled jobs at once. Paused jobs do not count. Default 10.
          </InfoGlyph>
        </span>
        {#if activeError}
          <p id="jobs-active-limit-error" role="alert" class="mt-1 text-xs text-coral">{activeError}</p>
        {/if}
      </div>
      <div class="flex flex-wrap items-center gap-3">
        <Input
          id="jobs-active-limit"
          type="text"
          inputmode="numeric"
          autocomplete="off"
          placeholder={activeUnlimited ? "No limit" : DEFAULTS.active}
          class="h-9 w-28 font-mono"
          disabled={saving || activeUnlimited}
          aria-invalid={activeError ? true : undefined}
          aria-describedby={activeError ? "jobs-active-limit-error" : undefined}
          bind:value={() => (activeUnlimited ? "" : activeText), (value) => (activeText = value)}
        />
        <div class="flex items-center gap-2">
          <Switch id="jobs-active-unlimited" bind:checked={activeUnlimited} disabled={saving} aria-label="No limit for active jobs" />
          <label for="jobs-active-unlimited" class="text-sm text-muted-foreground">No limit</label>
        </div>
      </div>
    </li>
  </ul>
</SettingCard>
