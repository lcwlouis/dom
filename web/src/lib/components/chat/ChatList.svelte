<script lang="ts" module>
  import type { ChatListItem } from "$lib/api";

  /** A chat's address in Chat: the owner's DM is Chat itself, any other chat adds `?chat=`. */
  export const chatHref = (chat: Pick<ChatListItem, "id" | "scope">) => (chat.scope === "owner_dm" ? "/app" : `/app?chat=${chat.id}`);

  /** Two letters for a chat's badge: "D" for Dom in your DM, else the first letters of its first two words. */
  export function initials(chat: Pick<ChatListItem, "title" | "scope">): string {
    if (chat.scope === "owner_dm") return "D";
    const words = chat.title.replace(/^DM with /, "").split(/\s+/).filter(Boolean);
    return (words.length > 1 ? words[0][0] + words[1][0] : (words[0] ?? "?").slice(0, 2)).toUpperCase();
  }

  /** When the last line came: the time today, the weekday this week, else the date. */
  export function when(iso: string, now = new Date()): string {
    const at = new Date(iso);
    if (at.toDateString() === now.toDateString()) return at.toLocaleTimeString(undefined, { hour: "2-digit", minute: "2-digit" });
    if (now.getTime() - at.getTime() < 6 * 86_400_000) return at.toLocaleDateString(undefined, { weekday: "short" });
    return at.toLocaleDateString(undefined, { day: "numeric", month: "short" });
  }
</script>

<script lang="ts">
  import CountBadge from "$lib/components/kit/CountBadge.svelte";
  import { cn } from "$lib/utils";

  // Every chat as one row: its badge, title, last line (who wrote it and what, one line) or "typing…", when, and the
  // unread count. Each row is a link into Chat, so it opens in place, by keyboard, or in a new tab. The switcher and
  // All chats share it; `current` marks the chat on screen.
  let {
    chats,
    current = undefined,
    label = "Chats",
    onpick,
    class: className,
  }: { chats: ChatListItem[]; current?: number; label?: string; onpick?: (chat: ChatListItem, event: MouseEvent) => void; class?: string } = $props();

  const scopeWord = { owner_dm: "You and Dom", friend_dm: "Friend's DM", group: "Group" } as const;
</script>

<ul class={cn("grid gap-0.5", className)} aria-label={label}>
  {#each chats as chat (chat.id)}
    {@const here = chat.id === current}
    <li>
      <a
        href={chatHref(chat)}
        aria-current={here ? "page" : undefined}
        onclick={(event) => onpick?.(chat, event)}
        class={cn(
          "flex min-h-14 items-center gap-3 rounded-lg px-2.5 py-2 outline-none transition-colors duration-(--motion-quick) hover:bg-raised focus-visible:ring-3 focus-visible:ring-ring/50",
          here && "bg-raised",
        )}
      >
        <span
          class={cn(
            "grid size-9 shrink-0 place-items-center rounded-full border text-meta font-semibold",
            chat.scope === "owner_dm" ? "border-signal/40 bg-tint text-signal-strong" : "bg-surface text-muted-foreground",
          )}
          aria-hidden="true">{initials(chat)}</span
        >
        <span class="grid min-w-0 flex-1 grid-cols-[minmax(0,1fr)]">
          <span class="flex items-baseline gap-2">
            <span class="min-w-0 flex-1 truncate font-medium">{chat.title}</span>
            {#if chat.last}<time datetime={chat.last.at} class="shrink-0 text-caption text-muted-foreground">{when(chat.last.at)}</time>{/if}
          </span>
          <span class="flex items-center gap-2">
            <span class="min-w-0 flex-1 truncate text-meta text-muted-foreground">
              <span class="sr-only">{scopeWord[chat.scope]}. </span>
              {#if chat.typing}
                <span class="text-signal-strong">{chat.scope === "owner_dm" ? "typing…" : "Dom is replying…"}</span>
              {:else if chat.last}
                {chat.last.who}: {chat.last.text}
              {:else}
                No messages yet
              {/if}
            </span>
            <CountBadge count={chat.unread} what="unread" class="shrink-0" />
          </span>
        </span>
      </a>
    </li>
  {/each}
</ul>
