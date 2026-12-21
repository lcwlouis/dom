<script lang="ts">
  import { untrack } from "svelte";
  import { ApiError, send, type RemindersData } from "$lib/api";
  import { Button } from "$lib/components/ui/button";
  import { toast } from "$lib/toast.svelte";

  let { zone, today, reload, saved, cancel }: {
    zone: string; today: string; reload: () => Promise<boolean>;
    saved: (data: RemindersData) => void; cancel: () => void;
  } = $props();

  function freshKey() {
    return crypto.randomUUID?.() ?? Array.from(crypto.getRandomValues(new Uint8Array(16)), byte => byte.toString(16).padStart(2, "0")).join("");
  }

  const repeats = { "": "Once", daily: "Every day", weekdays: "Every weekday", weekly: "Every week" };
  const path = "/api/work/reminders/create";
  let key = freshKey();
  let text = $state("");
  let date = $state(untrack(() => today));
  let time = $state("");
  let repeat = $state<keyof typeof repeats>("");
  let importance = $state("normal");
  let different = $state(false);
  let other = $state("");
  let pending = $state(false);
  let unknown = $state(false);
  let error = $state("");
  let notice = $state("");
  const body = $derived({ text, date, time, repeat, importance, timezone: different && !repeat ? other.trim() : zone });
  type Preview = { day: string; next: string; notes: string[]; timezone: string; text: string };
  let preview = $state<{ answer: Preview; draft: typeof body } | null>(null);

  async function edit() {
    preview = null;
    error = "";
    if (!unknown || pending) return;
    pending = true;
    try {
      if (!await reload()) {
        error = "Couldn't check the previous save. Reload the list before previewing again.";
        return;
      }
      key = freshKey();
      unknown = false;
      notice = "List refreshed. Check for your earlier reminder below. Saving this edit creates a new reminder.";
    } finally {
      pending = false;
    }
  }

  async function check() {
    if (pending || preview || !body.timezone) return;
    if (unknown) {
      await edit();
      if (unknown) return;
    }
    pending = true;
    error = "";
    const draft = { ...body };
    try {
      const answer = await send<Preview>(path, { ...draft, preview: true }, { reads: true, quiet: true });
      preview = { draft, answer };
    } catch (e) {
      error = e instanceof Error ? e.message : "Couldn't preview the reminder.";
    } finally {
      pending = false;
    }
  }

  async function save() {
    if (!preview || pending) return;
    pending = true;
    error = "";
    try {
      const result = await send<RemindersData & { message: string }>(path, { ...preview.draft, key }, { quiet: true });
      toast.show("ok", result.message);
      saved(result);
    } catch (e) {
      if (e instanceof ApiError && e.lost) {
        unknown = true;
        error = "No answer came back. Save again; it won't create a duplicate.";
      } else {
        error = e instanceof Error ? e.message : "Couldn't save the reminder.";
        if (e instanceof ApiError && e.status === 409 && e.message.includes("Start a new one")) {
          key = freshKey();
          unknown = false;
          preview = null;
          await reload();
        }
      }
    } finally {
      pending = false;
    }
  }

  // A mobile keyboard may resize only the visual viewport, leaving the layout viewport unchanged.
  function followFocus(node: HTMLFormElement) {
    const center = () => {
      const active = document.activeElement;
      if (active?.matches("input,textarea,select") && node.contains(active)) active.scrollIntoView({ block: "center" });
    };
    node.addEventListener("focusin", center);
    window.visualViewport?.addEventListener("resize", center);
    return { destroy() {
      node.removeEventListener("focusin", center);
      window.visualViewport?.removeEventListener("resize", center);
    } };
  }
</script>

<form use:followFocus class="mb-5 grid min-w-0 gap-3 rounded-2xl border bg-surface p-4 [overflow-wrap:anywhere]"
  onsubmit={event => { event.preventDefault(); void check(); }}>
  <h2 class="text-title font-semibold">New reminder</h2>
  <fieldset disabled={pending} oninput={edit} class="grid min-w-0 gap-3">
    <label>Reminder<textarea required maxlength="1000" rows="2" bind:value={text}></textarea></label>
    <div class="grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-2">
      <label>Date<input required type="date" bind:value={date} /></label>
      <label>Time<input required type="time" bind:value={time} /></label>
      <label>Repeat<select bind:value={repeat} onchange={() => { different = false; }}>
        {#each Object.entries(repeats) as [value, label]}<option {value}>{label}</option>{/each}
      </select></label>
      <label>Importance<select bind:value={importance}>
        <option value="normal">Normal</option><option value="critical">Critical</option><option value="casual">Casual</option>
      </select></label>
    </div>
    <p class="text-sm text-muted-foreground">Dom's time zone · {zone}</p>
    {#if !repeat}
      <label class="flex min-h-11 items-center gap-2"><input type="checkbox" bind:checked={different} /> Different time zone</label>
      {#if different}
        <label>Time zone<input required maxlength="64" list="zones" placeholder="Europe/London" bind:value={other} /></label>
        <datalist id="zones">{#each Intl.supportedValuesOf("timeZone") as name}<option value={name}></option>{/each}</datalist>
      {/if}
    {/if}
  </fieldset>
  {#if preview}
    <div class="rounded-xl bg-tint p-3" role="status">
      <p class="font-medium">{preview.answer.text}</p>
      <p>Next occurrence · <time datetime={preview.answer.next}>{preview.answer.day}</time></p>
      <p>{preview.answer.timezone} · {repeats[preview.draft.repeat]} · {preview.draft.importance}</p>
      {#each preview.answer.notes as note}<p>{note}</p>{/each}
    </div>
  {/if}
  {#if notice}<p role="status">{notice}</p>{/if}
  {#if error}<p role="alert" class="text-sm text-coral">{error}</p>{/if}
  <div class="flex flex-wrap gap-2">
    <Button type="submit" variant="outline" disabled={pending || !!preview || !body.timezone}>Preview</Button>
    <Button type="button" onclick={save} disabled={pending || !preview}>Save</Button>
    <Button type="button" variant="ghost" disabled={pending} onclick={cancel}>Cancel</Button>
  </div>
</form>

<style>
  label { font-weight: 500; font-size: .875rem; min-width: 0; }
  input:not([type=checkbox]), textarea, select {
    display: block; width: 100%; min-width: 0; min-height: 44px; scroll-margin-block: 6rem;
    margin-top: .25rem; padding: .55rem .75rem; font-size: 1rem; font-weight: 400; line-height: 1.4;
    background: var(--background); border: 1px solid var(--border); border-radius: .75rem;
  }
  /* Keep native picker padding within the field on narrow iOS layouts. */
  input[type=date], input[type=time] {
    box-sizing: border-box;
    max-width: 100%;
    -webkit-appearance: none;
    appearance: none;
  }
  input::-webkit-date-and-time-value { min-width: 0; text-align: left; }
</style>
