import assert from "node:assert/strict";
import { it } from "node:test";
import type { CalendarData, DayFeed, FeedItem, PersonalDay } from "../src/lib/api";
import { dayClock, rowsForDay, showNextReminder } from "../src/lib/components/home/day.ts";

const now = Date.parse("2027-01-15T16:15:00Z"); // already the 16th for the owner
const day: PersonalDay = {
  zone: "Asia/Singapore", weather: "", handoffs: [], attention: [],
  items: [{
    id: "r1", kind: "reminder", at: "2027-01-16T00:30:00+08:00", all_day: false, state: "upcoming",
    title: "Dentist", href: "/app/work/reminders?id=r1", event_key: "dentist",
  }],
};
const visit: CalendarData["events"][number] = {
  text: "Dentist", at: "2027-01-15T17:00:00Z", end: "2027-01-15T18:00:00Z", kind: "calendar",
  all_day: false, when: "", event_key: "dentist", occurrence_key: "work",
};
const calendar: CalendarData = { status: "ok", reason: "", days: 2, timezone: day.zone, now: "", scope: "", events: [visit] };
const shared: FeedItem = {
  id: "shared", title: "Dentist", at: visit.at, end: visit.end, all_day: false, href: "", state: "upcoming",
  detail: "Invitations", occurrence_key: "work",
};
const feed = (...items: FeedItem[]): DayFeed => ({ detail: "", items, status: "ok" });

it("keeps a later reminder visible without duplicating the agenda or the legacy Coming up list", () => {
  const quiet = { ...day, items: [] };
  assert.equal(showNextReminder(quiet, true, false), true);
  assert.equal(showNextReminder(quiet, false, false), false);
  assert.equal(showNextReminder(day, true, false), false);
  assert.equal(showNextReminder(undefined, true, true), false);
  assert.equal(showNextReminder(undefined, true, false), true);
});

it("uses owner dates across a skipped and a repeated hour", () => {
  const spring = dayClock("Europe/London", Date.parse("2027-03-28T22:55:00Z"));
  const fall = dayClock("Europe/London", Date.parse("2027-10-30T23:05:00Z"));
  assert.deepEqual([spring.today, spring.tomorrow], ["2027-03-28", "2027-03-29"]);
  assert.deepEqual([fall.today, fall.tomorrow], ["2027-10-31", "2027-11-01"]);
});

it("merges by event identity only and keeps the linked reminder usable when access is lost", () => {
  const same = { ...day.items[0], id: "r2", event_key: undefined };
  const local = { ...day, items: [...day.items, same] };
  const current = rowsForDay(local, calendar, {}, now, false);
  assert.deepEqual(current.rows.map(row => row.time), ["00:30", "01:00"]);
  assert.equal(current.rows[1].href, day.items[0].href);
  assert.match(current.rows[1].detail, /Reminder 00:30/);
  const after = rowsForDay(local, { ...calendar, status: "off" }, {}, now, false);
  assert.deepEqual(after.rows.map(row => row.id), ["r1", "r2"]);
});

it("an invited copy disappears but another occurrence, an unrelated meeting and a partial feed stay", () => {
  const repeated = { ...shared, id: "later", at: "2027-01-15T20:00:00Z", end: "2027-01-15T21:00:00Z" };
  const other = { ...shared, id: "other", occurrence_key: undefined };
  const feedRows = { ...feed(shared, repeated, other), status: "partial" as const };
  const current = rowsForDay(day, calendar, { calendars: feedRows }, now, false);
  assert.deepEqual(current.rows.map(row => row.time), ["01:00", "01:00", "04:00"]);
});

it("keeps ongoing and all-day events but treats midnight as an exclusive end", () => {
  const long = { ...shared, at: "2027-01-14T16:00:00Z", end: "2027-01-16T16:00:00Z", all_day: true };
  const active = { ...shared, id: "active", at: "2027-01-15T16:00:00Z" };
  const ended = { ...active, id: "ended", end: new Date(now).toISOString() };
  const inputs = { calendars: feed(long, active, ended) };
  const today = rowsForDay(day, null, inputs, now, false);
  assert.deepEqual(today.rows.map(row => row.time), ["Now", "All day", "00:30"]);
  assert.equal(rowsForDay(day, null, inputs, now, true).rows.length, 0);
});

it("never turns a sensor reading or an unanchored mail deadline into a scheduled event", () => {
  const settings = {
    home_assistant: feed(shared),
    travel: feed({ ...shared, at: null, detail: "48 hours before departure" }),
    tasks: feed({ ...shared, id: "old", at: "2027-01-13T16:00:00Z", all_day: true }, { ...shared, at: null }),
    github: { ...feed(shared), status: "failed" as const },
  };
  const { rows, context } = rowsForDay(day, null, settings, now, false);
  assert.deepEqual(rows.map(row => row.id), ["r1", "tasks:old"]);
  assert.equal(rows[1].overdue, true);
  assert.deepEqual(Object.keys(context).sort(), ["home_assistant", "tasks", "travel"]);
  assert.equal(rowsForDay(day, null, settings, now, true).rows.length, 0);
});
