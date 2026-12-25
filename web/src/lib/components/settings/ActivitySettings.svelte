<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import ArrowRight from "@lucide/svelte/icons/arrow-right";
  import Bell from "@lucide/svelte/icons/bell";
  import BellOff from "@lucide/svelte/icons/bell-off";
  import FlaskConical from "@lucide/svelte/icons/flask-conical";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import Radio from "@lucide/svelte/icons/radio";
  import { onMount, untrack } from "svelte";
  import { ApiError, getJSON, send, type ActivitiesData, type ShadowMode, type PacSettings } from "$lib/api";
  import { MODE } from "$lib/components/activities/pac";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import Segmented from "$lib/components/kit/Segmented.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Button } from "$lib/components/ui/button";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";
  import { Switch } from "$lib/components/ui/switch";
  import { shell } from "$lib/shell.svelte";
  import { toast } from "$lib/toast.svelte";
  import SettingCard from "./SettingCard.svelte";

  // the Settings page, "What other chats may know" (PAC §12): the mode, the covers switch, the hold and the note's
  // sound, saved together; and the pinned Jev model, which changes only after a clean canary run (§5.5). The page's
  // revision is shared: a save here moves it for every other card (`revision` is bound).
  let { revision = $bindable() }: { revision: string } = $props();

  const COVER_WARNING =
    "A cover is a white lie. Every chat you've turned on hears the same one, until the end of that part of the day. Dom uses only 'too tired to hang out' and 'has a lot on', and only when you're staying in or skipping something.";

  let saved = $state<PacSettings | null>(null);
  let form = $state<Omit<PacSettings, "revision" | "jev_model" | "leak_guard_on"> | null>(null);
  let failed = $state("");
  let saving = $state(false);
  let warnCovers = $state(false); // the cover switch's one-time warning, shown as it is turned on
  let candidate = $state("");
  let checking = $state(false);
  let checked = $state<{ ok: boolean; message: string; missed: string[] } | null>(null);

  function take(settings: PacSettings) {
    saved = settings;
    form = { mode: settings.mode, covers: settings.covers, hold_seconds: settings.hold_seconds, notify: settings.notify };
    shell.carried = shell.carried || settings.mode !== "off";
  }

  // A read or a save also says whether there is history, which settles whether the card is carried.
  function takeAll(page: ActivitiesData) {
    take(page.settings);
    shell.carried = page.has_history || page.settings.mode !== "off";
  }

  async function load() {
    try {
      const page = await getJSON<ActivitiesData>("/api/memory/activities");
      takeAll(page);
      failed = "";
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }
  onMount(load);
  // Another card's save moved config.toml: take the revision and the values as they now stand.
  $effect(() => {
    const current = revision;
    untrack(() => {
      if (saved && current && current !== saved.revision && !saving && !changed) void load();
    });
  });

  const changed = $derived(
    !!saved && !!form && (form.mode !== saved.mode || form.covers !== saved.covers || form.hold_seconds !== saved.hold_seconds || form.notify !== saved.notify),
  );
  const holdValid = $derived(!!form && Number.isInteger(form.hold_seconds) && form.hold_seconds >= 30 && form.hold_seconds <= 45);

  async function save() {
    if (!saved || !form || saving || !changed || !holdValid) return;
    saving = true;
    try {
      const answer = await send<ActivitiesData & { message: string }>("/api/memory/activities/settings", { revision: saved.revision, ...form });
      takeAll(answer);
      revision = answer.settings.revision;
      toast.show("ok", `Activity sharing: ${MODE[answer.settings.mode].label.toLowerCase()}.`);
    } catch (error) {
      if (error instanceof ApiError && error.status === 409) await load();
    } finally {
      saving = false;
    }
  }

  function flipCovers(on: boolean) {
    if (!form) return;
    if (on) warnCovers = true; // the warning once, as it is turned on; it is saved with Save
    else form.covers = false;
  }

  async function checkModel(event: SubmitEvent) {
    event.preventDefault();
    if (!saved || checking || !candidate.trim()) return;
    checking = true;
    checked = null;
    try {
      const answer = await send<ActivitiesData & { ok: boolean; message: string; missed?: string[] }>(
        "/api/memory/activities/check-model",
        { model: candidate.trim(), revision: saved.revision },
        { quiet: true },
      );
      take(answer.settings);
      revision = answer.settings.revision;
      checked = { ok: answer.ok, message: answer.message, missed: answer.missed ?? [] };
      if (answer.ok) candidate = "";
    } catch (error) {
      checked = { ok: false, message: error instanceof Error ? error.message : "Couldn't check that model", missed: [] };
      if (error instanceof ApiError && error.status === 409) await load();
    } finally {
      checking = false;
    }
  }

  const modeOptions = $derived(
    (["off", "shadow", "on"] as ShadowMode[]).map((mode) => ({
      value: mode,
      label: MODE[mode].label,
      icon: MODE[mode].icon,
      why: mode === "on" && saved && !saved.leak_guard_on && saved.mode !== "on"
        ? "On needs the leak guard: turn the leak check on under Safety, with Triage set up under Models."
        : undefined,
    })),
  );
</script>

<SettingCard id="activity-sharing" title="Activity sharing" icon={Radio}>
  {#snippet description()}
    One short line you approved, about what you're up to, for the chats you turn on.
    <a href="/app/memory/activities" class="inline-flex items-center gap-1 text-signal-strong underline underline-offset-2 hover:decoration-2">
      Activities <ArrowRight class="size-3.5" aria-hidden="true" />
    </a>
  {/snippet}
  {#if failed && !saved}
    <StatusNote tone="error" title="Couldn't load activity sharing" detail={`Dom's dashboard answered: ${failed}.`}>
      <Button variant="secondary" onclick={load}>Retry</Button>
    </StatusNote>
  {:else if saved && form}
    <div class="grid gap-2">
      <div class="flex items-center gap-1">
        <span id="pac-mode-label" class="font-medium">Mode</span>
        <InfoGlyph label="About the mode">
          Off: nothing is read. Shadow: Dom works out what each chat would hear from your real DMs, asks his learning
          questions and shows you, and no chat hears anything. On: the chats you've turned on hear it.
        </InfoGlyph>
      </div>
      <Segmented name="pac-mode" label="Mode" value={form.mode} options={modeOptions} onchange={(mode) => form && (form.mode = mode)} disabled={saving} />
      <p class="text-sm text-muted-foreground" aria-live="polite">{MODE[form.mode].detail}</p>
      {#if saved.mode === "on" && !saved.leak_guard_on}
        <p class="text-sm text-coral">The leak guard is off, so no chat hears anything until it is back on.</p>
      {/if}
    </div>

    <div class="flex items-start justify-between gap-4 border-t pt-4">
      <div class="min-w-0">
        <span class="flex items-center gap-1">
          <Label for="pac-covers" class="font-medium">Cover stories</Label>
          <InfoGlyph label="About cover stories">
            Only "too tired to hang out" and "has a lot on", and only when you're staying in or skipping something. Off by default.
          </InfoGlyph>
        </span>
        <p class="text-sm text-muted-foreground">{form.covers ? "Allowed" : "Off: Dom never uses one"}</p>
      </div>
      <Switch id="pac-covers" checked={form.covers} onCheckedChange={flipCovers} disabled={saving} />
    </div>

    <div class="grid gap-4 border-t pt-4 sm:grid-cols-2">
      <div class="grid content-start gap-1.5">
        <span class="flex items-center gap-1">
          <Label for="pac-hold">Hold before a chat hears</Label>
          <InfoGlyph label="About the hold">
            Anything new or more revealing waits this long after its note reaches you, so you can Undo it first. A line
            that only says less applies at once.
          </InfoGlyph>
        </span>
        <div class="flex items-center gap-2">
          <Input id="pac-hold" type="number" min={30} max={45} step={1} class="w-24 font-mono" bind:value={form.hold_seconds} aria-invalid={!holdValid} aria-describedby="pac-hold-range" />
          <span id="pac-hold-range" class="text-sm text-muted-foreground">seconds, 30 to 45</span>
        </div>
      </div>
      <div class="grid content-start gap-1.5">
        <span id="pac-notify-label" class="text-sm font-medium">The note in your DM</span>
        <Segmented
          name="pac-notify"
          label="The note in your DM"
          size="sm"
          value={form.notify}
          options={[{ value: "silent", label: "Silent", icon: BellOff }, { value: "sound", label: "Sound", icon: Bell }]}
          onchange={(notify) => form && (form.notify = notify)}
          disabled={saving}
        />
      </div>
    </div>

    <div class="grid gap-2 border-t pt-4">
      <div class="flex flex-wrap items-center gap-x-2 gap-y-1">
        <span class="font-medium">Checks model</span>
        <InfoGlyph label="About the checks model">
          The dated Jev build every activity-sharing check uses, with no fallbacks. A new build is saved only after the
          privacy checks pass on it; a floating alias is never used.
        </InfoGlyph>
        <code class="min-w-0 rounded-md bg-raised px-1.5 py-0.5 font-mono text-meta break-all">{saved.jev_model}</code>
      </div>
      <form class="flex flex-wrap items-end gap-2" onsubmit={checkModel} aria-label="Check a new model">
        <div class="grid min-w-0 flex-1 basis-52 gap-1.5">
          <Label for="pac-model" class="text-meta text-muted-foreground">A new dated build</Label>
          <Input id="pac-model" bind:value={candidate} placeholder="typesafe/jev-x.y-yyyy-mm-dd" class="font-mono" maxlength={120} autocomplete="off" spellcheck={false} />
        </div>
        <Button type="submit" variant="outline" disabled={checking || candidate.trim().length < 3}>
          {#if checking}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" />{:else}<FlaskConical aria-hidden="true" />{/if}
          Check a new model
        </Button>
      </form>
      {#if checked}
        <p class={["text-sm", checked.ok ? "text-status-done" : "text-coral"]} role="status">
          {checked.message}{checked.missed.length ? `: ${checked.missed.join(", ")}` : ""}
        </p>
      {/if}
    </div>
  {:else}
    <Skeleton shape="lines" count={5} />
  {/if}
  {#snippet footer()}
    <Button onclick={save} disabled={!changed || saving || !holdValid}>Save</Button>
    {#if saving}
      <span role="status" class="flex items-center gap-1.5 text-xs text-muted-foreground">
        <LoaderCircle class="size-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…
      </span>
    {:else if changed}
      <span class="text-xs text-muted-foreground">Not saved yet</span>
    {/if}
  {/snippet}
</SettingCard>

<AlertDialog.Root bind:open={warnCovers}>
  <AlertDialog.Content>
    <AlertDialog.Header>
      <AlertDialog.Title>Allow cover stories?</AlertDialog.Title>
      <AlertDialog.Description>{COVER_WARNING}</AlertDialog.Description>
    </AlertDialog.Header>
    <AlertDialog.Footer>
      <AlertDialog.Cancel variant="outline">Keep them off</AlertDialog.Cancel>
      <AlertDialog.Action variant="default" onclick={() => { if (form) form.covers = true; warnCovers = false; }}>Allow covers</AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
