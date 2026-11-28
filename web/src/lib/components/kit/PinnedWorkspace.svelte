<script lang="ts" module>
  /** For a pane inside the workspace: on a wide screen it scrolls on its own only once the workspace is pinned, so
   *  until then a wheel or a swipe over it moves the page and takes the header away first. */
  export const pinScroll = "lg:overflow-hidden lg:group-data-[pinned]/pin:overflow-y-auto";
</script>

<script lang="ts">
  import type { Snippet } from "svelte";
  import { MediaQuery } from "svelte/reactivity";
  import { cn } from "$lib/utils";

  // A page's working area under its header (Memory's files, the workspace's files, Talk's conversation). On a wide
  // screen it is exactly one screen tall and ends the page, so scrolling the page moves the header away and then
  // stops with the bar at the top of the screen and the panes filling the rest: the bar pins and the panes lock.
  // Each pane scrolls inside itself (`pinScroll`), and only once pinned, so the page always scrolls first. Scrolling
  // back up a pane past its top brings the header back. Off (`active={false}`) or on a phone, it is the page as
  // usual: the bar, then the content, scrolling with the page.
  // Without a `bar` the panes' own bars pin (Talk's card bar). `class` and `bodyClass` style the section and the area
  // under the bar (Talk on a phone makes both fill the screen).
  let {
    bar,
    children,
    active = true,
    class: className,
    bodyClass,
  }: { bar?: Snippet; children: Snippet; active?: boolean; class?: string; bodyClass?: string } = $props();

  const wide = new MediaQuery("(min-width: 1024px)");
  let section = $state<HTMLElement | null>(null);
  let pinned = $state(false);

  $effect(() => {
    const el = section;
    if (!el || !active || !wide.current) {
      pinned = false;
      return;
    }
    let frame = 0;
    const check = () => {
      frame = 0;
      pinned = el.getBoundingClientRect().top <= 1;
    };
    const schedule = () => {
      if (!frame) frame = requestAnimationFrame(check);
    };
    check();
    window.addEventListener("scroll", schedule, { passive: true });
    window.addEventListener("resize", schedule);
    return () => {
      cancelAnimationFrame(frame);
      window.removeEventListener("scroll", schedule);
      window.removeEventListener("resize", schedule);
    };
  });
</script>

<!-- The page's bottom padding (App.svelte's lg:pb-14) is taken back, so the workspace ends exactly at the page's end. -->
<section
  bind:this={section}
  data-pinned={pinned || undefined}
  class={cn("group/pin", active && "lg:-mb-14 lg:flex lg:h-dvh lg:flex-col", className)}
>
  {#if bar}
    <div data-pinned-bar class={cn("flex flex-wrap items-center gap-2 pb-4", active && "lg:shrink-0 lg:pt-4")}>
      {@render bar()}
    </div>
  {/if}
  <div class={cn(active && "lg:min-h-0 lg:flex-1 lg:pb-4", active && !bar && "lg:pt-4", bodyClass)}>
    {@render children()}
  </div>
</section>
