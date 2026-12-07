import type { Component } from "svelte";
import ArrowRightLeft from "@lucide/svelte/icons/arrow-right-left";
import CircleCheck from "@lucide/svelte/icons/circle-check";
import CircleSlash from "@lucide/svelte/icons/circle-slash";
import CircleStop from "@lucide/svelte/icons/circle-stop";
import Eye from "@lucide/svelte/icons/eye";
import EyeOff from "@lucide/svelte/icons/eye-off";
import Hand from "@lucide/svelte/icons/hand";
import Hourglass from "@lucide/svelte/icons/hourglass";
import Lightbulb from "@lucide/svelte/icons/lightbulb";
import MessageSquareText from "@lucide/svelte/icons/message-square-text";
import MousePointerClick from "@lucide/svelte/icons/mouse-pointer-click";
import Power from "@lucide/svelte/icons/power";
import Radio from "@lucide/svelte/icons/radio";
import type { PacMode } from "$lib/api";

/** What other chats may know (PAC): the words and glyphs Settings → Activities and Carried history share. */

/** A family's code as a name: "at_home" reads "At home". */
export function familyName(family: string): string {
  const words = family.replace(/_/g, " ");
  return words.charAt(0).toUpperCase() + words.slice(1);
}

/** "is out to eat" as the sentence a chat would hear, without the slot code fills in: "The owner is out to eat". */
export const owner = (predicate: string | null | undefined) => `The owner ${predicate ?? ""}`.trim();

/** The mode as its chip: the word, a glyph and a tone, so colour is never the only cue. */
export const MODE: Record<PacMode, { label: string; detail: string; icon: Component; tone: string }> = {
  off: { label: "Off", detail: "Nothing is read and no chat hears anything.", icon: CircleSlash, tone: "text-muted-foreground" },
  shadow: {
    label: "Shadow",
    detail: "Dom works out what each chat would hear from your DMs and shows you here; no chat hears anything.",
    icon: Eye,
    tone: "text-status-waiting",
  },
  on: { label: "On", detail: "Chats you've turned on hear the one short line you approved.", icon: Radio, tone: "text-status-done" },
};

/** Where a level row came from (api_activities ORIGIN_WORDS), as a glyph with its words for the tooltip. */
export const ORIGIN: Record<string, Component> = {
  "set at turn-on": Power,
  "your words": MessageSquareText,
  "Too much": Hand,
  "allowed from a card": Lightbulb,
  "set here": MousePointerClick,
};

/** How a status or one chat's rendering ended (history.ENDED_WORDS codes), as a glyph and its tooltip. */
export const ENDING: Record<string, { icon: Component; words: string }> = {
  live: { icon: Radio, words: "Still live" },
  expired: { icon: Hourglass, words: "Expired: it ran out" },
  replaced: { icon: ArrowRightLeft, words: "Replaced by a newer status" },
  done: { icon: CircleCheck, words: "You said you were done" },
  stopped: { icon: CircleStop, words: "Stopped by Dom (sharing was reduced or switched off)" },
  withdrawn: { icon: EyeOff, words: "Withdrawn: Dom's replies from then are hidden everywhere" },
};

/** The checks' refusal reasons (dom/active_context/checks.py REASONS), so a typed sentence fails V1 before it is sent. */
export const SHAPE = /^(is|has) [a-z' -]+$/;
export const SHAPE_REASON = "isn't a short sentence starting with 'is' or 'has'";

/** A predicate typed by the owner: trimmed, lower case, without "The owner" or a full stop. */
export function cleanPredicate(text: string): string {
  return text.trim().replace(/^the owner\s+/i, "").replace(/\.$/, "").replace(/\s+/g, " ").toLowerCase();
}

const clock = new Intl.DateTimeFormat("en-GB", { hour: "2-digit", minute: "2-digit" });
const weekdayClock = new Intl.DateTimeFormat("en-GB", { weekday: "short", hour: "2-digit", minute: "2-digit" });
const dayMonth = new Intl.DateTimeFormat("en-GB", { day: "numeric", month: "short" });
const fullDay = new Intl.DateTimeFormat("en-GB", { weekday: "short", day: "numeric", month: "short" });

const sameDay = (a: Date, b: Date) => a.getFullYear() === b.getFullYear() && a.getMonth() === b.getMonth() && a.getDate() === b.getDate();

/** "21:00" today, "Mon 02:05" within a week, else "16 Nov". */
export function when(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return "";
  const at = new Date(iso);
  if (sameDay(at, now)) return clock.format(at);
  if (Math.abs(at.getTime() - now.getTime()) < 6 * 86_400_000) return weekdayClock.format(at).replace(",", "");
  return dayMonth.format(at);
}

/** "Sun 22 Nov". */
export const day = (iso: string) => fullDay.format(new Date(iso)).replace(",", "");
/** "19 Nov", for a learning date (a local yyyy-mm-dd). */
export const dateOnly = (date: string) => dayMonth.format(new Date(`${date}T12:00:00`));

/** "in 22 s", "in 1 min" for a pending line's hold. */
export function countdown(iso: string, now: number): string {
  const seconds = Math.max(0, Math.ceil((new Date(iso).getTime() - now) / 1000));
  return seconds < 60 ? `in ${seconds} s` : `in ${Math.ceil(seconds / 60)} min`;
}

/** A family's lifetime: "6 h", "90 min". */
export function lifetime(minutes: number): string {
  return minutes % 60 === 0 ? `${minutes / 60} h` : minutes > 60 ? `${Math.floor(minutes / 60)} h ${minutes % 60} min` : `${minutes} min`;
}

export const plural = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;
