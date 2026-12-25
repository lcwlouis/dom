// The Waiting pages' tables for a proposal's kind, shared by both looks.
import Bell from "@lucide/svelte/icons/bell";
import CalendarClock from "@lucide/svelte/icons/calendar-clock";
import Lightbulb from "@lucide/svelte/icons/lightbulb";
import Monitor from "@lucide/svelte/icons/monitor";
import Network from "@lucide/svelte/icons/network";
import NotebookPen from "@lucide/svelte/icons/notebook-pen";
import Puzzle from "@lucide/svelte/icons/puzzle";
import Radio from "@lucide/svelte/icons/radio";
import Send from "@lucide/svelte/icons/send";
import Sparkles from "@lucide/svelte/icons/sparkles";
import WandSparkles from "@lucide/svelte/icons/wand-sparkles";
import type { Component } from "svelte";

export const KINDS: Record<string, string> = {
  soul_edit: "Soul edit",
  skill: "Skill",
  plugin: "Plugin",
  memory_fact: "Memory fact",
  memory_edit: "Memory edit",
  lan_address: "LAN address",
  cross_chat: "Message to another chat",
  chat_approval: "Chat approval",
  activity_draft: "New activity",
  activity_level: "Let a chat hear more",
  reminder: "Imported reminder",
  desktop_task: "Desktop task",
  job: "Scheduled job",
};
export const ICONS: Record<string, Component> = {
  soul_edit: Sparkles,
  skill: WandSparkles,
  plugin: Puzzle,
  memory_fact: Lightbulb,
  memory_edit: NotebookPen,
  lan_address: Network,
  cross_chat: Send,
  activity_draft: Radio,
  activity_level: Lightbulb,
  reminder: Bell,
  desktop_task: Monitor,
  job: CalendarClock,
};
export const MEMORY_KINDS = new Set(["memory_edit", "memory_fact"]);
// What other chats may know (PAC): each is a sentence chats would hear, so each gets its own answer and Approve all
// never takes one; the proposal decide route sends each through its own commit path.
export const ACTIVITY_KINDS = new Set(["activity_draft", "activity_level"]);

/** Which Google service a pending approval belongs to, for its subtitle. */
export function googleService(action: string): string {
  if (action.startsWith("calendar_")) return "Google Calendar";
  if (action.startsWith("doc_")) return "Google Docs";
  if (action.startsWith("sheet_")) return "Google Sheets";
  if (action === "booking_confirm") return "Booking";
  return "Gmail";
}
