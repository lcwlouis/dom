import type { CalendarData, DayFeed, DayItem, FeedItem, PersonalDay, SourceKey } from "../../api";

export type Feeds = Partial<Record<SourceKey, DayFeed>>;
export type DayRow = {
  id: string; title: string; href: string; time: string; detail: string; order: number;
  kind: DayItem["kind"] | "calendar" | "tasks" | "travel"; active: boolean; overdue: boolean;
};

const labels = { reminder: "Reminder", target: "Goal due", checkin: "Goal check-in", sending: "Automatic send" };

/** The agenda covers reminders through tomorrow. Keep the first later reminder visible on a quiet day. */
export function showNextReminder(day: PersonalDay | undefined, hasNext: boolean, inComingUp: boolean) {
  return day ? hasNext && !day.items.some(row => row.kind === "reminder") : !inComingUp;
}

/** A wall date in the owner's zone. Advance this date on a UTC calendar rather than adding 24 hours to an instant. */
export function dayClock(zone: string, now: number) {
  const date = new Intl.DateTimeFormat("sv-SE", { timeZone: zone, year: "numeric", month: "2-digit", day: "2-digit" });
  const time = new Intl.DateTimeFormat("en-GB", { timeZone: zone, hour: "2-digit", minute: "2-digit" });
  const short = new Intl.DateTimeFormat("en-GB", { timeZone: zone, day: "numeric", month: "short" });
  const today = date.format(now);
  const tomorrow = new Date(Date.parse(today) + 86_400_000).toISOString().slice(0, 10);
  return { today, tomorrow, date: date.format, time: time.format, short: short.format };
}

type Event = { at: string; end?: string | null; all_day: boolean; occurrence_key?: string };
function occurrence(item: Event) {
  if (!item.occurrence_key || !item.end) return "";
  return [item.occurrence_key, Date.parse(item.at), Date.parse(item.end), item.all_day].join("/");
}

export function rowsForDay(day: PersonalDay, calendar: CalendarData | null, feeds: Feeds, now: number, tomorrow: boolean) {
  const clock = dayClock(day.zone, now);
  const date = tomorrow ? clock.tomorrow : clock.today;
  const rows: DayRow[] = [];
  const linked = new Set<string>();
  const occurrences = new Set<string>();
  const context: Partial<Record<SourceKey, FeedItem[]>> = {};

  function event(item: Event, id: string, title: string, source: string, href: string, key?: string) {
    const start = Date.parse(item.at), end = Date.parse(item.end ?? "");
    if (!Number.isFinite(start) || !Number.isFinite(end) || end <= start || end <= now) return;
    // The end is exclusive, even for a multi-day all-day booking.
    if (clock.date(start) > date || clock.date(end - 1) < date) return;
    const uid = occurrence(item);
    if (uid && occurrences.has(uid)) return;
    if (uid) occurrences.add(uid);
    const active = !tomorrow && !item.all_day && start <= now;
    const continuing = clock.date(start) < date;
    const time = item.all_day ? "All day" : active ? "Now" : continuing ? "Ongoing" : clock.time(start);
    const detail = [source];
    if (!item.all_day) detail.push("Until " + (clock.date(end) === date ? "" : clock.short(end) + " ") + clock.time(end));
    const reminder = key && day.items.find(i => i.kind === "reminder" && i.event_key === key && clock.date(Date.parse(i.at)) === date);
    if (reminder) {
      linked.add(reminder.id);
      detail.push((reminder.state === "overdue" ? "Overdue reminder " : "Reminder ") + clock.time(Date.parse(reminder.at)));
    }
    rows.push({ id, kind: "calendar", title, time, order: start, detail: detail.join(" · "), active,
      href: reminder ? reminder.href : href, overdue: reminder ? reminder.state === "overdue" : false });
  }

  if (calendar?.status === "ok" || calendar?.status === "partial") {
    calendar.events.forEach((item, i) => event(item, "calendar:" + i, item.text, "Calendar", "", item.event_key));
  }

  function scheduled(at: number, allDay: boolean, kind: DayRow["kind"], id: string, title: string,
                     detail: string, href: string, overdue: boolean) {
    const previous = clock.date(at) < date;
    if (clock.date(at) !== date && !(previous && !tomorrow)) return;
    const time = previous ? clock.short(at) : allDay ? "All day" : clock.time(at);
    rows.push({ id, kind, title, href, detail, time, order: at, active: false, overdue });
  }
  for (const item of day.items) {
    if (linked.has(item.id)) continue;
    scheduled(Date.parse(item.at), item.all_day, item.kind, item.id, item.title, labels[item.kind],
      item.href, item.state === "overdue");
  }

  for (const key of Object.keys(feeds) as SourceKey[]) {
    const feed = feeds[key];
    if (!feed || (feed.status !== "ok" && feed.status !== "partial")) continue;
    for (const item of feed.items) {
      const id = key + ":" + item.id;
      const at = Date.parse(item.at ?? "");
      if (key === "calendars") {
        if (item.at) event({ ...item, at: item.at }, id, item.title, item.detail || "Shared calendar", item.href);
      } else if ((key === "tasks" || key === "travel") && Number.isFinite(at) && clock.date(at) <= clock.tomorrow) {
        const late = item.all_day ? clock.date(at) < clock.today : at < now;
        const label = key === "tasks" ? "Google Tasks" : "Travel email";
        scheduled(at, item.all_day, key, id, item.title, [label, item.detail].filter(Boolean).join(" · "), item.href, late);
      } else {
        // A sensor timestamp is a reading, never an appointment.
        (context[key] ??= []).push(item);
      }
    }
  }
  rows.sort((a, b) => Number(b.active) - Number(a.active) || Number(a.overdue) - Number(b.overdue) ||
    (a.overdue ? b.order - a.order : a.order - b.order) || a.id.localeCompare(b.id));
  return { rows, context, clock };
}
