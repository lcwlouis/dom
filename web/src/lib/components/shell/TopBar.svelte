<script lang="ts">
  import Moon from "@lucide/svelte/icons/moon";
  import Sun from "@lucide/svelte/icons/sun";
  import Orbit from "$lib/components/Orbit.svelte";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import SearchBox from "$lib/components/shell/SearchBox.svelte";
  import MenuSheet from "$lib/components/shell/MenuSheet.svelte";
  import StatusPill from "$lib/components/shell/StatusPill.svelte";
  import { look } from "$lib/look.svelte";
  import { search, type Destination, type Tab } from "$lib/nav";
  import { shell } from "$lib/shell.svelte";
  import { sidebar } from "$lib/sidebar.svelte";
  import { theme } from "$lib/theme.svelte";
  import { cn } from "$lib/utils";

  // Phone: one slim line (the Orbit in Dom's pose, the status pill, search, menu, theme) that scrolls away with the
  // page. Desktop: the breadcrumb, and the status pill when the sidebar is folded to a rail (open, the sidebar has it).
  let { destination, tab, title, path, current }: { destination: Destination; tab?: Tab; title?: string; path: string; current: Destination } = $props();
</script>

<header>
  <div class="mx-auto flex h-12 max-w-[68rem] items-center gap-2 px-4 sm:px-6 lg:h-20 lg:[.dashboard-new_&]:h-14 lg:gap-3 lg:px-9">
    <a href="/app" class="flex shrink-0 items-center gap-2 lg:hidden">
      <!-- The pill says the same in words, so the pose is decoration here. -->
      <span aria-hidden="true"><Orbit size="sm" activity={shell.status?.activity ?? "idle"} waiting={shell.decisions > 0} class="size-7" /></span>
      <span class="text-lg font-semibold tracking-tight max-sm:sr-only">dom<span class="text-signal">.</span></span>
    </a>
    <nav aria-label="Breadcrumb" class="hidden text-sm lg:block">
      <ol class="flex items-center gap-2 text-muted-foreground">
        <li>Dom</li>
        <li aria-hidden="true">/</li>
        {#if title}
          <li class="font-medium text-foreground" aria-current="page">{title}</li>
        {:else if tab && tab.href !== destination.href}
          <li><a href={destination.href} class="hover:text-foreground">{destination.label}</a></li>
          <li aria-hidden="true">/</li>
          <li class="font-medium text-foreground" aria-current="page">{tab.label}</li>
        {:else}
          <li class="font-medium text-foreground" aria-current="page">{destination.label}</li>
        {/if}
      </ol>
    </nav>
    {#if shell.status}
      <StatusPill status={shell.status} class={cn("min-w-0 shrink", !sidebar.collapsed && "lg:hidden")} />
    {/if}
    <div class="ml-auto flex items-center gap-2">
      {#if !look.on || path !== search.href}<SearchBox />{/if}
      <MenuSheet {path} {current} />
      <IconButton
        variant="outline"
        size="icon"
        side="bottom"
        icon={theme.value === "dark" ? Sun : Moon}
        label={theme.value === "dark" ? "Switch to the light theme" : "Switch to the dark theme"}
        onclick={() => theme.toggle()}
      />
    </div>
  </div>
</header>
