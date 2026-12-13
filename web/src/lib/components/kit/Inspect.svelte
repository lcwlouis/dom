<script lang="ts" module>
  /** What became of the decision, as the server's records say: `ok` it happened, `refused` with its reason kept,
   * `unknown` when the answer was lost (the page reads the item again; it never retries blindly). */
  export type InspectResult = { tone: "ok" | "refused" | "unknown"; text: string };
</script>

<script lang="ts">
  import CircleCheck from "@lucide/svelte/icons/circle-check";
  import CircleHelp from "@lucide/svelte/icons/circle-help";
  import Clock from "@lucide/svelte/icons/clock";
  import Lock from "@lucide/svelte/icons/lock";
  import OctagonX from "@lucide/svelte/icons/octagon-x";
  import X from "@lucide/svelte/icons/x";
  import { Dialog } from "bits-ui";
  import type { Snippet } from "svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import { useLookScope } from "$lib/look.svelte";
  import { cn } from "$lib/utils";

  // An item opened to decide on it, in the new look: what it is (`kind`), its title, where it came from (`origin`),
  // its exact content (`quote`, in the reading serif, or `children`: a specialist control such as ReviewItem,
  // ImportReview, DiffLines or PendingSend, wrapped rather than replaced), what deciding will do (`effect`), the
  // specific actions, and afterwards the result. A dialog on a wide screen or a sheet from the side; Escape, the close
  // button and a tap outside all close it, focus goes back to what opened it, and closing never decides anything.
  // The actions stay in view at the foot however long the content is.
  //   stale:   a refresh failed, so what's shown may be out of date: `actions` gets `blocked` and the page disables
  //            its decisions. Only cancelling a send that is actually scheduled may stay, as a request;
  //   denied:  not this viewer's to see: nothing about the item is rendered, not its kind, title, origin, quote, effect
  //            or result, in the text or in the dialog's accessible name and description. The dialog says only that
  //            something is hidden, and the same holds when an open inspector loses access;
  //            Losing access while open is announced, politely, as "Access withdrawn";
  //   loading: the item is still being read. Its title and origin still show, so a real page passes only what it has
  //            already confirmed this viewer may see: never cached values from before access was checked.
  let {
    open = $bindable(false),
    kind,
    title,
    origin,
    quote,
    effect: consequence,
    status,
    result,
    variant = "dialog",
    children,
    actions,
  }: {
    open?: boolean;
    kind: string;
    title: string;
    origin?: string;
    quote?: string;
    effect?: string;
    status?: "stale" | "denied" | "loading";
    result?: InspectResult;
    variant?: "dialog" | "sheet";
    children?: Snippet;
    actions?: Snippet<[{ blocked: boolean }]>;
  } = $props();

  const look = useLookScope();
  // Deciding takes the actions away, and focus with them: it moves to the result, which says what happened.
  let said = $state<HTMLElement | null>(null);
  $effect(() => {
    if (result && said) said.focus();
  });
  const outcome = { ok: CircleCheck, refused: OctagonX, unknown: CircleHelp };
  const denied = $derived(status === "denied");
  // Said once when an item this inspector was already showing becomes denied; an item opened denied says nothing extra.
  let withdrawn = $state("");
  let shown: string | null = null;
  $effect(() => {
    if (!open) {
      shown = null;
      withdrawn = "";
      return;
    }
    if (status === "denied" && shown !== null && shown !== "denied") withdrawn = "Access withdrawn. This is no longer yours to see.";
    else if (status !== "denied") withdrawn = "";
    shown = status ?? "ready";
  });
</script>

<Dialog.Root bind:open>
  <Dialog.Portal>
    <Dialog.Overlay
      data-look={look()}
      class="data-open:animate-in data-open:fade-in-0 data-closed:animate-out data-closed:fade-out-0 fixed inset-0 z-50 bg-canvas/75 duration-(--motion-calm) motion-reduce:animate-none"
    />
    <Dialog.Content
      data-look={look()}
      class={cn(
        "data-open:animate-in data-open:fade-in-0 data-closed:animate-out data-closed:fade-out-0 fixed z-50 flex flex-col overflow-hidden border bg-overlay text-foreground shadow-[0_24px_60px_-30px_var(--shadow)] duration-(--motion-calm) outline-none motion-reduce:animate-none",
        variant === "dialog"
          ? "data-open:zoom-in-95 top-1/2 left-1/2 max-h-[min(44rem,calc(100dvh-2rem))] w-[min(27rem,calc(100vw-1.5rem))] -translate-x-1/2 -translate-y-1/2 rounded-[1.25rem]"
          : "data-open:slide-in-from-right inset-y-0 right-0 h-dvh w-[min(26rem,100vw)] rounded-l-[1.25rem] max-sm:rounded-none",
      )}
    >
      <div class="flex min-h-14 shrink-0 items-center gap-2 pr-2 pl-6">
        <p class="min-w-0 flex-1 truncate text-meta text-muted-foreground">{denied ? "Hidden" : kind}</p>
        <Dialog.Close class="grid size-11 place-items-center rounded-xl text-signal look-hover:bg-look-hover look-active:bg-tint" aria-label="Close">
          <X class="size-5" aria-hidden="true" />
        </Dialog.Close>
      </div>
      <p class="sr-only" aria-live="polite">{withdrawn}</p>
      <div class="min-h-0 flex-1 overflow-y-auto px-6 pb-4">
        {#if denied}
          <!-- Neutral words only: the item's own fields never reach the DOM, so no name, description or tooltip can leak them. -->
          <Dialog.Title class="text-[1.4375rem] leading-tight font-semibold tracking-[-0.03em]">Not yours to see</Dialog.Title>
          <Dialog.Description class="mt-4 flex items-start gap-2.5 rounded-2xl bg-look-access-tint p-4 text-sm text-look-access-ink">
            <Lock class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
            <span>This isn't yours to see from here. Its content is hidden; the people who can see it still can.</span>
          </Dialog.Description>
        {:else}
          <Dialog.Title class="text-[1.4375rem] leading-tight font-semibold tracking-[-0.03em] [overflow-wrap:anywhere]">{title}</Dialog.Title>
          {#if origin}
            <Dialog.Description class="mt-2 text-sm text-muted-foreground [overflow-wrap:anywhere]">{origin}</Dialog.Description>
          {:else}
            <Dialog.Description class="sr-only">{consequence ?? kind}</Dialog.Description>
          {/if}
          {#if status === "loading"}
            <Skeleton shape="lines" count={4} label={`Loading ${title}…`} class="mt-4" />
          {:else}
            {#if status === "stale"}
              <p role="alert" class="mt-4 flex items-start gap-2.5 rounded-2xl bg-look-attention-tint p-3.5 text-sm text-look-attention-ink">
                <Clock class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
                <span>Out of date: this couldn't refresh. Refresh before deciding.</span>
              </p>
            {/if}
            {#if quote}
              <blockquote class="mt-4 rounded-2xl bg-raised p-4 font-serif text-[1.25rem] leading-snug [overflow-wrap:anywhere]">{quote}</blockquote>
            {/if}
            {#if children}<div class="mt-4">{@render children()}</div>{/if}
            {#if consequence && !result}<p class="mt-4 text-sm [overflow-wrap:anywhere]">{consequence}</p>{/if}
            {#if result}
              {@const Glyph = outcome[result.tone]}
              <p bind:this={said} tabindex="-1" role="status" class={cn("mt-4 flex items-start gap-2.5 rounded-2xl p-3.5 text-sm", result.tone === "ok" ? "bg-look-selected text-signal-strong" : "bg-raised")}>
                <Glyph class={cn("mt-0.5 size-4 shrink-0", result.tone === "refused" && "text-coral")} aria-hidden="true" />
                <span class="[overflow-wrap:anywhere]">{result.text}</span>
              </p>
            {/if}
          {/if}
        {/if}
      </div>
      {#if actions && !result && !denied && status !== "loading"}
        <div class="flex shrink-0 flex-wrap justify-end gap-2 border-t bg-overlay px-6 py-3.5 pb-[max(0.875rem,env(safe-area-inset-bottom))]">
          {@render actions({ blocked: status === "stale" })}
        </div>
      {/if}
    </Dialog.Content>
  </Dialog.Portal>
</Dialog.Root>
