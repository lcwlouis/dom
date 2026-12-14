<script lang="ts">
  import X from "@lucide/svelte/icons/x";
  import { MediaQuery } from "svelte/reactivity";
  import Inspect from "$lib/components/kit/Inspect.svelte";
  import { shortTitle } from "$lib/work-items";
  import BuildInspectorContent from "./BuildInspectorContent.svelte";
  import { lifecycleLabel, type InspectSnapshot, type InspectorTabId } from "./build-inspector";

  let {
    snapshot,
    open = $bindable(false),
    activeTab = $bindable<InspectorTabId>("activity"),
    refreshError = "",
    onclose,
    now,
  }: {
    snapshot: InspectSnapshot | null;
    open?: boolean;
    activeTab?: InspectorTabId;
    refreshError?: string;
    onclose?: () => void;
    now?: Date;
  } = $props();

  function focusPanel(button: HTMLButtonElement) {
    const opener = document.activeElement;
    button.focus({ preventScroll: true });
    return { destroy() { if (opener instanceof HTMLElement) opener.focus({ preventScroll: true }); } };
  }

  const wide = new MediaQuery("(min-width: 1024px)");
  const kind = $derived(snapshot?.isBuild ? "Build inspector" : "Task inspector");
  const title = $derived(snapshot ? shortTitle(snapshot.brief, 64) : "Inspector");
  const origin = $derived(
    snapshot ? `Task #${snapshot.taskId} · Attempt ${snapshot.attempt} · ${lifecycleLabel(snapshot.status)}` : "",
  );
</script>

{#if snapshot}
  {#if wide.current}
    {#if open}
      <aside
        aria-label={`${kind}: ${title}`}
        class="sticky top-6 flex max-h-[calc(100dvh-3rem)] flex-col overflow-hidden rounded-[var(--radius)] border bg-surface shadow-sm"
      >
        <div class="flex min-h-14 shrink-0 items-center gap-2 border-b px-5 py-2">
          <div class="min-w-0 flex-1">
            <p class="truncate text-xs font-medium text-muted-foreground">{kind}</p>
            <h2 class="truncate text-base font-semibold tracking-tight">{title}</h2>
          </div>
          <button
            type="button"
            use:focusPanel
            aria-label="Close inspector"
            onclick={() => {
              open = false;
              onclose?.();
            }}
            class="grid size-10 shrink-0 place-items-center rounded-xl text-signal look-hover:bg-look-hover look-active:bg-tint outline-none focus-visible:ring-3 focus-visible:ring-ring/50"
          >
            <X class="size-5" aria-hidden="true" />
          </button>
        </div>
        <div class="min-h-0 flex-1 overflow-y-auto px-5 py-4">
          <BuildInspectorContent {snapshot} bind:activeTab {refreshError} {now} />
        </div>
      </aside>
    {/if}
  {:else}
    <Inspect
      bind:open={() => open, (value) => {
        open = value;
        if (!value) onclose?.();
      }}
      variant="sheet"
      {kind}
      {title}
      {origin}
    >
      <BuildInspectorContent {snapshot} bind:activeTab {refreshError} {now} />
    </Inspect>
  {/if}
{/if}
