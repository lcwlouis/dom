<script lang="ts">
  import ChevronRight from "@lucide/svelte/icons/chevron-right";
  import Pause from "@lucide/svelte/icons/pause";
  import Play from "@lucide/svelte/icons/play";
  import { onMount } from "svelte";
  import type { PresenceItem } from "$lib/api";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import PresenceBody from "./PresenceBody.svelte";
  import PresenceTab from "./PresenceTab.svelte";
  import { brief, kinds, linkFor, sentence } from "./presence";

  let { items }: { items: PresenceItem[] } = $props();
  const dwell = 10_000;
  const preference = window.matchMedia("(prefers-reduced-motion: reduce)");
  const prefix = $props.id();
  const tabId = (id: PresenceItem["id"]) => `${prefix}-tab-${id}`;
  const panelId = (id: PresenceItem["id"]) => `${prefix}-pane-${id}`;

  let root = $state<HTMLElement>();
  let selected = $state<PresenceItem["id"]>();
  let elapsed = $state(0);
  let paused = $state(preference.matches);
  let reduced = $state(preference.matches);
  let hovered = $state(false);
  let focused = $state(false);
  let hidden = $state(document.hidden);
  const active = $derived(items.find((item) => item.id === selected) ?? items[0]);
  const activeId = $derived(active?.id);
  const index = $derived(items.findIndex((item) => item.id === activeId));
  const playing = $derived(items.length > 1 && !paused);
  const running = $derived(playing && !hovered && !focused && !hidden);

  onMount(() => {
    const motion = () => {
      reduced = preference.matches;
      if (reduced) paused = true;
    };
    const visibility = () => (hidden = document.hidden);
    preference.addEventListener("change", motion);
    document.addEventListener("visibilitychange", visibility);
    return () => {
      preference.removeEventListener("change", motion);
      document.removeEventListener("visibilitychange", visibility);
    };
  });

  $effect(() => {
    if (selected !== activeId) {
      selected = activeId;
      elapsed = 0;
      // A Home refresh may remove the very tab that held focus, without firing focusout.
      queueMicrotask(() => (focused = root?.contains(document.activeElement) ?? false));
    }
  });

  $effect(() => {
    if (!running || !activeId) return;
    let frame: number;
    let last = performance.now();
    function animate(at: number) {
      elapsed += at - last;
      last = at;
      if (elapsed >= dwell) {
        selected = items[(index + 1) % items.length].id;
        elapsed = 0;
      } else {
        frame = requestAnimationFrame(animate);
      }
    }
    frame = requestAnimationFrame(animate);
    return () => cancelAnimationFrame(frame);
  });

  function choose(position: number, focus = false) {
    const item = items[(position + items.length) % items.length];
    paused = true;
    selected = item.id;
    elapsed = 0;
    if (focus) document.getElementById(tabId(item.id))?.focus();
  }

  function keys(event: KeyboardEvent) {
    const choices: Record<string, number> = { ArrowLeft: index - 1, ArrowRight: index + 1, Home: 0, End: items.length - 1 };
    if (!Object.hasOwn(choices, event.key)) return;
    event.preventDefault();
    choose(choices[event.key], true);
  }

  let touch: { x: number; y: number } | undefined;
  function startSwipe(event: TouchEvent) {
    const point = event.touches[0];
    touch = event.touches.length === 1 ? { x: point.clientX, y: point.clientY } : undefined;
  }
  function endSwipe(event: TouchEvent) {
    if (!touch || items.length < 2) return;
    const point = event.changedTouches[0];
    const dx = point.clientX - touch.x;
    const dy = point.clientY - touch.y;
    touch = undefined;
    if (Math.abs(dx) >= 36 && Math.abs(dx) > Math.abs(dy) * 1.4) choose(index + (dx < 0 ? 1 : -1));
  }
</script>

{#if active}
  {@const activeLink = linkFor(active)}
  <section
    bind:this={root}
    class="presence-panel"
    aria-label="Worth a look"
    aria-roledescription="carousel"
    onpointerenter={(event) => {
      if (event.pointerType === "mouse" && window.matchMedia("(any-hover: hover)").matches) hovered = true;
    }}
    onpointerleave={(event) => { if (event.pointerType === "mouse") hovered = false; }}
    onfocusin={() => (focused = true)}
    onfocusout={(event) => (focused = event.relatedTarget instanceof Node && (root?.contains(event.relatedTarget) ?? false))}
  >
    <div class="bar">
      <a href={activeLink.href} class="desktop-link order-1 ml-auto items-center gap-0.5 whitespace-nowrap text-sm font-medium text-signal-strong underline-offset-4 hover:underline">
        {activeLink.label} <ChevronRight class="size-3.5" aria-hidden="true" />
      </a>
      {#if items.length > 1}
        <IconButton label={playing ? "Pause rotation" : "Play rotation"} icon={playing ? Pause : Play}
          class="order-last size-8 shrink-0 text-muted-foreground" onclick={() => (paused = !paused)} />
        <div role="tablist" aria-label="Worth a look" class="tabs">
          {#each items as item, position (item.id)}
            <PresenceTab kind={item.id} id={tabId(item.id)} panel={panelId(item.id)} selected={item.id === activeId}
              progress={item.id === activeId && playing && !reduced ? elapsed / dwell : undefined}
              onselect={() => choose(position)} onkeys={keys} />
          {/each}
        </div>
      {:else}
        {@const kind = kinds[active.id]}
        <div class="solo rounded-lg bg-tint text-signal-strong">
          <kind.icon class="size-[15px] shrink-0" aria-hidden="true" />
          <span class="font-mono text-[0.68rem] tracking-widest uppercase">{kind.label}</span>
        </div>
      {/if}
    </div>

    <div class="sr-only" aria-live={playing ? "off" : "polite"} aria-atomic="true">
      {#if !playing}
        {kinds[active.id].label}, {index + 1} of {items.length}. {sentence(brief(active).head)} {brief(active).meta}
      {/if}
    </div>

    <div role="group" class="panels" ontouchstart={startSwipe} ontouchend={endSwipe} ontouchcancel={() => (touch = undefined)}>
      {#each items as item, position (item.id)}
        {@const current = item.id === activeId}
        {@const summary = brief(item)}
        <div
          id={panelId(item.id)}
          role={items.length > 1 ? "tabpanel" : "group"}
          aria-labelledby={items.length > 1 ? tabId(item.id) : undefined}
          aria-label={items.length === 1 ? kinds[item.id].label : undefined}
          aria-hidden={!current}
          inert={!current}
          class="pane"
          class:current
        >
          <!-- svelte-ignore a11y_no_noninteractive_tabindex (The APG tabs pattern puts a pane with no interactive content in the tab sequence.) -->
          <div role="group" aria-label={`${kinds[item.id].label}, ${position + 1} of ${items.length}`} class="rich" tabindex={current ? 0 : -1}>
            <PresenceBody {item} />
          </div>
          <a class="compact outline-none focus-visible:ring-2 focus-visible:ring-ring" href={linkFor(item).href}>
            <span class="kicker text-[0.65rem]">{kinds[item.id].label}</span>
            <span class="flex min-w-0 items-baseline gap-2">
              <span class="min-w-0 flex-1 truncate text-sm">{summary.head}</span>
              {#if summary.meta}<span class="shrink-0 font-mono text-[0.68rem] text-muted-foreground">{summary.meta}</span>{/if}
            </span>
          </a>
        </div>
      {/each}
    </div>
  </section>
{/if}

<style>
  .presence-panel { container: presence / inline-size; border-top: 1px solid var(--border); padding-top: 12px; }
  .bar { display: flex; align-items: center; gap: 8px; min-height: 32px; }
  .tabs { display: flex; align-items: center; gap: 2px; }
  .solo { display: flex; align-items: center; gap: 8px; height: 30px; padding: 0 8px; }
  .desktop-link { display: inline-flex; }
  .panels { position: relative; min-width: 0; height: 84px; margin-top: 10px; touch-action: pan-y; }
  .pane {
    position: absolute; inset: 0; opacity: 0; visibility: hidden; transform: translateY(4px);
    transition: opacity var(--motion-slow) var(--ease-calm), transform var(--motion-slow) var(--ease-calm),
      visibility 0s linear var(--motion-slow);
  }
  .pane.current { opacity: 1; visibility: visible; transform: none; transition-delay: 0s; }
  .rich { border-radius: 4px; }
  .rich:focus-visible { outline: 2px solid var(--ring); outline-offset: 2px; }
  .compact { display: none; }
  @container presence (width < 400px) {
    .bar { justify-content: space-between; }
    .desktop-link { display: none; }
    .solo { width: 34px; justify-content: center; padding: 0; }
    .solo span { display: none; }
    .panels { height: 39px; margin-top: 8px; }
    .rich { display: none; }
    .compact { display: flex; flex-direction: column; gap: 1px; border-radius: 4px; }
  }
  @container presence (width < 252px) {
    .tabs { gap: 0; }
    .bar { gap: 0; }
  }
  @media (prefers-reduced-motion: reduce) {
    .pane { transform: none; }
  }
</style>
