<script lang="ts">
  import type { ChatListItem } from "$lib/api";
  import Mark from "$lib/components/kit/Mark.svelte";
  import { cn } from "$lib/utils";
  import { initials } from "./initials";

  let { chat }: { chat: Pick<ChatListItem, "id" | "scope" | "title"> } = $props();
  let shown = $state<number | null>(null);
</script>

{#if chat.scope === "owner_dm"}
  <Mark size={36} class="shrink-0" />
{:else}
  {@const room = chat.id}
  <span aria-hidden="true" class={cn(
    "relative grid size-9 shrink-0 place-items-center overflow-hidden rounded-full text-sm font-semibold",
    chat.scope === "group" ? "bg-look-access-tint text-look-access-ink" : "bg-tint text-signal-strong",
  )}>
    {initials(chat)}
    {#key room}
      <img src={`/api/chats/photo?chat_id=${room}`} alt="" width="36" height="36" loading="lazy"
        class="absolute inset-0 size-full object-cover" class:opacity-0={shown !== room}
        onload={() => (shown = room)} onerror={() => (shown = null)} />
    {/key}
  </span>
{/if}
