<script lang="ts">
  import LazyPage from "$lib/components/LazyPage.svelte";
  import { look, provideLookScope } from "$lib/look.svelte";
  import Sidebar from "$lib/components/shell/Sidebar.svelte";
  import TopBar from "$lib/components/shell/TopBar.svelte";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import Toaster from "$lib/components/Toaster.svelte";
  import { Button } from "$lib/components/ui/button";
  import * as Tooltip from "$lib/components/ui/tooltip";
  import { onWrite } from "$lib/api";
  import { forwarded, gallery, locate, onboarding, search, secretEntry, setupWizard, waiting } from "$lib/nav";
  import { interceptLinks, navigate, route } from "$lib/router.svelte";
  import { shell } from "$lib/shell.svelte";
  import { sidebar } from "$lib/sidebar.svelte";
  import { cn } from "$lib/utils";
  import Chat from "./routes/Chat.svelte";

  const isOnboarding = $derived(route.path === onboarding.href || route.path.startsWith(`${onboarding.href}/`));
  const setupModule = $derived(route.path.startsWith(`${setupWizard}/`) ? route.path.slice(setupWizard.length + 1).split("/")[0] : undefined);
  const isGallery = $derived(route.path === gallery.href);
  const isWaiting = $derived(route.path === waiting.href);
  // Match overlays opened from the shell and from secondary pages to the active dashboard.
  provideLookScope(() => look.on && !isGallery ? "new" : undefined);
  const isSearch = $derived(route.path === search.href);
  const isSecret = $derived(route.path === secretEntry.href);
  const where = $derived(locate(route.path));
  // Pages outside the four destinations (Waiting, Search, secret entry, the gallery, an unknown address) mark none of
  // them as current.
  const aside = $derived(isGallery || isWaiting || isSearch || isSecret || !!where.missing);
  const current = $derived(aside ? { ...where.destination, id: "" } : where.destination);
  // Talk on a phone is a chat app's screen: the shell is exactly the visible height (chat/Conversation.svelte keeps
  // --visible-height and --visible-top on the visual viewport, which shrinks and pans while the keyboard is up), the
  // page never scrolls, and the conversation scrolls inside its card.
  const fill = $derived(!aside && where.tab?.id === "talk");
  // /app/system/plugins/{name}/{digest}: one plugin version's code review.
  const review = $derived(where.tab?.id === "plugins" ? route.path.slice(where.tab.href.length + 1).split("/") : []);
  // /app/system/turns/{id}: one turn's trace.
  const traced = $derived(where.tab?.id === "turns" ? Number(route.path.slice(where.tab.href.length + 1)) || null : null);

  // An old address inside the app (/app/talk, or /app/chats naming a chat) forwards to where it lives now, keeping its
  // query, so the link still opens the right chat.
  $effect(() => {
    const target = forwarded(route.path, route.search);
    if (target) navigate(target, { replace: true });
  });
  // With layered memory on, World lives inside Dom's own life (M5) and Review inside the Inbox (owner decision A): their
  // old addresses forward there, keeping the query (`?proposal=` from a Telegram card). With it off, the Inbox's and
  // Dom's life's addresses forward to the Memory page, which shows the notes.
  $effect(() => {
    if (shell.layered && route.path === "/app/memory/world") {
      const query = new URLSearchParams(route.search);
      if (look.on) query.set("view", "world");
      navigate("/app/memory/dom" + (query.size ? "?" + query : ""), { replace: true });
    }
    if (shell.layered && route.path === "/app/memory/review") navigate("/app/memory/inbox" + route.search, { replace: true });
    if (shell.known && !shell.layered && (route.path === "/app/memory/inbox" || route.path === "/app/memory/dom")) {
      navigate("/app/memory", { replace: true });
    }
  });

  // The menu's waiting dot, the status pill and the Orbit's pose: fresh on every page change, and every ten seconds
  // while the tab is in view (the design's 5–10 s, so the pose follows Dom closely without loading him).
  $effect(() => {
    void route.path;
    if (isOnboarding) return; // setup mode serves only the wizard's routes: the shell's own would all be refused
    shell.refresh();
  });
  const library = $derived(!aside && where.destination.id === "library");
  // Files, Media and Briefs don't depend on which memory view is active.
  const needsMode = $derived(library && route.path.startsWith("/app/memory"));
  $effect(() => {
    if (!library || !shell.known) return;
    const id = where.tab?.id;
    // The notes editor and Inbox already refresh these counts from their own reads.
    if (id && id !== "review" && id !== "inbox" && (id !== "notes" || shell.layered)) {
      const controller = new AbortController();
      void shell.refreshReview(controller.signal);
      return () => controller.abort();
    }
  });
  $effect(() => {
    if (isOnboarding) return;
    const poll = () => document.visibilityState === "visible" && shell.refresh();
    const timer = setInterval(poll, 10_000);
    // A tab that was hidden finds out at once, not up to ten seconds after it shows (a lapsed sign-in clears the page).
    document.addEventListener("visibilitychange", poll);
    // Every write may change the counts and Dom's status: ask again once it is over, whichever page wrote.
    const wrote = onWrite(() => void shell.refresh());
    return () => {
      wrote();
      clearInterval(timer);
      document.removeEventListener("visibilitychange", poll);
    };
  });

  $effect(() => {
    if (shell.expired) {
      document.title = "Dom";
      // The address can name what was open (a chat, a fact, a search): it goes with the page, and Reload starts at /app.
      if (location.pathname + location.search + location.hash !== "/app") history.replaceState(null, "", "/app");
      return;
    }
    if (isOnboarding) {
      document.title = "Set up · Dom";
      return;
    }
    const page = where.missing ? "Not found" : isGallery ? gallery.label : isWaiting ? waiting.label : isSearch ? search.label : isSecret ? secretEntry.label : (where.tab?.label ?? where.destination.label);
    document.title = where.tab?.id === "talk" && !aside ? "Dom" : `${page} · Dom`;
  });
</script>

<svelte:document onclick={interceptLinks} />

{#if shell.expired}
  <!-- The sign-in ran out: the page, its dialogs and its caches are gone, and only this is left (api.ts, shell.svelte.ts). -->
  <main class="mx-auto max-w-lg px-4 py-24 outline-none">
    <StatusNote tone="error" title="Dashboard access expired" detail="Reload to sign in. Anything you had typed and not sent is lost.">
      <Button onclick={() => location.reload()}>Reload to sign in</Button>
    </StatusNote>
  </main>
{:else if isOnboarding}
  <LazyPage page={import("./routes/Onboarding.svelte")} props={{}} />
  <Toaster />
{:else}
<Tooltip.Provider delayDuration={250}>
  <a
    href="#main"
    class="sr-only z-50 rounded-lg bg-primary px-4 py-2 text-primary-foreground focus:not-sr-only focus:fixed focus:top-3 focus:left-3"
  >
    Skip to content
  </a>
  <!-- The sidebar folds to a rail; the columns ease between widths, unless the owner asks for less motion. -->
  <div
    class:dashboard-new={look.on && !isGallery}
    class={cn(
      "min-h-dvh lg:grid lg:transition-[grid-template-columns] lg:duration-200 lg:ease-out motion-reduce:transition-none",
      fill &&
        "max-lg:fixed max-lg:inset-x-0 max-lg:top-[var(--visible-top,0px)] max-lg:flex max-lg:h-[var(--visible-height,100dvh)] max-lg:min-h-0 max-lg:flex-col max-lg:overflow-hidden",
      sidebar.collapsed ? "lg:grid-cols-[4.25rem_minmax(0,1fr)]" : "lg:grid-cols-[15.5rem_minmax(0,1fr)]",
    )}
  >
    <Sidebar path={route.path} {current} />
    <div class={cn("min-w-0", fill && "max-lg:flex max-lg:min-h-0 max-lg:flex-1 max-lg:flex-col")}>
      <TopBar
        destination={where.destination}
        tab={where.tab}
        title={where.missing ? "Not found" : isGallery ? gallery.label : isWaiting ? waiting.label : isSearch ? search.label : isSecret ? secretEntry.label : undefined}
        path={route.path}
        {current}
      />
      <main
        id="main"
        tabindex="-1"
        class={cn(
          "mx-auto max-w-[68rem] px-4 pt-2 pb-10 outline-none sm:px-6 lg:px-9 lg:pt-1 lg:pb-14",
          (fill || where.tab?.id === "files") && look.on && "lg:pb-4",
          fill && "max-lg:flex max-lg:min-h-0 max-lg:w-full max-lg:flex-1 max-lg:flex-col max-lg:pb-3",
        )}
      >
        {#if isGallery && new URLSearchParams(route.search).get("view") === "new-look"}
          <!-- Loaded only when opened: nobody else downloads the redesign's kit. -->
          <LazyPage page={import("./routes/GalleryNewLook.svelte")} props={{}} />
        {:else if isGallery}
          <LazyPage page={import("./routes/Gallery.svelte")} props={{}} />
        {:else if isWaiting}
          <LazyPage page={import("./routes/Waiting.svelte")} props={{}} />
        {:else if isSearch}
          <LazyPage page={import("./routes/Search.svelte")} props={{}} />
        {:else if isSecret}
          <LazyPage page={import("./routes/SecretEntry.svelte")} props={{}} />
        {:else if where.missing}
          <StatusNote class="mt-8" title="There's no page at this address" detail={`Nothing in Dom's dashboard lives at ${route.path}. The link may be old or mistyped.`}>
            <Button href="/app" variant="secondary">Open Chat</Button>
          </StatusNote>
        {:else if needsMode && !shell.known}
          {#if shell.unavailable}
            <StatusNote tone="error" title="Couldn’t open Library">
              <Button onclick={() => shell.refresh()}>Try again</Button>
            </StatusNote>
          {:else}
            <p role="status" class="sr-only">Loading Library…</p>
          {/if}
        {:else if where.tab?.id === "overview"}
          <LazyPage page={import("./routes/Home.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "talk"}
          <Chat destination={where.destination} tab={where.tab} />
        {:else if where.tab?.id === "chats"}
          <LazyPage page={import("./routes/Chats.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "activities"}
          <LazyPage page={import("./routes/Activities.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "carried"}
          <LazyPage page={import("./routes/Carried.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "inbox" || where.tab?.id === "dom-life" || (where.tab?.id === "notes" && shell.layered)}
          <LazyPage page={import("./routes/LayeredMemory.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "world"}
          <LazyPage page={import("./routes/World.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "notes" || where.tab?.id === "review"}
          <LazyPage page={import("./routes/Memory.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "settings"}
          <LazyPage page={import("./routes/Settings.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "setup"}
          {#key route.path}<LazyPage page={import("./routes/Setup.svelte")} props={{ destination: where.destination, tab: where.tab, module: setupModule }} />{/key}
        {:else if where.tab?.id === "access"}
          <LazyPage page={import("./routes/Access.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "desk"}
          <LazyPage page={import("./routes/Desk.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "own-work"}
          <LazyPage page={import("./routes/OwnWork.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "reminders"}
          <LazyPage page={import("./routes/Reminders.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "jobs"}
          <LazyPage page={import("./routes/Jobs.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "files"}
          <LazyPage page={import("./routes/Files.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "between"}
          <LazyPage page={import("./routes/BetweenChats.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "briefs"}
          <LazyPage page={import("./routes/Briefs.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "plugins" && review.length === 2}
          {#key route.path}<LazyPage page={import("./routes/PluginReview.svelte")} props={{ destination: where.destination, tab: where.tab, name: review[0], digest: review[1] }} />{/key}
        {:else if where.tab?.id === "plugins"}
          <LazyPage page={import("./routes/Plugins.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "artifacts"}
          <LazyPage page={import("./routes/Artifacts.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "library"}
          <LazyPage page={import("./routes/Library.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "spend"}
          <LazyPage page={import("./routes/Spend.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "usage"}
          <LazyPage page={import("./routes/Usage.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "context"}
          <LazyPage page={import("./routes/Context.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {:else if where.tab?.id === "turns" && traced !== null}
          <LazyPage page={import("./routes/TracePage.svelte")} props={{ destination: where.destination, tab: where.tab, turnId: traced }} />
        {:else if where.tab?.id === "turns"}
          <LazyPage page={import("./routes/Turns.svelte")} props={{ destination: where.destination, tab: where.tab }} />
        {/if}
      </main>
    </div>
  </div>
  <Toaster />
</Tooltip.Provider>
{/if}
