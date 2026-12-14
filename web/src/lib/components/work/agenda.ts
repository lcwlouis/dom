/** Work in calendar dates, including across 23- and 25-hour days. */
export function ownerDate(at: number, timeZone: string) {
  return new Intl.DateTimeFormat("sv-SE", { timeZone, year: "numeric", month: "2-digit", day: "2-digit" }).format(at);
}

export function dated(at: string, now: number, timeZone: string) {
  const day = ownerDate(Date.parse(at), timeZone);
  const today = ownerDate(now, timeZone);
  const tomorrow = new Date(Date.parse(today) + 86_400_000).toISOString().slice(0, 10);
  const label = new Intl.DateTimeFormat("en-GB", {
    timeZone, day: "numeric", month: "short", year: "numeric", hour: "2-digit", minute: "2-digit",
  }).format(Date.parse(at));
  return day === tomorrow ? "Tomorrow · " + label : label;
}
