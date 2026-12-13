import type { WaitingCard, WaitingData } from "$lib/api";
import type { InspectResult } from "$lib/components/kit/Inspect.svelte";
import type { Status } from "$lib/components/kit/status";

export type CrossChatProposal = Extract<WaitingCard, { type: "proposal" }>;
export type SettledRow = WaitingData["settled"][number];

const DESTINATION_PATTERNS = [
  /^Send a (?:message|voice note|video note) to "(.+)"$/,
  /^Start a conversation in "(.+)"$/,
];

/** Destination chat name when the backend's proposal title carries it (`Send a ... to "<chat>"` or `Start a conversation in "<chat>"`). */
export function destinationChat(card: Pick<CrossChatProposal, "title">): string | null {
  for (const pattern of DESTINATION_PATTERNS) {
    const match = pattern.exec(card.title);
    if (match?.[1]) return match[1];
  }
  return null;
}

/** Whether the held item is a message, voice note, video note, or Ask-first opener. */
export function messageKindLabel(card: Pick<CrossChatProposal, "title" | "opener">): string {
  if (card.opener) return "Opener";
  if (card.title.startsWith("Send a voice note to ")) return "Voice note";
  if (card.title.startsWith("Send a video note to ")) return "Video note";
  return "Message";
}

/** Concise one-line preview text for a Waiting row, keeping whitespace collapsed. */
export function previewText(text: string | undefined, maxLength = 88): string {
  const collapsed = (text ?? "").replace(/\s+/g, " ").trim();
  if (!collapsed) return "";
  if (collapsed.length <= maxLength) return collapsed;
  return `${collapsed.slice(0, maxLength - 1).trimEnd()}…`;
}

/** Short context line under a held message's row title. */
export function crossChatRowContext(card: Pick<CrossChatProposal, "text" | "label" | "leak_score" | "opener">): string {
  const snippet = previewText(card.text);
  const cue = holdCue(card);
  if (snippet && cue) return `“${snippet}” · ${cue}`;
  return snippet ? `“${snippet}”` : cue;
}

function holdCue(card: Pick<CrossChatProposal, "label" | "leak_score" | "opener">): string {
  const lower = card.label.toLowerCase();
  if (card.opener) return card.opener.leak;
  if (lower.includes("outside content")) return "Outside content";
  if (lower.includes("could not send by itself")) return "Held after undo";
  if (card.leak_score === null || card.leak_score === undefined) return "Leak check unavailable";
  return `Leak score ${card.leak_score}/3`;
}

/** Brief one-clause hold reason for the Inspect subtitle, with no duplicated title/destination. */
export function briefHoldReason(card: Pick<CrossChatProposal, "label" | "opener">): string {
  const lower = card.label.toLowerCase();
  if (card.opener) return "Held under Ask first";
  if (lower.includes("outside content")) return "Drafted after Dom read outside content";
  if (lower.includes("could not send by itself")) return "Could not go out by itself";
  return "Held for your approval";
}

/** One brief origin line and one hold reason shown beneath the title in Inspect. */
export function crossChatInspectOrigin(card: Pick<CrossChatProposal, "label" | "reason" | "opener">): string {
  const reason = card.reason?.trim();
  const hold = briefHoldReason(card);
  return reason ? `${reason} · ${hold}` : hold;
}

/** Visible risk warning when leak checking was unavailable, elevated, or partial; null when clean. */
export function crossChatRiskWarning(card: Pick<CrossChatProposal, "leak_score" | "opener">): string | null {
  if (card.opener) {
    return /no leak check|backup|unavailable/i.test(card.opener.leak)
      ? `${card.opener.leak} — review before approving.`
      : null;
  }
  if (card.leak_score === null || card.leak_score === undefined) {
    return "Leak check unavailable — review before approving.";
  }
  if (card.leak_score >= 1) {
    return `Leak score ${card.leak_score}/3 — review for private details.`;
  }
  return null;
}

/** Why the message was held, from the fields the API returns. */
export function holdReasonLines(card: Pick<CrossChatProposal, "label" | "leak_score" | "opener">): string[] {
  const lower = card.label.toLowerCase();
  if (card.opener) {
    return [
      `${card.opener.leak}. Goes out only if nobody writes there first.`,
      "Held under Ask first",
    ];
  }
  const lines: string[] = [];
  if (lower.includes("outside content")) {
    lines.push("Drafted after Dom read outside content, so it waits for your OK.");
  } else if (lower.includes("could not send by itself")) {
    lines.push("Could not go out by itself after its undo window, so it waits for your OK.");
  } else {
    lines.push("Held for your approval before Dom sends it to another chat.");
  }
  const leak = card.leak_score === null || card.leak_score === undefined
    ? "Leak check unavailable"
    : `Leak score ${card.leak_score}/3`;
  lines.push(leak);
  return lines;
}

/** What approving will do, shown above the Approve/Refuse actions in Inspect. */
export function crossChatInspectEffect(card: Pick<CrossChatProposal, "title" | "opener">): string {
  const dest = destinationChat(card);
  const target = dest ? `“${dest}”` : "that chat";
  if (card.opener) {
    return `Approving sends this opener to ${target} only if nobody writes there first. Refusing drops it.`;
  }
  return `Approving queues this exact text to send to ${target}. Refusing sends nothing.`;
}

export type DecidedCrossChat =
  | { kind: "changed"; message: string; announcement: string }
  | { kind: "problem"; message: string; announcement: string }
  | { kind: "settled"; result: InspectResult; deliveryNote?: string; announcement: string };

export type CrossChatOutcomeContext = {
  settledRow?: Pick<SettledRow, "status" | "outcome" | "title">;
  stillPending?: boolean;
  reconcileFailed?: boolean;
  refusal?: string | null;
};

/** Map `POST /api/waiting/decide` (or a reconciled state) into Inspect's outcome, settled note, and polite live announcement. */
export function crossChatDecideOutcome(
  answer: { ok: boolean; message: string; approval?: string; delivery?: string | null } | null,
  context: CrossChatOutcomeContext = {},
): DecidedCrossChat {
  const { settledRow, stillPending = false, reconcileFailed = false, refusal = null } = context;

  if (answer?.approval === "changed") {
    const message = "Changed since you looked. Review this version, then decide again.";
    return { kind: "changed", message, announcement: message };
  }
  if (answer?.approval === "approved") {
    if (answer.delivery === "failed") {
      const text = "Approved, but the message will not be sent.";
      return { kind: "settled", result: { tone: "refused", text }, deliveryNote: "Not sent", announcement: text };
    }
    if (answer.delivery === "pending") {
      const text = "Approved. Not queued yet; Dom queues it on his next check.";
      return { kind: "settled", result: { tone: "ok", text }, deliveryNote: "Waiting to queue", announcement: text };
    }
    const text = answer.delivery === "queued"
      ? "Approved and queued to send."
      : (answer.message || "Approved.");
    return { kind: "settled", result: { tone: "ok", text }, deliveryNote: answer.delivery === "queued" ? "Queued to send" : undefined, announcement: text };
  }
  if (answer?.approval === "rejected") {
    const text = "Refused. Nothing will be sent.";
    return { kind: "settled", result: { tone: "refused", text }, announcement: text };
  }
  if (answer?.approval === "expired") {
    const text = "Expired. Nothing was sent.";
    return { kind: "settled", result: { tone: "refused", text }, announcement: text };
  }
  if (answer?.approval === "pending") {
    const message = answer.message || "Could not decide this message. It is still pending.";
    return { kind: "problem", message, announcement: message };
  }
  if (answer === null) {
    if (refusal) {
      return { kind: "problem", message: refusal, announcement: refusal };
    }
    if (!reconcileFailed && settledRow) {
      const label = settledOutcomeLabel(settledRow);
      const text = `Connection dropped. Dom's records show this was settled: ${label}.`;
      return { kind: "settled", result: { tone: "unknown", text }, announcement: text };
    }
    if (!reconcileFailed && stillPending) {
      const message = "No answer came back, and Dom's records show this message is still waiting. Decide again.";
      return { kind: "problem", message, announcement: message };
    }
    const text = "Couldn't confirm what happened. Reload to check.";
    return { kind: "settled", result: { tone: "unknown", text }, announcement: text };
  }
  if (settledRow) {
    const label = settledOutcomeLabel(settledRow);
    const text = `Already settled: ${label}.`;
    return {
      kind: "settled",
      result: { tone: settledRow.status === "approved" ? "ok" : "unknown", text },
      announcement: text,
    };
  }
  if (!answer.ok && stillPending) {
    const message = answer.message || "Could not decide this message. It is still pending.";
    return { kind: "problem", message, announcement: message };
  }
  const text = answer.message || "Already handled.";
  return { kind: "settled", result: { tone: "unknown", text }, announcement: text };
}

/** Human-readable status word for a settled item (aligns "rejected" with the UI's "Refused"). */
export function settledOutcomeLabel(row: Pick<SettledRow, "status" | "outcome">, deliveryNote?: string): string {
  if (deliveryNote) return `${row.status === "approved" ? "Approved" : row.outcome} · ${deliveryNote}`;
  if (row.outcome === "rejected") return "Refused";
  if (row.outcome === "approved") return "Approved";
  if (row.outcome === "expired") return "Expired";
  return row.outcome;
}

/** Map a settled row to a StatusGlyph status. */
export function settledStatusOf(row: Pick<SettledRow, "status" | "outcome">, deliveryNote?: string): Status {
  if (deliveryNote === "Not sent") return "failed";
  if (row.outcome === "Cancelled") return "cancelled";
  if (row.outcome === "Not sent" || row.outcome === "May not have been sent") return "failed";
  if (row.status === "approved") return "done";
  if (row.status === "rejected") return "cancelled";
  if (row.status === "expired") return "held";
  return "failed";
}
