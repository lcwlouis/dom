import type { JobRun, ScheduledJob } from "$lib/api";

// How both looks of Scheduled jobs word a job and its runs.

const DAY_NAMES = ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"] as const;

export const money = (amount: number) => `$${amount.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`;

export function scheduleLabel(mask: number, at: string): string {
  let daysLabel: string;
  if (mask === 127) daysLabel = "Daily";
  else if (mask === 31) daysLabel = "Weekdays";
  else if (mask === 96) daysLabel = "Weekends";
  else daysLabel = DAY_NAMES.filter((_, i) => (mask & (1 << i)) !== 0).join(", ");
  return `${daysLabel} · ${at}`;
}

export function sourceLabel(job: ScheduledJob): string {
  const source = job.source;
  let label = source;
  if (source === "dm") label = "From your DM";
  else if (source === "dashboard") label = "Created on dashboard";
  else if (source.startsWith("import:")) {
    const name = source.slice("import:".length);
    const services: Record<string, string> = { chatgpt: "ChatGPT", claude: "Claude", muse: "Muse", other: "another assistant" };
    label = `Imported from ${services[name] ?? name}`;
  }
  // The mark stays after approval: the words came from outside content, even though the owner approved the card.
  const marks = {
    read: "proposed after Dom read outside content",
    imported: "words from outside content",
    held: "words from a held reminder",
  };
  return job.outside_content ? `${label}, ${marks[job.outside_content]}` : label;
}

export function pauseTooltip(job: ScheduledJob): string {
  if (job.paused_reason === "failures") return "Paused automatically after 3 failed runs in a row.";
  if (job.paused_reason === "setup") return "Paused because web search or the Jev screen is not configured.";
  return "Paused by you.";
}

export function runStateLabel(state: JobRun["state"]): string {
  const labels: Record<JobRun["state"], string> = {
    sent: "Sent",
    nothing: "Nothing to say",
    held: "Held",
    failed: "Failed",
    uncertain: "Uncertain",
    blocked: "Blocked",
    missed: "Missed",
    off: "Skipped",
    deferred: "Waiting",
    generating: "Running",
    delivering: "Sending",
    preview: "Preview",
  };
  return labels[state] ?? state;
}

export function runTone(state: JobRun["state"]): "secondary" | "destructive" | "outline" | "default" {
  if (state === "sent" || state === "preview") return "secondary";
  if (state === "held" || state === "failed" || state === "blocked") return "destructive";
  return "outline";
}
