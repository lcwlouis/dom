import type { Component } from "svelte";
import ArrowLeftRight from "@lucide/svelte/icons/arrow-left-right";
import Bell from "@lucide/svelte/icons/bell";
import CalendarClock from "@lucide/svelte/icons/calendar-clock";
import ClipboardCheck from "@lucide/svelte/icons/clipboard-check";
import Brain from "@lucide/svelte/icons/brain";
import FileText from "@lucide/svelte/icons/file-text";
import FolderOpen from "@lucide/svelte/icons/folder-open";
import Gauge from "@lucide/svelte/icons/gauge";
import Globe from "@lucide/svelte/icons/globe";
import History from "@lucide/svelte/icons/history";
import Inbox from "@lucide/svelte/icons/inbox";
import House from "@lucide/svelte/icons/house";
import Images from "@lucide/svelte/icons/images";
import ListChecks from "@lucide/svelte/icons/list-checks";
import KeyRound from "@lucide/svelte/icons/key-round";
import Layers from "@lucide/svelte/icons/layers";
import LibraryBig from "@lucide/svelte/icons/library-big";
import MessageCircle from "@lucide/svelte/icons/message-circle";
import MessagesSquare from "@lucide/svelte/icons/messages-square";
import Monitor from "@lucide/svelte/icons/monitor";
import PiggyBank from "@lucide/svelte/icons/piggy-bank";
import Radio from "@lucide/svelte/icons/radio";
import NotebookText from "@lucide/svelte/icons/notebook-text";
import Puzzle from "@lucide/svelte/icons/puzzle";
import ScrollText from "@lucide/svelte/icons/scroll-text";
import Settings from "@lucide/svelte/icons/settings";
import Sunrise from "@lucide/svelte/icons/sunrise";
import Sparkles from "@lucide/svelte/icons/sparkles";
import { look } from "$lib/look.svelte";
import { shell } from "$lib/shell.svelte";

/** A page inside a destination. `shown` hides it from the tab strips and the menu while it says no; its address
 * still works. `badge` is how many things on it need the owner: shown beside its label while above zero. */
export type Tab = {
  id: string; label: string; href: string; icon: Component; blurb: string; shown?: () => boolean; badge?: () => number;
};

export type Destination = {
  id: string;
  label: string;
  href: string;
  icon: Component;
  blurb: string;
  tabs?: Tab[];
};

/** The four destinations (Stage 1's chat-first navigation): the phone's menu and the desktop sidebar. Chat is where the
 * dashboard opens; Today is the day at a glance and what Dom is doing for you; Library is what he keeps; Settings is how
 * he runs. Each page keeps its address, so links from Telegram and bookmarks still land. */
export const destinations: Destination[] = [
  {
    id: "chat", label: "Chat", href: "/app", icon: MessagesSquare,
    blurb: "Talk to Dom, and every chat he is in.",
    tabs: [
      {
        id: "talk", label: "Talk", href: "/app", icon: MessagesSquare,
        blurb: "Your DM with Dom and every other chat he is in, one at a time, each with its trace a switch away and its settings in its info.",
      },
      {
        id: "chats", label: "All chats", href: "/app/chats", icon: MessageCircle,
        blurb: "Every chat at a glance, the vibe everywhere, chats Dom can't reach and his sticker sets.",
      },
    ],
  },
  {
    id: "today", label: "Today", href: "/app/today", icon: Sunrise,
    blurb: "Your day at a glance, and what Dom is doing for you.",
    tabs: [
      { id: "overview", label: "Today", href: "/app/today", icon: House, blurb: "What Dom is doing and what waits for you." },
      { id: "desk", label: "Tasks", href: "/app/work", icon: Monitor, blurb: "Desktop tasks and work Dom set himself, and the computer he works on." },
      { id: "reminders", get label() { return look.on ? "Agenda" : "Reminders"; }, href: "/app/work/reminders", icon: Bell, blurb: "What Dom will remind you of, and when." },
      { id: "jobs", label: "Jobs", href: "/app/work/jobs", icon: CalendarClock, blurb: "Scheduled searches and briefs Dom runs for your DM." },
      { id: "between", label: "Between chats", href: "/app/today/between", icon: ArrowLeftRight, blurb: "What Dom noticed in one chat and did something about in another: who asked for you, where, and what became of it." },
      { id: "own-work", label: "Own work", href: "/app/work/own-work", icon: Sparkles, blurb: "How Dom's own work runs, and the skills he learned." },
    ],
  },
  {
    id: "library", label: "Library", href: "/app/memory", icon: LibraryBig,
    blurb: "What Dom remembers and keeps: his notes and soul, his world, briefs, files, artifacts and media.",
    tabs: [
      { id: "notes", label: "Memory", href: "/app/memory", icon: NotebookText, blurb: "What Dom remembers, his soul file and memory imports." },
      // With layered memory on, Review folds into the Inbox (owner decision A): its address forwards there (App.svelte).
      { id: "review", label: "Review", href: "/app/memory/review", icon: ClipboardCheck, blurb: "What waits for your yes or no in Dom's memory: edits, imports and facts he's unsure of, and the health of his notes.", shown: () => !shell.layered, badge: () => shell.review },
      { id: "inbox", label: "Inbox", href: "/app/memory/inbox", icon: Inbox, blurb: "What waits for you in Dom's memory: facts he couldn't place or isn't sure of, changes to facts you confirmed, what he'd like to move out of mind, and edits and imports for your yes or no.", shown: () => shell.layered, badge: () => shell.inbox + shell.review },
      { id: "dom-life", label: "Dom's life", href: "/app/memory/dom", icon: Globe, blurb: "Where he lives and works, his interests, his journal, and how he feels about people. Never facts about you or anyone else.", shown: () => shell.layered },
      { id: "world", label: "World", href: "/app/memory/world", icon: Globe, blurb: "Dom's own life: where he lives and works, his routine and the places he goes.", shown: () => !shell.layered },
      { id: "briefs", label: "Briefs", href: "/app/work/briefs", icon: FileText, blurb: "The briefs Dom wrote for you." },
      { id: "files", label: "Files", href: "/app/work/files", icon: FolderOpen, blurb: "The workspace Dom and his desktop share, and the files Dom may read. Browse, preview, upload and download." },
      { id: "artifacts", label: "Artifacts", href: "/app/work/artifacts", icon: Layers, blurb: "Private documents and code from your conversations with Dom." },
      { id: "library", label: "Media", href: "/app/work/library", icon: Images, blurb: "What Dom made and kept: photos, voice and video notes, his own files and exports." },
    ],
  },
  {
    id: "settings", label: "Settings", href: "/app/system", icon: Settings,
    blurb: "How Dom runs: models and providers, access, what other chats may know, plugins, spend and the turn log.",
    tabs: [
      { id: "settings", label: "Settings", href: "/app/system", icon: Settings, blurb: "Models, providers, permissions and services." },
      { id: "setup", label: "Setup", href: "/app/system/setup", icon: ListChecks, blurb: "What is set up and what isn't, with the steps to set up or change each part." },
      { id: "access", label: "Access", href: "/app/system/access", icon: KeyRound, blurb: "Saved logins, desktop permissions and approvals history." },
      { id: "plugins", label: "Plugins", href: "/app/system/plugins", icon: Puzzle, blurb: "Plugins Dom drafted, their reviews and panels." },
      { id: "spend", label: "Spend", href: "/app/system/spend", icon: PiggyBank, blurb: "Today and this month against your caps, by area, and the caps themselves." },
      { id: "usage", label: "Usage", href: "/app/system/usage", icon: Gauge, blurb: "Spend by day, model and kind, against the daily cap." },
      { id: "activities", label: "Activities", href: "/app/memory/activities", icon: Radio, blurb: "What chats you've turned on hear about you: your approved activities, what each chat hears now, and what Dom has noticed." },
      // Shown while activity sharing isn't off or the record holds a status (PAC §12.1).
      { id: "carried", label: "Carried history", href: "/app/memory/carried", icon: History, blurb: "Every status your chats heard: which chat heard which sentence, from when until when, and how it ended. Only you see this.", shown: () => shell.carried },
      { id: "context", label: "Context", href: "/app/system/context", icon: Brain, blurb: "What Dom is told he can do, and what each chat's prompt holds: its window against the budget, the notes loaded and how the prompt cache held." },
      { id: "turns", label: "Turn log", href: "/app/system/turns", icon: ScrollText, blurb: "Every turn: what Dom did, how long it took and which model ran." },
    ],
  },
];

/** Addresses that moved inside the app: the old one forwards to the new one, keeping its query (`?chat=`, `?trace=`). */
export const moved: Record<string, string> = { "/app/talk": "/app" };

/** Where an old in-app address goes now, with its query, or null when it stays. /app/chats is All chats, but a link
 * there that names a chat, a trace or a turn (from before Chats and Talk merged) opens that chat in Talk. */
export function forwarded(path: string, search: string): string | null {
  if (moved[path]) return `${moved[path]}${search}`;
  if (path === "/app/chats" && /[?&](chat|trace|turn)=/.test(search)) return `/app${search}`;
  return null;
}

/** The wizard for one module (`/app/setup/<module>`) lives under Settings → Setup. */
export const setupWizard = "/app/setup";

/** Setup mode's own page: a home nobody has set up yet shows only the wizard, with no menu around it. */
export const onboarding = { href: "/app/onboarding" };

// Everything waiting for the owner's yes or no: at the foot of the desktop sidebar and the top of the phone menu, with its count.
export const waiting = { label: "Waiting for you", href: "/app/waiting", blurb: "Everything Dom won't do until you say so." };

// One-time secure secret entry form (E101): opened from Dom's Telegram card link or Waiting, not in navigation.
export const secretEntry = { label: "Enter secret", href: "/app/secret", blurb: "Enter a secret Dom requested securely." };

// The search box's results, reached from the top row and the phone menu: not a destination.
export const search = { label: "Search", href: "/app/search", blurb: "One search over chats, memory, briefs, artifacts, reminders, tasks, skills and plugins." };

/** The search page's address for a query, with `mode=meaning` when the owner asks for meaning instead of keywords. */
export function searchHref(text: string, meaning: boolean): string {
  const query = text.trim();
  if (!query) return search.href;
  return `${search.href}?q=${encodeURIComponent(query)}${meaning ? "&mode=meaning" : ""}`;
}

// A design reference, reachable only by its address: not in the navigation.
export const gallery = { label: "Component library", href: "/app/gallery", icon: Layers };
/** The redesign's kit (slice A), on its own view of the gallery so the library's own screens stay as they were. The
 * "New look" switch lives there until the design checkpoint signs it off. */
export const galleryNewLook = { label: "New look kit", href: "/app/gallery?view=new-look" };

/** The tabs a destination shows now (a tab with `shown` only while it says yes). */
export function visibleTabs(destination: Destination): Tab[] {
  return (destination.tabs ?? []).filter((tab) => tab.shown?.() ?? true);
}

// Every tab, and the addresses other tabs live under (/app, /app/work, /app/memory, /app/system): a tab at one of
// those counts only for its exact address, so /app/work/reminders is Reminders, never Tasks.
const allTabs = destinations.flatMap((destination) => (destination.tabs ?? []).map((tab) => ({ destination, tab })));
const parents = new Set(allTabs.filter(({ tab }) => allTabs.some((other) => other.tab.href.startsWith(tab.href + "/"))).map(({ tab }) => tab.href));

/** The destination and tab a path belongs to. A page under a tab (a plugin's review, a turn's trace) belongs to that
 * tab. Waiting, Search and secret entry belong to no destination; an unknown path sits under Chat, where the dashboard
 * opens, with `missing` so the page says there is nothing there instead of showing Chat as if the link worked. */
export function locate(path: string): { destination: Destination; tab?: Tab; missing?: boolean } {
  if (path === waiting.href || path === search.href || path === secretEntry.href) return { destination: destinations[0] };
  // /app/setup/<module>: a module's wizard, a page of Settings → Setup.
  if (path.startsWith(`${setupWizard}/`)) return allTabs.find(({ tab }) => tab.id === "setup")!;
  const found =
    allTabs.find(({ tab }) => tab.href === path) ??
    allTabs.find(({ tab }) => !parents.has(tab.href) && path.startsWith(tab.href + "/"));
  if (found) return found;
  const destination = destinations.find((item) => item.href === path);
  if (destination) return { destination, tab: destination.tabs?.[0] };
  const missing = path !== gallery.href && !moved[path];
  return { destination: destinations[0], tab: missing ? undefined : destinations[0].tabs?.[0], missing };
}
