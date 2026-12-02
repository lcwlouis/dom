<script lang="ts">
  import { mergeProps } from "bits-ui";
  import type { PresenceItem } from "$lib/api";
  import * as Tooltip from "$lib/components/ui/tooltip";
  import { kinds } from "./presence";

  let { kind, id, panel, selected, onselect, onkeys, progress }: {
    kind: PresenceItem["id"]; id: string; panel: string; selected: boolean; onselect: () => void;
    onkeys: (event: KeyboardEvent) => void; progress: number | undefined;
  } = $props();
  const entry = $derived(kinds[kind]);
  let open = $state(false);
  let pinned = $state(false);
  let trigger = $state<HTMLElement | null>(null);
  let touched = false;

  function unpin() {
    pinned = false;
    open = false;
  }

  function choose(event: MouseEvent) {
    onselect();
    // A tap's click can arrive as a mouse event on iOS. The preceding pointerdown reports the device.
    if (touched && event.detail > 0) {
      if (pinned) unpin();
      else pinned = open = true;
    }
    touched = false;
  }
</script>

<Tooltip.Root {open} onOpenChange={(value) => (open = pinned || value)} disableCloseOnTriggerClick>
  <Tooltip.Trigger bind:ref={trigger}>
    {#snippet child({ props })}
      <button
        {...mergeProps(props, {
          onpointerdown: (event: PointerEvent) => (touched = event.pointerType === "touch"),
          onpointercancel: () => (touched = false),
          onclick: choose,
          onkeydown: onkeys,
          onblur: unpin,
        })}
        {id}
        type="button"
        role="tab"
        aria-controls={panel}
        aria-label={entry.label}
        aria-selected={selected}
        tabindex={selected ? 0 : -1}
        class="presence-tab rounded-lg outline-none focus-visible:ring-2 focus-visible:ring-ring"
      >
        <entry.icon class="size-[15px] shrink-0" aria-hidden="true" />
        <span class="tab-label" aria-hidden="true">{entry.label}</span>
        {#if progress !== undefined}
          <span class="progress" style:transform={`scaleX(${progress})`} aria-hidden="true"></span>
        {/if}
      </button>
    {/snippet}
  </Tooltip.Trigger>
  <Tooltip.Content
    class="max-w-64"
    onInteractOutside={(event) => {
      if (!(event.target instanceof Node && trigger?.contains(event.target))) unpin();
    }}
    onEscapeKeydown={unpin}
  >{entry.label} · {entry.tip}</Tooltip.Content>
</Tooltip.Root>

<style>
  .presence-tab {
    position: relative; min-width: 30px; height: 30px; padding: 0 7px; display: inline-flex;
    align-items: center; justify-content: center; color: var(--muted-foreground);
    transition: color var(--motion-slow), background var(--motion-slow);
  }
  .presence-tab:hover { background: var(--raised); color: var(--foreground); }
  .presence-tab[aria-selected="true"] { background: var(--tint); color: var(--signal-strong); }
  .tab-label {
    max-width: 0; overflow: hidden; white-space: nowrap; opacity: 0; text-transform: uppercase;
    font: 500 .68rem/1 var(--font-mono); letter-spacing: .1em;
    transition: max-width var(--motion-slow) var(--ease-calm), margin var(--motion-slow) var(--ease-calm),
      opacity var(--motion-slow) var(--ease-calm);
  }
  .presence-tab[aria-selected="true"] .tab-label { max-width: 9rem; opacity: 1; margin-left: 8px; }
  .progress {
    position: absolute; inset: auto 6px 2px; height: 2px; transform-origin: left;
    border-radius: 2px; background: var(--signal);
  }
  @container presence (width < 400px) {
    .presence-tab { width: 34px; height: 32px; padding: 0; }
    .tab-label { display: none; }
  }
</style>
