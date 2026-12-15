import type { ChatListItem } from "$lib/api";

/** Two letters for a chat's badge: "D" for Dom in your DM, else the first letters of its first two words. */
export function initials(chat: Pick<ChatListItem, "title" | "scope">): string {
  if (chat.scope === "owner_dm") return "D";
  const words = chat.title.replace(/^DM with /, "").split(/\s+/).filter(Boolean);
  const first = Array.from(words[0] ?? "?");
  return (words.length > 1 ? first[0] + Array.from(words[1])[0] : first.slice(0, 2).join("")).toUpperCase();
}
