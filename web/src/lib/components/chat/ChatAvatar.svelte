<script lang="ts" module>
  import { readable } from "svelte/store";

  // One clock for the list and header, released with the last avatar. Let the server's
  // five-minute cache and any in-flight lookup expire before asking for a new image.
  const refreshMs = 305_000;
  const generation = readable(0, (set) => {
    let timer: ReturnType<typeof setTimeout>;
    let due = 0;
    const refresh = () => {
      clearTimeout(timer);
      if (document.hidden) return;
      const now = Date.now();
      if (now >= due) {
        set(now);
        due = now + refreshMs;
      }
      timer = setTimeout(refresh, due - now);
    };
    refresh();
    document.addEventListener("visibilitychange", refresh);
    return () => {
      clearTimeout(timer);
      document.removeEventListener("visibilitychange", refresh);
    };
  });
</script>

<script lang="ts">
  import type { ChatListItem } from "$lib/api";
  import Mark from "$lib/components/kit/Mark.svelte";
  import { cn } from "$lib/utils";
  import { initials } from "./initials";

  let { chat }: { chat: Pick<ChatListItem, "id" | "scope" | "title"> } = $props();
</script>

{#if chat.scope === "owner_dm"}
  <Mark size={36} class="shrink-0" />
{:else}
  {@const room = chat.id}
  {@const src = `/api/chats/photo?chat_id=${room}&v=${$generation}`}
  <span aria-hidden="true" class={cn(
    "relative grid size-9 shrink-0 place-items-center overflow-hidden rounded-full text-sm font-semibold",
    chat.scope === "group" ? "bg-look-access-tint text-look-access-ink" : "bg-tint text-signal-strong",
  )}>
    {initials(chat)}
    {#key src}
      <img {src} alt="" width="36" height="36" loading="lazy"
        class="absolute inset-0 size-full object-cover opacity-0 data-loaded:opacity-100"
        onload={(event) => event.currentTarget.setAttribute("data-loaded", "")} />
    {/key}
  </span>
{/if}
