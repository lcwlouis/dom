import AudioLines from "@lucide/svelte/icons/audio-lines";
import Bell from "@lucide/svelte/icons/bell";
import Brain from "@lucide/svelte/icons/brain";
import Calendar from "@lucide/svelte/icons/calendar";
import CalendarClock from "@lucide/svelte/icons/calendar-clock";
import FolderInput from "@lucide/svelte/icons/folder-input";
import GitCommitHorizontal from "@lucide/svelte/icons/git-commit-horizontal";
import HeartPulse from "@lucide/svelte/icons/heart-pulse";
import Image from "@lucide/svelte/icons/image";
import MessageCircle from "@lucide/svelte/icons/message-circle";
import Send from "@lucide/svelte/icons/send";
import Target from "@lucide/svelte/icons/target";
import Video from "@lucide/svelte/icons/video";
import Wallet from "@lucide/svelte/icons/wallet";
import type { PresenceItem, PresenceLink, Upcoming } from "$lib/api";
import { shell } from "$lib/shell.svelte";

export const kinds = {
  now: { icon: Brain, label: "Right now", tip: "What Dom is doing or has on his mind" },
  coming: { icon: CalendarClock, label: "Coming up", tip: "Reminders, calendar events and check-ins" },
  today: { icon: GitCommitHorizontal, label: "Today so far", tip: "What Dom did today, as a line from midnight" },
  memory: { icon: HeartPulse, label: "Memory health", tip: "What the latest check of Dom’s notes left for you" },
  media: { icon: Image, label: "Sent today", tip: "Photos, voice and video notes Dom sent today" },
  spend: { icon: Wallet, label: "Spend", tip: "Today’s spend against the daily cap" },
};

export const rowIcons = {
  reminder: Bell, calendar: Calendar, checkin: Target, sending: Send, reply: Send, quiet: MessageCircle,
  photo: Image, voice: AudioLines, video_note: Video, import: FolderInput,
};
export const upcomingLabels = { reminder: "reminder", calendar: "calendar", checkin: "goal check-in", sending: "sending soon" };
export const mediaLabels = { photo: "Photo", voice: "Voice note", video_note: "Video note" };
/** A line as a spoken sentence: a full stop only where it doesn't end in one already ("…a new one." not "..") (G-3). */
export const sentence = (text: string) => (!text || /[.!?…]$/.test(text.trim()) ? text : `${text}.`);
export const money = (amount: number) => `$${amount.toFixed(2)}`;
export const spendPercent = (item: Extract<PresenceItem, { id: "spend" }>) => Math.floor(100 * item.amount / item.cap);

const upcomingLinks: Record<Upcoming["kind"], PresenceLink> = {
  reminder: { label: "Reminders", href: "/app/work/reminders" },
  calendar: { label: "Calendar", href: "/app/system?section=services" },
  checkin: { label: "Goals", href: "#goals-title" },
  sending: { label: "Waiting", href: "/app/waiting" },
};

export function linkFor(item: PresenceItem): PresenceLink {
  switch (item.id) {
    case "now": return item.link;
    case "coming": return upcomingLinks[item.rows[0].kind];
    case "today": return { label: "Turn log", href: "/app/system/turns" };
    case "memory": return shell.layered ? { label: "Inbox", href: "/app/memory/inbox" } : { label: "Review", href: "/app/memory/review" };
    case "media": return { label: "Library", href: "/app/work/library" };
    case "spend": return { label: "Usage", href: "/app/system/usage" };
  }
}

export function brief(item: PresenceItem): { head: string; meta: string } {
  switch (item.id) {
    case "now": return {
      head: item.link.label === "Tasks" ? item.detail || item.head : item.link.label === "Carried" ? item.chips[0] || item.head : item.head,
      meta: "Now",
    };
    case "coming": {
      const first = item.rows[0];
      const more = item.rows.length - 1;
      return { head: `${first.when} · ${first.text}`, meta: more ? `+${more} more` : "" };
    }
    case "today": return { head: item.events[0].text, meta: `${item.events[0].when} · ${item.count} today` };
    case "memory": return {
      head: item.meter ? `${item.head} · ${item.meter.file} ${item.meter.percent}% full` : item.head,
      meta: item.when,
    };
    case "media": return { head: `${item.count} ${item.count === 1 ? "media note" : "media notes"} sent`, meta: `Last ${item.tiles[0].when}` };
    case "spend": return { head: `${item.estimated ? "≈" : ""}${money(item.amount)} of ${money(item.cap)} cap`, meta: `${spendPercent(item)}%` };
  }
}

export function withCalendar(items: PresenceItem[], events: Upcoming[], now: string): PresenceItem[] {
  const local = items.find((item) => item.id === "coming");
  // Today's all-day events start at midnight. Keep them until the owner's local day changes.
  const current = events.filter((event) => event.when.endsWith("all day")
    ? event.at.slice(0, 10) >= now.slice(0, 10)
    : Date.parse(event.at) >= Date.parse(now));
  if (!current.length) return items;
  const rows = [...(local?.rows ?? []), ...current]
    .sort((a, b) => Date.parse(a.at) - Date.parse(b.at)).slice(0, 3);
  const rightNow = items.filter((item) => item.id === "now");
  return [...rightNow, { id: "coming", rows }, ...items.filter((item) => item.id !== "now" && item.id !== "coming")];
}
