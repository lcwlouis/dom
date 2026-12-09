<script lang="ts">
  import CircleCheck from "@lucide/svelte/icons/circle-check";
  import CircleX from "@lucide/svelte/icons/circle-x";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import TriangleAlert from "@lucide/svelte/icons/triangle-alert";
  import { onMount } from "svelte";
  import { ApiError, getJSON, send, type WizardApply, type WizardField, type WizardStep, type WizardTest } from "$lib/api";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Input } from "$lib/components/ui/input";
  import { Switch } from "$lib/components/ui/switch";
  import { toast } from "$lib/toast.svelte";

  // The setup wizard, one step at a time (dom/onboarding): the same steps `dom setup` walks in the terminal. With no
  // `module` it walks the first-run steps; with one, that module's steps (Settings → Setup → Set up). A secret is
  // typed into a hidden box, sent once and never shown again: the server's answers don't carry it.
  let {
    module = undefined,
    onfinish,
    onsaved,
    finishLabel = "Done",
  }: { module?: string; onfinish?: () => void; onsaved?: () => void; finishLabel?: string } = $props();

  let steps = $state<WizardStep[] | null>(null);
  let failed = $state("");
  let index = $state(0);
  let fields = $state<WizardField[]>([]);
  let values = $state<Record<string, string>>({});
  let saved = $state<Record<string, WizardApply>>({}); // by step id: what saving said
  let tested = $state<WizardTest | null>(null);
  let problem = $state("");
  let confirming = $state("");
  let busy = $state<"" | "test" | "save">("");
  let restart = $state(false);

  const step = $derived(steps?.[index] ?? null);
  const last = $derived(steps !== null && index === steps.length - 1);
  const done = $derived(step ? saved[step.id] : undefined);

  async function load() {
    try {
      const data = await getJSON<{ steps: WizardStep[] }>(`/api/onboarding/steps${module ? `?module=${encodeURIComponent(module)}` : ""}`);
      steps = data.steps;
      failed = "";
      open(0);
    } catch (error) {
      failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  onMount(load);

  /** Show a step: its fields, with the defaults it offers. A saved secret stays saved: its box starts empty. */
  function open(next: number) {
    index = next;
    tested = null;
    problem = "";
    confirming = "";
    const current = steps?.[next];
    fields = current?.fields ?? [];
    values = Object.fromEntries(fields.map((item) => [item.name, item.kind === "secret" ? "" : (item.default ?? "")]));
  }

  /** What is sent: every field that has an answer. An empty secret means "keep what is saved". */
  const answers = $derived(
    Object.fromEntries(
      Object.entries(values).filter(([name, value]) => {
        const item = fields.find((candidate) => candidate.name === name);
        return value !== "" || !(item?.kind === "secret" || item?.keeps_current);
      }),
    ),
  );

  /** A choice can change what else is asked (the chat provider's own fields), so ask the server again. */
  async function refresh() {
    if (!step) return;
    try {
      const data = await send<{ fields: WizardField[] }>("/api/onboarding/fields", { step: step.id, values: answers }, { quiet: true });
      const names = new Set(data.fields.map((item) => item.name));
      values = Object.fromEntries(Object.entries(values).filter(([name]) => names.has(name)));
      for (const item of data.fields) if (!(item.name in values)) values[item.name] = item.kind === "secret" ? "" : (item.default ?? "");
      fields = data.fields;
    } catch {
      // keep the fields as they are; saving checks them again
    }
  }

  function message(error: unknown): string {
    return error instanceof ApiError ? error.message : "Something went wrong. Try again.";
  }

  async function check() {
    if (!step || busy) return;
    busy = "test";
    problem = "";
    try {
      tested = await send<WizardTest>("/api/onboarding/test", { step: step.id, values: answers }, { quiet: true });
    } catch (error) {
      problem = message(error);
    } finally {
      busy = "";
    }
  }

  async function save(confirmed = false) {
    if (!step || busy) return;
    busy = "save";
    problem = "";
    try {
      const result = await send<WizardApply>("/api/onboarding/apply", { step: step.id, values: answers, confirmed }, { quiet: true });
      tested = result.test;
      confirming = result.needs_confirmation ? result.detail : "";
      if (result.ok) {
        saved[step.id] = result;
        restart ||= result.restart_needed === true;
        onsaved?.();
        for (const item of fields) if (item.kind === "secret") values[item.name] = "";
        if (result.restart_needed) toast.show("ok", "Saved. It takes effect when Dom restarts.");
      } else if (!result.needs_confirmation) {
        problem = result.detail;
      }
    } catch (error) {
      problem = message(error);
    } finally {
      busy = "";
    }
  }

  function next() {
    if (last || !steps) onfinish?.();
    else open(index + 1);
  }

  const bools = (item: WizardField) => item.choices.length > 0 ? item.choices : [{ value: "yes", label: "Yes" }, { value: "no", label: "No" }];
</script>

{#if failed}
  <StatusNote tone="error" title="Couldn't load the setup steps" detail={failed} />
{:else if !steps}
  <p class="flex items-center gap-2 text-sm text-muted-foreground"><LoaderCircle class="size-4 animate-spin motion-reduce:animate-none" aria-hidden="true" /> Loading…</p>
{:else if step}
  <nav aria-label="Setup steps" class="mb-4 flex flex-wrap items-center gap-x-3 gap-y-1 text-meta text-muted-foreground">
    {#each steps as item, position (item.id)}
      <button
        type="button"
        class={["inline-flex items-center gap-1 rounded px-1 py-0.5 hover:text-foreground", position === index && "font-medium text-foreground"]}
        aria-current={position === index ? "step" : undefined}
        onclick={() => open(position)}
      >
        {#if saved[item.id] || (item.configured && item.available)}<CircleCheck class="size-3.5 text-status-done" aria-hidden="true" />{/if}
        {item.title}
      </button>
    {/each}
  </nav>

  <Card.Root>
    <Card.Header>
      <Card.Title class="text-lg">{step.title}</Card.Title>
      {#if step.configured && step.detail}<Card.Description>{step.detail}</Card.Description>{/if}
    </Card.Header>
    <Card.Content>
      {#each step.notices as notice (notice.id)}
        <p class="mb-3 rounded-lg border bg-raised/40 px-3 py-2 text-sm text-muted-foreground">{notice.text}</p>
      {/each}

      {#if !step.available}
        <p class="text-sm">This one is set on the machine Dom runs on, so a page can never change it. Run:</p>
        <pre class="mt-2 overflow-x-auto rounded-lg border bg-raised/40 px-3 py-2 font-mono text-sm">{step.command}</pre>
      {:else}
        <form
          class="grid gap-4"
          novalidate
          onsubmit={(event) => { event.preventDefault(); void save(); }}
        >
          {#each fields as item (item.name)}
            {@const id = `wizard-${step.id}-${item.name}`}
            <div class="grid gap-1.5">
              {#if item.kind === "bool"}
                <div class="flex items-center justify-between gap-3 rounded-xl border bg-raised/30 px-3.5 py-3">
                  <label for={id} class="text-sm">{item.label}</label>
                  <Switch
                    {id}
                    checked={values[item.name] === bools(item)[0].value}
                    onCheckedChange={(on) => { values[item.name] = on ? bools(item)[0].value : bools(item)[1].value; }}
                  />
                </div>
              {:else}
                <label for={id} class="text-sm">{item.label}{#if item.required}<span class="text-coral" aria-hidden="true"> *</span>{/if}</label>
                {#if item.kind === "choice"}
                  <NativeSelect {id} bind:value={values[item.name]} onchange={refresh}>
                    {#each item.choices as choice (choice.value)}<option value={choice.value}>{choice.label}</option>{/each}
                  </NativeSelect>
                {:else if item.kind === "secret"}
                  <Input
                    {id}
                    type="password"
                    autocomplete="off"
                    autocapitalize="off"
                    spellcheck={false}
                    class="font-mono"
                    placeholder={step.secrets_set.includes(item.name) || item.keeps_current ? "Saved. Leave empty to keep it." : ""}
                    bind:value={values[item.name]}
                  />
                {:else}
                  <Input
                    {id}
                    type="text"
                    autocomplete="off"
                    inputmode={item.kind === "number" ? "decimal" : undefined}
                    placeholder={item.keeps_current ? "Saved. Leave empty to keep it." : ""}
                    bind:value={values[item.name]}
                    onchange={item.refreshes ? refresh : undefined}
                  />
                {/if}
              {/if}
              {#if item.help}<p class="text-meta text-muted-foreground">{item.help}</p>{/if}
            </div>
          {/each}

          {#if tested}
            <p
              role="status"
              class={["flex items-start gap-2 text-sm", tested.status === "fail" ? "text-coral" : tested.status === "warn" ? "text-status-held" : "text-status-done"]}
            >
              {#if tested.status === "fail"}<CircleX class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
              {:else if tested.status === "warn"}<TriangleAlert class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
              {:else}<CircleCheck class="mt-0.5 size-4 shrink-0" aria-hidden="true" />{/if}
              <span>{tested.detail || (tested.status === "ok" ? "Checks out." : "")}</span>
            </p>
            {#each tested.notices as notice (notice.id)}
              <p class="text-sm text-muted-foreground">{notice.text}</p>
            {/each}
          {/if}
          {#if problem}<p role="alert" class="text-sm text-coral">{problem}</p>{/if}
          {#if confirming}
            <div role="alert" class="grid gap-2 rounded-xl border border-coral/45 bg-coral-tint px-3.5 py-3 text-sm">
              <p>{confirming}</p>
              <div><Button type="button" size="sm" onclick={() => save(true)} disabled={busy !== ""}>Yes, use it</Button></div>
            </div>
          {/if}
          {#if done}
            <p role="status" class="flex items-start gap-2 text-sm text-status-done">
              <CircleCheck class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
              <span>{done.changed ? "Saved." : "Nothing to change."} {done.detail}</span>
            </p>
          {/if}

          <div class="flex flex-wrap items-center gap-3">
            <Button type="submit" disabled={busy !== ""}>
              {#if busy === "save"}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…{:else}Save{/if}
            </Button>
            <Button type="button" variant="outline" onclick={check} disabled={busy !== ""}>
              {#if busy === "test"}<LoaderCircle class="animate-spin motion-reduce:animate-none" aria-hidden="true" /> Checking…{:else}Check{/if}
            </Button>
            {#if done || step.configured || step.tier !== "required"}
              <Button type="button" variant="ghost" onclick={next} disabled={busy !== ""}>
                {last ? finishLabel : done || step.configured ? "Next" : "Skip for now"}
              </Button>
            {/if}
          </div>
        </form>
      {/if}
      {#if !step.available}
        <div class="mt-4"><Button type="button" variant="ghost" onclick={next}>{last ? finishLabel : "Next"}</Button></div>
      {/if}
    </Card.Content>
  </Card.Root>
  {#if restart}<p class="mt-3 text-sm text-muted-foreground">Saved changes take effect when Dom restarts (System → Settings has the restart button).</p>{/if}
{/if}
