<script lang="ts">
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import { send, type Chat, type ChatsData, type ChatSummary } from "$lib/api";
  import ChatMedia from "$lib/components/ChatMedia.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Button } from "$lib/components/ui/button";
  import { Slider } from "$lib/components/ui/slider";
  import { Switch } from "$lib/components/ui/switch";
  import { toast } from "$lib/toast.svelte";
  import DomNow from "./DomNow.svelte";

  // The chat's info, Telegram's "chat info" pattern: what the Chats page's card buttons did, for the chat on screen.
  // Dom's presence there with Wake or Sleep, its vibe (preset) and personality sliders, the media it has used and has
  // left, whether he may check back there on what people told him, a fresh start (with undo) and its turn log. In a
  // group, Leave. In your DM it starts with Dom
  // right now. Each write runs the same dom.telegram.owner function the Telegram buttons use and answers with the
  // fresh chats (`onchange`).
  let {
    chat,
    data,
    home,
    onchange,
  }: { chat: Chat | undefined; data: ChatsData | null; home: ChatSummary | null; onchange: (fresh: ChatsData) => void } = $props();

  type Written = ChatsData & { message: string };
  let busy = $state(false);
  let personality = $state(false);
  let media = $state(false);
  let dragging = $state<Record<string, number>>({});
  let leaving = $state(false);
  let resetting = $state(false);
  let freshening = $state(false);
  let freshened = $state<number | null>(null); // the chat just started fresh, which offers Undo

  async function write(path: string, body: object): Promise<boolean> {
    if (busy) return false;
    busy = true;
    try {
      const { message, ...fresh } = await send<Written>(path, body);
      onchange(fresh);
      toast.show("ok", message);
      return true;
    } catch {
      return false; // the toast says why
    } finally {
      busy = false;
    }
  }

  const act = (target: Chat, action: "wake" | "sleep" | "leave") => write("/api/chats/action", { chat_id: target.id, action });
  const setPreset = (target: Chat, preset: string) => write("/api/chats/preset", { chat_id: target.id, preset });
  async function commit(target: Chat, name: string, released: number) {
    const key = `${target.id}:${name}`;
    // The slider's own value can lag a keyboard step by a tick; what it just reported through bind is current.
    await write("/api/chats/traits", { chat_id: target.id, traits: { [name]: dragging[key] ?? released } });
    delete dragging[key];
  }
  async function fresh(target: Chat, undo: boolean) {
    if (await write("/api/chats/fresh", { chat_id: target.id, undo })) freshened = undo ? null : target.id;
  }

  const stateWord = { online: "Online", asleep: "Asleep", offline: "Away" } as const;
  const trait = (name: string) => name.charAt(0).toUpperCase() + name.slice(1);
  const changed = (target: Chat) => target.sliders.filter((slider) => slider.custom).length;
  const own = $derived(chat?.scope === "owner_dm");
  const heading = "text-meta font-semibold text-muted-foreground";
  const toggle = "flex min-h-10 w-full items-center justify-between gap-2 rounded-lg text-left text-sm font-medium outline-none hover:text-signal-strong focus-visible:ring-3 focus-visible:ring-ring/50";
</script>

<div class="grid gap-5">
  {#if own}<DomNow {home} />{/if}

  {#if !chat}
    {#if !data}<Skeleton shape="lines" count={4} />{/if}
  {:else}
    {@const target = chat}
    <section aria-labelledby="info-presence" class={own ? "border-t pt-4" : ""}>
      <h2 id="info-presence" class={heading}>{own ? "In your DM" : `Dom in ${target.title}`}</h2>
      <!-- Your DM's presence is Dom right now's, just above. -->
      {#if !own}
        <p class="mt-1.5 flex items-center gap-2 font-medium">
          <span class="size-2 rounded-full {target.state === 'online' ? 'bg-status-done' : target.state === 'asleep' ? 'bg-status-paused' : 'bg-muted-foreground'}" aria-hidden="true"></span>
          {stateWord[target.state]}{target.until ? ` until ${target.until}` : ""}
        </p>
      {/if}
      {#if target.task}
        <p class="mt-1 text-meta text-muted-foreground"><span class="font-medium text-foreground">Task mode:</span> {target.task.reason} (ends at {target.task.until} if the chat goes quiet)</p>
      {/if}
      <div class="mt-2 flex flex-wrap gap-2">
        {#if target.state === "online"}
          <Button variant="outline" size="sm" disabled={busy} aria-label={`Send Dom to sleep in ${target.title}`} onclick={() => act(target, "sleep")}>Send to sleep</Button>
        {:else}
          <Button size="sm" disabled={busy} aria-label={`Wake Dom in ${target.title}`} onclick={() => act(target, "wake")}>Wake Dom</Button>
        {/if}
      </div>
    </section>

    <section aria-labelledby="info-vibe" class="border-t pt-4">
      <h2 id="info-vibe" class={heading}>Vibe</h2>
      <p class="mt-1 text-meta text-muted-foreground">{target.preset?.title ?? "No preset"}{target.own_preset ? "" : " (same as everywhere)"}</p>
      <div role="group" aria-labelledby="info-vibe" class="mt-2 flex flex-wrap gap-1.5">
        {#each [{ name: "", title: "Same as everywhere" }, ...(data?.presets ?? [])] as item (item.name)}
          <Button
            variant={target.own_preset === item.name ? "default" : "outline"}
            size="sm"
            aria-pressed={target.own_preset === item.name}
            disabled={busy}
            onclick={() => target.own_preset !== item.name && setPreset(target, item.name)}
          >
            {item.title}
          </Button>
        {/each}
      </div>
    </section>

    <section aria-label={`Personality in ${target.title}`} class="border-t pt-2">
      <button type="button" class={toggle} aria-expanded={personality} aria-controls="info-personality" aria-label={`Personality in ${target.title}`} onclick={() => (personality = !personality)}>
        <span>Personality</span>
        <span class="text-meta font-normal text-muted-foreground">{changed(target) ? `${changed(target)} changed` : "as the vibe has it"}</span>
      </button>
      {#if personality}
        <div id="info-personality">
          <ul class="divide-y">
            {#each target.sliders as slider (slider.name)}
              {@const key = `${target.id}:${slider.name}`}
              {@const value = dragging[key] ?? slider.value}
              <li class="grid gap-1.5 py-2.5">
                <span class="flex items-baseline justify-between gap-2 text-sm">
                  <span id={`trait-${key}`}>{trait(slider.name)}{#if slider.custom}<span class="ml-1 text-xs text-signal-strong">(custom)</span>{/if}</span>
                  <span class="font-mono text-meta text-muted-foreground" aria-hidden="true">{Math.round(value * 100)}%</span>
                </span>
                <Slider
                  type="single"
                  min={0.05}
                  max={0.95}
                  step={0.01}
                  disabled={busy}
                  thumbLabelledby={`trait-${key}`}
                  bind:value={() => value, (next) => (dragging[key] = next)}
                  onValueCommit={(next) => commit(target, slider.name, next)}
                />
              </li>
            {/each}
          </ul>
          <Button variant="outline" size="sm" class="mt-2" disabled={busy || changed(target) === 0} onclick={() => (resetting = true)}>Reset to default</Button>
        </div>
      {/if}
    </section>

    <section aria-label={`Media in ${target.title}`} class="border-t pt-2">
      <button type="button" class={toggle} aria-expanded={media} aria-label={`Media used and left in ${target.title}`} onclick={() => (media = !media)}>
        <span>Media</span>
        <span class="text-meta font-normal text-muted-foreground">used and left</span>
      </button>
      {#if media}<ChatMedia chatId={target.id} title={target.title} />{/if}
    </section>

    <section aria-labelledby="info-check-back" class="border-t pt-4">
      <h2 id="info-check-back" class={heading}>Follow-ups</h2>
      <div class="mt-2 flex items-center gap-2 text-sm">
        <Switch
          id={`check-back-${target.id}`}
          checked={target.check_back}
          disabled={busy}
          onCheckedChange={(on) => write("/api/chats/check-back", { chat_id: target.id, on })}
        />
        <label for={`check-back-${target.id}`}>Dom may check back here</label>
      </div>
      <p class="mt-1 text-meta text-muted-foreground">On something someone told him here, like how an exam went, when Follow-ups are on in Settings.</p>
    </section>

    <section aria-labelledby="info-window" class="grid gap-2 border-t pt-4">
      <h2 id="info-window" class={heading}>Dom's window here</h2>
      <!-- The rescue: earlier messages leave the prompt, never the history; the last start can be undone. -->
      <div class="flex flex-wrap gap-2">
        <Button variant="outline" size="sm" disabled={busy} aria-label={`Fresh start in ${target.title}`} onclick={() => (freshening = true)}>Fresh start</Button>
        {#if freshened === target.id}
          <Button variant="ghost" size="sm" disabled={busy} aria-label={`Undo the fresh start in ${target.title}`} onclick={() => fresh(target, true)}>Undo fresh start</Button>
        {/if}
      </div>
      <a href={`/app/system/turns?chat=${target.id}`} class="text-meta text-signal-strong underline-offset-4 hover:underline">Turn log for this chat</a>
    </section>

    {#if target.scope === "group"}
      <div class="border-t pt-4">
        <Button variant="destructive" size="sm" disabled={busy} aria-label={`Leave ${target.title}`} onclick={() => (leaving = true)}>Leave group</Button>
      </div>
    {/if}

    <AlertDialog.Root open={leaving} onOpenChange={(open) => !open && (leaving = false)}>
      <AlertDialog.Content>
        <AlertDialog.Header>
          <AlertDialog.Title>Leave {target.title}?</AlertDialog.Title>
          <AlertDialog.Description>Friends will see Dom leave the group.</AlertDialog.Description>
        </AlertDialog.Header>
        <AlertDialog.Footer>
          <AlertDialog.Cancel variant="outline">Stay</AlertDialog.Cancel>
          <AlertDialog.Action variant="destructive-solid" onclick={() => ((leaving = false), act(target, "leave"))}>Leave group</AlertDialog.Action>
        </AlertDialog.Footer>
      </AlertDialog.Content>
    </AlertDialog.Root>

    <AlertDialog.Root open={resetting} onOpenChange={(open) => !open && (resetting = false)}>
      <AlertDialog.Content>
        <AlertDialog.Header>
          <AlertDialog.Title>Reset {target.title} to its default personality?</AlertDialog.Title>
          <AlertDialog.Description>The sliders you changed for this chat go back to its preset and Dom's soul.</AlertDialog.Description>
        </AlertDialog.Header>
        <AlertDialog.Footer>
          <AlertDialog.Cancel variant="outline">Keep my changes</AlertDialog.Cancel>
          <AlertDialog.Action variant="destructive-solid" onclick={() => ((resetting = false), write("/api/chats/traits/reset", { chat_id: target.id }))}>Reset to default</AlertDialog.Action>
        </AlertDialog.Footer>
      </AlertDialog.Content>
    </AlertDialog.Root>

    <AlertDialog.Root open={freshening} onOpenChange={(open) => !open && (freshening = false)}>
      <AlertDialog.Content>
        <AlertDialog.Header>
          <AlertDialog.Title>Start {target.title} fresh?</AlertDialog.Title>
          <AlertDialog.Description>Earlier messages leave Dom's prompt; nothing is deleted.</AlertDialog.Description>
        </AlertDialog.Header>
        <AlertDialog.Footer>
          <AlertDialog.Cancel variant="outline">Not now</AlertDialog.Cancel>
          <AlertDialog.Action onclick={() => ((freshening = false), fresh(target, false))}>Start fresh</AlertDialog.Action>
        </AlertDialog.Footer>
      </AlertDialog.Content>
    </AlertDialog.Root>
  {/if}
</div>
