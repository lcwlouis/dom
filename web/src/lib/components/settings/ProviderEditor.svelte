<script lang="ts">
  import { untrack } from "svelte";
  import { send, type ModelSettings, type ProviderKind, type ProviderSetup, type ProviderType } from "$lib/api";
  import { Button } from "$lib/components/ui/button";
  import * as Card from "$lib/components/ui/card";
  import { Input } from "$lib/components/ui/input";
  import { Label } from "$lib/components/ui/label";
  import * as Select from "$lib/components/ui/select";
  import RoutePrivacy from "./RoutePrivacy.svelte";
  import { KEY_PATTERN, KIND_INFO, TYPE_INFO, TYPES, host, useLabel } from "./roles";

  // Adds a provider (original null) or edits one. Saving tests it first (dom/web/provider_settings.py): through the
  // first role or backup that uses it, or by fetching its model list. Editing the address or key moves every slot that
  // uses it. A provider has a type (chat, media, decisions or search) and a service that can be that type.
  let {
    original,
    settings,
    revision,
    onsaved,
    oncancel,
  }: {
    original: ProviderSetup | null;
    settings: ModelSettings;
    revision: string;
    onsaved: (saved: ModelSettings) => void;
    oncancel: () => void;
  } = $props();

  const start = untrack(() => original);
  let name = $state(start?.name ?? "");
  let type = $state<ProviderType>(start?.type ?? "chat");
  let kind = $state<ProviderKind>(start?.kind ?? "openai");
  let baseUrl = $state(start?.base_url ?? "");
  // A new provider starts with an empty key variable: the owner names one (PR #11's rule).
  let keyEnv = $state(start?.api_key_env ?? "");
  // The preset that matches what the form holds now, so the menu names it whether it was picked or the service and
  // address were chosen below; an address of the owner's own reads "Custom". A preset that leaves the address to the
  // owner (SearXNG) matches its service and type at any address.
  const matchedPreset = $derived(settings.provider_presets.find((item) =>
    item.kind === kind && item.type === type && (item.base_url ? item.base_url === baseUrl.trim().replace(/\/+$/, "") : true)));
  const presetLabel = $derived(matchedPreset?.name ?? (baseUrl.trim() ? "Custom" : "Choose a provider"));
  const suggestedModel = $derived(settings.provider_presets.find((item) =>
    item.base_url === baseUrl.trim().replace(/\/+$/, "") && item.kind === kind && item.type === type)?.model);
  // A media provider's address is fixed by its service: the studio backups call it.
  const fixedUrl = $derived(type === "media" ? (KIND_INFO[kind].url.media ?? "") : "");
  let saving = $state(false);
  let error = $state("");
  const id = "provider-editor";

  const suggestion = (value: ProviderKind, of: ProviderType) =>
    settings.search_providers.find((item) => item.id === value)?.default_base_url || KIND_INFO[value].url[of] || "";

  /** A service fills in its usual address for the type, unless the owner typed their own. */
  function pick(nextType: ProviderType, nextKind: ProviderKind) {
    const suggested = new Set(TYPES.flatMap((of) => TYPE_INFO[of].kinds.map((value) => suggestion(value, of))));
    if (!TYPE_INFO[nextType].kinds.includes(nextKind)) nextKind = TYPE_INFO[nextType].kinds[0];
    if (!baseUrl || suggested.has(baseUrl)) baseUrl = suggestion(nextKind, nextType);
    type = nextType;
    kind = nextKind;
    error = "";
  }

  function pickPreset(value: string) {
    const preset = settings.provider_presets.find((item) => item.name === value);
    if (!preset) return;
    if (!start) name = preset.name;
    type = preset.type;
    kind = preset.kind;
    baseUrl = preset.base_url;
    keyEnv = preset.api_key_env ?? "";
    error = "";
  }

  async function submit(event: SubmitEvent) {
    event.preventDefault();
    saving = true;
    error = "";
    try {
      onsaved(await send<ModelSettings>("/api/providers/save", {
        revision,
        original: start?.name ?? null,
        name: name.trim(),
        kind,
        type,
        base_url: (fixedUrl || baseUrl).trim(),
        api_key_env: keyEnv.trim() || null,
      }, { quiet: true }));
    } catch (failure) {
      error = failure instanceof Error ? failure.message : "Couldn't save the provider.";
    } finally {
      saving = false;
    }
  }
</script>

<Card.Root class="col-span-full" aria-labelledby={`${id}-title`}>
  <form onsubmit={submit} class="contents">
    <Card.Header>
      <p class="kicker">{start ? "Editing" : "New provider"}</p>
      <Card.Title id={`${id}-title`} class="text-xl">{start ? start.name : "Add a provider"}</Card.Title>
      <Card.Description>
        {#if start?.uses.length}
          Used by {start.uses.map(useLabel).join(" · ")}. A new address or key variable moves them all.
        {:else}
          Pick it for a role on the Models tab once it's saved.
        {/if}
      </Card.Description>
    </Card.Header>
    <Card.Content class="grid gap-4">
      <fieldset class="grid gap-3 rounded-xl border bg-raised/30 p-4 sm:grid-cols-2">
        <legend class="flex items-center gap-2 px-1 text-sm font-medium">
          <span class="font-mono text-xs text-muted-foreground">01</span> Service
        </legend>
        <div class="grid gap-1.5 sm:col-span-2">
          <Label id={`${id}-preset-label`}>Start from a preset</Label>
          <Select.Root type="single" value={matchedPreset?.name ?? ""} onValueChange={pickPreset}>
            <Select.Trigger class="h-9 w-full" aria-labelledby={`${id}-preset-label`} aria-describedby={`${id}-preset-hint`}>
              {presetLabel}
            </Select.Trigger>
            <Select.Content>
              {#each TYPES as group (group)}
                {@const presets = settings.provider_presets.filter((item) => item.type === group)}
                {#if presets.length}
                  <Select.Group>
                    <Select.GroupHeading>{TYPE_INFO[group].heading}</Select.GroupHeading>
                    {#each presets as preset (preset.name)}
                      <Select.Item value={preset.name} label={preset.name}>
                        <span class="flex min-w-0 flex-1 items-baseline justify-between gap-3">
                          <span>{preset.name}</span>
                          <span class="truncate text-xs text-muted-foreground" aria-hidden="true">{preset.base_url ? host(preset.base_url) : "Your own address"}</span>
                        </span>
                      </Select.Item>
                    {/each}
                  </Select.Group>
                {/if}
              {/each}
            </Select.Content>
          </Select.Root>
          <p id={`${id}-preset-hint`} class="text-xs text-muted-foreground">Fills in the type, service, address and key variable. You can change any of them.</p>
        </div>
        <div class="grid content-start gap-1.5">
          <Label id={`${id}-type-label`}>Type</Label>
          <Select.Root type="single" value={type} onValueChange={(value) => pick(value as ProviderType, kind)}>
            <Select.Trigger class="h-9 w-full" aria-labelledby={`${id}-type-label`} aria-describedby={`${id}-type-hint`}>
              {TYPE_INFO[type].label}
            </Select.Trigger>
            <Select.Content>
              {#each TYPES as value (value)}
                <Select.Item {value} label={TYPE_INFO[value].label} />
              {/each}
            </Select.Content>
          </Select.Root>
        </div>
        <div class="grid content-start gap-1.5">
          <Label id={`${id}-kind-label`}>Service</Label>
          <Select.Root type="single" value={kind} onValueChange={(value) => pick(type, value as ProviderKind)}>
            <Select.Trigger class="h-9 w-full" aria-labelledby={`${id}-kind-label`}>{KIND_INFO[kind].label}</Select.Trigger>
            <Select.Content>
              {#each TYPE_INFO[type].kinds as value (value)}
                <Select.Item {value} label={KIND_INFO[value].label} />
              {/each}
            </Select.Content>
          </Select.Root>
        </div>
        <p id={`${id}-type-hint`} class="text-xs text-muted-foreground sm:col-span-2">{TYPE_INFO[type].summary}</p>
      </fieldset>
      <fieldset class="grid gap-3 rounded-xl border bg-raised/30 p-4">
        <legend class="flex items-center gap-2 px-1 text-sm font-medium">
          <span class="font-mono text-xs text-muted-foreground">02</span> Connection
        </legend>
        <div class="grid gap-1.5">
          <Label for={`${id}-name`}>Name</Label>
          <Input id={`${id}-name`} bind:value={name} oninput={() => (error = "")} required maxlength={40} pattern={"[A-Za-z0-9][A-Za-z0-9 ._\\-]*"} autocomplete="off" />
        </div>
        <div class="grid gap-1.5">
          <Label for={`${id}-url`}>Base URL</Label>
          {#if fixedUrl}
            <Input id={`${id}-url`} value={fixedUrl} readonly class="font-mono" aria-describedby={`${id}-url-hint`} />
            <p id={`${id}-url-hint`} class="text-xs text-muted-foreground">Fixed for {KIND_INFO[kind].label} media.</p>
          {:else}
            <Input
              id={`${id}-url`}
              type="url"
              required
              bind:value={baseUrl}
              oninput={() => (error = "")}
              placeholder="https://models.example.org/v1"
              class="font-mono"
              autocomplete="off"
              spellcheck={false}
            />
          {/if}
        </div>
        <div class="grid gap-1.5">
          <Label for={`${id}-key`}>Key variable</Label>
          <Input
            id={`${id}-key`}
            bind:value={keyEnv}
            oninput={() => (error = "")}
            pattern={KEY_PATTERN}
            placeholder="None"
            class="font-mono"
            autocomplete="off"
            spellcheck={false}
            aria-describedby={`${id}-key-hint`}
          />
          <p id={`${id}-key-hint`} class="text-xs text-muted-foreground">
            The name of a variable in <code class="font-mono">.env</code>, never the key itself. A variable that already
            holds a key can be bound to its own service's address (a preset), not to another host from here.
            {#if type === "media"}
              Use a media-only key, such as <code class="font-mono">OPENROUTER_MEDIA_API_KEY</code>. A key that chat uses
              can't serve media.
            {/if}
          </p>
        </div>
      </fieldset>
      {#if suggestedModel}
        <p class="text-xs text-muted-foreground">
          Selecting this provider for a model role starts with <code class="font-mono">{suggestedModel}</code>.
        </p>
      {/if}
      {#if kind === "openrouter" && type !== "media"}
        <p class="text-xs text-muted-foreground">
          OpenRouter {type === "decisions" ? "decisions" : "chat"} uses zero data retention.
        </p>
      {:else if type === "media"}
        <p class="text-xs text-muted-foreground">Each studio backup sets its own data policy.</p>
      {/if}
      <RoutePrivacy url={baseUrl} />
      {#if error}
        <p role="alert" class="text-sm text-coral">{error}</p>
      {/if}
    </Card.Content>
    <Card.Footer class="flex flex-wrap justify-end gap-2">
      <Button type="button" variant="outline" onclick={oncancel} disabled={saving}>Cancel</Button>
      <Button type="submit" disabled={saving}>{saving ? "Testing and saving…" : start ? "Save provider" : "Add provider"}</Button>
    </Card.Footer>
  </form>
</Card.Root>
