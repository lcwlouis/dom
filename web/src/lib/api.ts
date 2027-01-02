import type { Activity } from "$lib/components/Orbit.svelte";
import { toast } from "$lib/toast.svelte";

/** Dom right now, for the status pill and the Orbit's pose on every page (`status` in dom/web/api.py). `tone` is how
 * the pill looks: live work, something waiting for the owner, awake and idle, or resting (asleep or away). */
export type ShellStatus = {
  activity: Activity;
  presence: "online" | "asleep" | "offline";
  line: string;
  tone: "live" | "waiting" | "idle" | "rest";
  href: string;
};
export type ShellData = { waiting: number; queue?: { count: number; decisions: number; automatic_sends: number; as_of: string | null }; version: string; status: ShellStatus | null; memory_layered?: boolean; carried?: boolean; session?: boolean };

export type Upcoming = {
  at: string; when: string; kind: "reminder" | "calendar" | "checkin" | "sending"; text: string; event_key?: string;
};

export type CalendarData = {
  status: "ok" | "partial" | "failed" | "off" | "disconnected";
  reason: string; scope: string; days: number; now: string; timezone: string; more?: boolean;
  events: (Upcoming & { end: string; all_day: boolean; occurrence_key?: string })[];
};

export type DayItem = {
  id: string; kind: "reminder" | "checkin" | "target" | "sending"; title: string; href: string;
  at: string; end?: string; all_day: boolean; state: "overdue" | "upcoming" | "now"; event_key?: string;
};
export type PersonalDay = {
  zone: string; weather: string; items: DayItem[];
  handoffs: { id: string; title: string; href: string }[];
  attention: { label: string; detail: string; href: string }[];
};
export type SourceKey = "travel" | "tasks" | "calendars" | "github" | "home_assistant" | "proxmox";
export type DaySource = {
  key: SourceKey; label: string; detail: string; revision: string; configured: boolean; enabled: boolean;
};
export type FeedItem = {
  id: string; title: string; detail: string; href: string; at: string | null; end: string | null;
  all_day: boolean; state: "overdue" | "now" | "upcoming" | "attention" | "normal"; occurrence_key?: string;
};
export type DayFeed = { status: CalendarData["status"]; detail: string; items: FeedItem[] };

export type PresenceLink = { label: string; href: string };
export type PresenceTile = { kind: "photo" | "voice" | "video_note"; when: string; label: string; src: string | null };
export type PresenceEvent = {
  at: string; when: string; minute: number;
  kind: PresenceTile["kind"] | "reply" | "quiet" | "reminder" | "import" | "checkin"; text: string;
};
export type PresenceItem =
  | { id: "now"; head: string; detail: string; chips: string[]; link: PresenceLink }
  | { id: "coming"; rows: Upcoming[] }
  | { id: "today"; events: PresenceEvent[]; count: number; now: number; clock: string; sleep: [number, number][]; sleep_label: string }
  | { id: "memory"; head: string; when: string; meter: { file: string; percent: number } | null }
  | { id: "media"; tiles: PresenceTile[]; count: number }
  | { id: "spend"; amount: number; cap: number; estimated: boolean; top: string };

/** GET /api/home (dom/web/api.py). */
export type HomeData =
  | { setup: true }
  | {
      setup: false;
      day?: PersonalDay;
      now: { greeting: string; date: string; clock: string; iso: string };
      presence: { state: "online" | "asleep" | "offline"; title: string; detail: string };
      /** Dom in the owner's DM alone: awake is per chat, and `presence` is his state across all of them. */
      dm_presence: { state: "online" | "asleep" | "offline"; title: string; detail: string };
      activity: Activity;
      /** `activity` for the owner's DM alone, to read beside `dm_presence`. */
      dm_activity: Activity;
      provider_budget: string | null;
      daily_cap_reached: boolean;
      memory_failed: boolean;
      surfacing: PresenceItem[];
      vibe: {
        mode: "auto" | "locked" | "none";
        title: string;
        description: string;
        reason: string;
        since: string;
        /** The last picks, newest first: the day, the preset, the mood it was picked for ("" for a switch) and who picked it. */
        history: { day: string; title: string; mood: string; source: string }[];
        /** Set when the owner's Classic preset lists no moods, so the daily pick can't use it. */
        notice: string;
      };
      waiting: { count: number; decisions: number; automatic_sends: number; imminent_send: boolean; as_of: string; items: { label: string; detail: string; title: string; units: number; mode: "requires_decision" | "automatic_send"; target: { type: string; href?: string; publicId?: string; id?: number; proposalId?: string } }[]; href: string };
      today: {
        overdue: number;
        turns: number;
        replies: number;
        spend: number;
        /** Some of it is an estimate (a model Dom has no price for): show the ≈. */
        spend_estimated: boolean;
        cap: number;
        hourly: number[];
        next_reminder: { when: string; text: string } | null;
      };
      recent: { chat: string; text: string; at: string }[];
      desktop: { enabled: boolean; task: { brief: string; status: string } | null };
      for_you?: ForYou;
      goals?: { active_count: number };
    };

/**
 * The sign-in or session ran out. Two things say so, and nothing else does:
 * - Dom's middleware answers 403 with `X-Dom-Session: expired` (dom/web/app.py). Its other plain-text 403s, and a route's
 *   JSON 403 (a read-only file), refuse one request and say why.
 * - Cloudflare Access answers before Dom does once its own session lapses: a 401 for a request sending
 *   `X-Requested-With: XMLHttpRequest` (every request here does; without it, a redirect `fetch` can't read). Dom's main
 *   app never answers 401. Setup mode's own app does, for a missing sign-in link, and its wizard (`/api/onboarding/`)
 *   shows that itself, so those paths are not expiry.
 * Then the page is hidden (`onExpired`, shell.svelte.ts), the remembered reads are dropped, and every answer still on
 * its way is dropped too: nothing private is shown again until a reload signs in.
 *
 * `X-Dom-Session: unverified` (503) is the opposite: Dom couldn't check the sign-in just now (Cloudflare's keys were
 * unreachable). Nothing expired, so the page stays and the caller is told to try again.
 */
const AJAX = { "X-Requested-With": "XMLHttpRequest" };
const expiredBy = (response: Response, path: string) =>
  (response.status === 403 && response.headers.get("X-Dom-Session") === "expired") ||
  (response.status === 401 && !path.startsWith("/api/onboarding/"));
const UNVERIFIED = "Couldn't check your sign-in. Try again in a moment.";
const unverifiedBy = (response: Response) => response.status === 503 && response.headers.get("X-Dom-Session") === "unverified";
let toldAt = 0;
/** The read's error for an unverified sign-in, toasted at most once every 30 seconds (the shell asks every ten). */
function unverified(): Error {
  if (Date.now() - toldAt > 30_000) {
    toldAt = Date.now();
    toast.show("error", UNVERIFIED);
  }
  return new Error(UNVERIFIED);
}
let ended = false;
let onEnd: () => void = () => {};
export function onExpired(listener: () => void) {
  onEnd = listener;
}
/** Also told when the session ends, by expiry or signing out: what a page keeps in memory for this owner goes then
 * (Chat's unsent drafts). Returns the unsubscribe. */
const ends = new Set<() => void>();
export function onSessionEnd(listener: () => void): () => void {
  ends.add(listener);
  return () => ends.delete(listener);
}
function expire() {
  if (ended) return;
  ended = true;
  kept.clear();
  for (const listener of ends) listener();
  onEnd();
}
/** Signing out: like expiry, the remembered reads go and every answer still on its way is dropped (nothing is read
 * again or kept while the browser moves to the sign-in page), but the page doesn't show "access expired" first. */
export function leave() {
  ended = true;
  kept.clear();
  for (const listener of ends) listener();
}
/** A request that never answers: a read or write cut off by expiry, so its caller shows nothing more. */
const dropped = <T>() => new Promise<T>(() => {});

/**
 * A read. Past expiry it is dropped (see `expire`); any other failure is an Error naming the status.
 *
 * Late reads never overwrite newer state. Every write moves the generation (`writes`) on, before it is sent and again
 * once it is answered. A read that began in an older generation may hold what the write changed, so its answer is
 * never shown, nor kept: once the writes in flight are over it is read again, until a read begins and ends with no write
 * between. A page therefore never shows a list from before its own approve, however late that list's answer arrives.
 * After `RETRIES` such reads (writes landing one after another) the latest answer is shown, but not kept.
 *
 * Identical reads in flight in the same generation share one request when they begin within a moment of each other
 * (a write's refresh, a page change and a tab coming back all asking for /api/shell at once). A later one asks by
 * itself, so one read that never answers can't hold up the polls after it. A read with its own `signal` asks by itself
 * too, so aborting it aborts nothing else. Each reader that joins gets its own copy, so no page changes another's.
 */
export async function getJSON<T>(path: string, signal?: AbortSignal, { keep = false }: { keep?: boolean } = {}): Promise<T> {
  for (let tries = 0; ; tries++) {
    if (ended) return dropped();
    const since = writes;
    const data = (await (signal ? request(path, signal) : shared(path, since))) as T;
    if (ended) return dropped();
    if (since === writes) {
      if (keep) {
        kept.delete(path);
        kept.set(path, data);
        if (kept.size > KEPT) kept.delete(kept.keys().next().value!);
      }
      return data;
    }
    if (tries >= RETRIES) return data; // began before a write: shown, never kept
    await settled(); // began before a write: its answer may predate it, so ask again once the writes are over
  }
}
const RETRIES = 3;

/** One request, answered: past expiry it never answers (see `expire`). */
async function request(path: string, signal?: AbortSignal): Promise<unknown> {
  const response = await fetch(path, { credentials: "same-origin", headers: { Accept: "application/json", ...AJAX }, signal });
  if (expiredBy(response, path)) expire();
  if (ended) return dropped();
  if (unverifiedBy(response)) throw unverified();
  if (!response.ok) throw new Error(`${response.status} ${response.statusText}`.trim());
  return response.json();
}

/** The reads in flight, by path, with the generation and moment each began: a read joins one only from its own
 * generation, begun less than `BURST` ms before it. */
const inFlight = new Map<string, { since: number; at: number; answer: Promise<unknown> }>();
const BURST = 2_000;
function shared(path: string, since: number): Promise<unknown> {
  const going = inFlight.get(path);
  const now = performance.now();
  if (going?.since === since && now - going.at < BURST) return going.answer.then((data) => structuredClone(data));
  const answer = request(path).finally(() => {
    if (inFlight.get(path)?.answer === answer) inFlight.delete(path);
  });
  inFlight.set(path, { since, at: now, answer });
  return answer;
}

/**
 * Stale-while-revalidate for a page's own data: a page reads with `getJSON(path, undefined, { keep: true })` and starts
 * from `remembered(path)`, so coming back to it shows what it showed last at once while the fresh read replaces it,
 * instead of a loading state each time. Only this tab's memory holds them, the last few pages' worth. Any write forgets
 * them all, so a page never comes back showing something a write since changed (a switch flipping back, then forward).
 */
export function remembered<T>(path: string): T | null {
  return (kept.get(path) as T | undefined) ?? null;
}
const kept = new Map<string, unknown>();
/** How many reads are remembered: read by the screens to check expiry empties them (main.ts). */
export const keptSize = () => kept.size;
const KEPT = 40;
let writes = 0;
/** Writes sent and not yet over, and the reads waiting for them to be (`settled`). */
let writing = 0;
const waiters: (() => void)[] = [];
const settled = () => (writing === 0 ? Promise.resolve() : new Promise<void>((resolve) => waiters.push(resolve)));
const wrote = new Set<() => void>();
/**
 * Called once each write is over (answered, refused, or its answer lost), so what shows the owner's state everywhere
 * asks again: the shell's counts and status (shell.svelte.ts), and Today while it is open. Not after expiry. Returns the
 * unsubscribe.
 */
export function onWrite(listener: () => void): () => void {
  wrote.add(listener);
  return () => wrote.delete(listener);
}

/**
 * A failed write: the status and the server's `detail`, plus per-slot `errors` where the route gives them. `lost`: no
 * answer Dom gave was read (the connection dropped, a 5xx from Dom or the proxy in front of him, or a body that isn't
 * JSON), so the write may have been carried out: read again to see, never retry it blindly. A refusal (4xx) is not lost.
 */
export class ApiError extends Error {
  constructor(
    readonly status: number,
    message: string,
    readonly errors: { index: number; error: string }[] = [],
    readonly lost = false,
  ) {
    super(message);
  }
}

/**
 * The write pattern every ported page uses: `send("/api/...", body)`.
 *
 * - Writes are POST with a JSON body. Dom's middleware (dom/web/app.py) lets a POST through only when it is
 *   authenticated, its path is listed in a JSON_POSTS set, its Content-Type is application/json and its Origin is
 *   Dom's own; a same-origin fetch sends that Origin itself. Add each new write route to JSON_POSTS.
 * - On a 4xx/5xx or a network failure it shows the server's `detail` (or a plain message) as an error toast, then
 *   throws an ApiError so the caller can put things back or mark the failing field. Pass `quiet` when the caller
 *   shows the error itself.
 * - Settings writes take the GET's `revision`; a 409 means the file moved under the page: reload, then retry.
 * - Every write forgets the pages' remembered reads (`remembered`). Pass `reads` for a POST that changes nothing (a
 *   plugin panel's render), so it doesn't.
 * - Optimistic UI only where a write cannot fail on content (a switch): flip at once, flip back in the catch.
 *   Anything the server checks or tests (a provider) waits for the answer.
 */
export async function send<T>(path: string, body: unknown, { quiet = false, reads = false }: { quiet?: boolean; reads?: boolean } = {}): Promise<T> {
  if (ended) return dropped();
  if (reads) return write<T>(path, body, quiet, reads);
  writing++;
  try {
    return await write<T>(path, body, quiet, reads);
  } finally {
    if (--writing === 0) for (const resolve of waiters.splice(0)) resolve();
    if (!ended) for (const listener of wrote) listener();
  }
}

async function write<T>(path: string, body: unknown, quiet: boolean, reads: boolean): Promise<T> {
  if (!reads) forget();
  let response: Response;
  try {
    response = await fetch(path, {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json", Accept: "application/json", ...AJAX },
      body: JSON.stringify(body),
    });
    if (!reads) forget(); // a read that began while this write was under way may predate it too
  } catch {
    if (!reads) forget(); // it may have reached Dom: a read begun meanwhile may predate it
    return ended ? dropped() : fail(new ApiError(0, "Couldn't reach Dom. Check the connection and try again.", [], true), quiet);
  }
  if (expiredBy(response, path)) expire();
  if (ended) return dropped();
  if (unverifiedBy(response)) return fail(new ApiError(503, UNVERIFIED), quiet);
  if (response.ok) {
    try {
      const data = (await response.json()) as T;
      return ended ? dropped() : data;
    } catch {
      return fail(new ApiError(response.status, "Dom answered with something that isn't JSON. Reload and try again.", [], true), quiet);
    }
  }
  let result: { detail?: unknown; errors?: { index: number; error: string }[] } = {};
  try {
    result = await response.json();
  } catch {
    // a plain-text error page: fall back to the status below
  }
  if (ended) return dropped();
  const detail = typeof result.detail === "string" ? result.detail : `Request failed (${response.status}).`;
  return fail(new ApiError(response.status, detail, Array.isArray(result.errors) ? result.errors : [], response.status >= 500), quiet);
}

/** Drop every remembered read: called around every write. */
export function forget() {
  writes++;
  kept.clear();
}

function fail(error: ApiError, quiet: boolean): never {
  if (!quiet) toast.show("error", error.message);
  throw error;
}

/** GET/POST /api/models and /api/models/test (dom/web/model_settings.py). */
export type Role = "chat" | "media" | "drafting" | "search" | "escalation" | "embedding";
/** The routing roles plus the decision roles (triage), which have one endpoint and no effort. */
export type SettingsRole = Role | "triage";
export type SearchProviderId = "searxng" | "openrouter" | "deepseek" | "tavily" | "firecrawl";
/** The service a provider talks to (dom/config.py ProviderKind). */
export type ProviderKind = "openai" | "openrouter" | "anthropic" | "gemini" | "searxng" | "deepseek" | "tavily" | "firecrawl";
/** What a provider is for: model roles, studio backups, triage or web search (dom/config.py ProviderType). */
export type ProviderType = "chat" | "media" | "decisions" | "search";

/** What OpenRouter endpoints may do with a studio backup's request: zdr is the default (dom/config.py). Chat routes
 * always use zdr. */
export type DataPolicy = "zdr" | "no_training" | "any";

export type Endpoint = {
  base_url: string;
  model: string;
  api_key_env: string | null;
  /** A provider's own effort names (low, medium, high, and any others it lists). */
  reasoning_effort: string | null;
  provider: SearchProviderId | null;
};

/**
 * Which controls a provider supports (dom/adapters.py Capabilities; docs/reference/providers.md). `effort`: per_model offers the
 * reasoning effort for a model whose list entry says it reasons, with that entry's levels (a server whose list is
 * silent never gets it); fixed always offers `efforts`; unsupported never offers it. default_effort "none" means
 * thinking stays off when no effort is sent.
 */
export type Capabilities = {
  effort: "per_model" | "fixed" | "unsupported";
  efforts: string[];
  default_effort: string | null;
  listing: boolean;
};

export type ProviderView = Endpoint & {
  kind: "local" | "cloud";
  key_set: boolean;
  capabilities: Capabilities | null;
  data_retention: string | null;
  policy_url: string | null;
  policy_label: string | null;
};

export type SearchProviderInfo = {
  id: SearchProviderId;
  label: string;
  default_base_url: string;
  default_api_key_env: string;
  needs_model: boolean;
  needs_key: boolean;
  data_retention: string;
  policy_url: string | null;
  policy_label: string | null;
};

/** A saved `[providers.<name>]` table, or (saved: false) an address a role uses that isn't saved yet. */
export type ProviderSetup = {
  name: string;
  kind: ProviderKind;
  type: ProviderType;
  base_url: string;
  api_key_env: string | null;
  key_set: boolean;
  is_local: boolean;
  saved: boolean;
  listable: boolean;
  capabilities: Capabilities;
  /** A role's slot, or a studio backup chain's (voice, image, video). */
  uses: { role: SettingsRole | StudioChain; index: number }[];
};

export type ModelSettings = {
  revision: string;
  roles: Record<SettingsRole, { primary: ProviderView | null; fallbacks: ProviderView[] }>;
  providers: ProviderSetup[];
  provider_presets: { name: string; kind: ProviderKind; type: ProviderType; base_url: string; api_key_env: string | null; model: string | null; capabilities: Capabilities }[];
  /** The studio's cloud backups ([[studio.<chain>_fallbacks]]), in the order they're tried. */
  studio: Record<StudioChain, StudioFallback[]>;
  search_providers: SearchProviderInfo[];
  restart_required: boolean;
};

export type StudioChain = "voice" | "image" | "video";
export type StudioProvider = "openrouter_tts" | "gemini_tts" | "openrouter_image" | "openrouter_video";
/** One backup as POST /api/studio/save takes it (dom/web/studio_settings.py). */
export type StudioBackup = {
  provider: StudioProvider;
  model: string;
  api_key_env: string;
  paid: boolean;
  /** A voice backup's provider voice name; null uses the default. */
  voice: string | null;
  supports_reference: boolean;
  allow_without_reference: boolean;
  data_policy: DataPolicy;
};
export type StudioFallback = StudioBackup & { key_set: boolean };

/** POST /api/providers/models (dom/web/provider_settings.py): reasoning null means the provider doesn't say. */
export type ListedModel = { id: string; name: string; reasoning: boolean | null; efforts: string[]; default_effort?: string | null };
export type ModelList = { listable: boolean; models: ListedModel[]; fetched_at: number | null };

export type TestResult = { ok: boolean; latency_ms: number; reply: string | null; error: string | null; provider: string | null };

/** GET/POST /api/permissions (dom/web/model_settings.py). */
export type AccessLevel = "off" | "ask" | "allow";
export type AccessControl = {
  id: string;
  label: string;
  description: string;
  level: AccessLevel;
  levels: AccessLevel[];
  level_revision: string;
};
export type ActionControl = AccessControl & { area: "google" | "desktop" | "guests" };
/** available is false when nothing set up can serve a studio switch; needs says what to set up first. */
export type Permission = AccessControl & {
  enabled: boolean;
  available: boolean;
  needs: string | null;
};
/** GET/POST /api/assistant (dom/web/assistant_settings.py): assistant mode's schedule and each message's last outcome. */
export type AssistantMessage = {
  id: "morning" | "evening";
  time: string; // "HH:MM" in the owner's timezone, empty when that message is off
  last: { day: string; at: string; state: string; label: string } | null;
};
export type AssistantView = { revision: string; timezone: string; enabled: boolean; messages: AssistantMessage[] };
export type ProfileInterval = 1 | 7 | 14 | 30;
export type BoundedNumber = { value: number; min: number; max: number };
export type ReplyControls = {
  triage_confidence: BoundedNumber;
  bot_depth_limit: BoundedNumber;
  bot_reply_interval_seconds: BoundedNumber;
};
export type JobSpendLimit = number | "unlimited";
export type JobsLimits = {
  day_usd: JobSpendLimit;
  run_usd: JobSpendLimit;
  active_limit: JobSpendLimit;
  max_usd: number;
  max_active: number;
};
export type Permissions = {
  revision: string;
  items: Permission[];
  actions: ActionControl[];
  desktop_steps: BoundedNumber;
  profile_photo_every_days: ProfileInterval;
  reply_controls: ReplyControls;
  jobs_limits: JobsLimits;
  between_chats_pings: "off" | "shadow" | "on";
  between_chats_follow_ups: ShadowMode;
  between_chats_pass_on: ShadowMode;
};

/** GET/POST /api/studio/limits (dom/web/studio_settings.py): `[studio.limits]` and what is left in the owner's DM. */
export type StudioScope = "owner_dm" | "friend_dm" | "group";
export type StudioKind = "voice" | "video_note" | "photo" | "special";
/** A daily video or image limit wins when set; null uses the weekly one. */
export type StudioTier = {
  voice_daily: number;
  video_daily: number | null;
  video_weekly: number;
  image_daily: number | null;
  image_weekly: number;
  special_daily: number;
  gap_minutes: number;
  /** A gap of the kind's own; null uses `gap_minutes`. */
  voice_gap_minutes: number | null;
  video_gap_minutes: number | null;
  image_gap_minutes: number | null;
  special_gap_minutes: number | null;
};
export type StudioLimits = Record<StudioScope, StudioTier> & { daily: number };
/** Where one chat stands against the limits of its scope; GET /api/chats/{id}/media, and `owner` of the limits view. */
export type MediaStanding = {
  kinds: {
    kind: StudioKind;
    left: number;
    /** This chat's items of the kind inside its rolling window. */
    used: number;
    per: "day" | "week";
    on: boolean;
    next_at: string | null;
  }[];
  daily_left: number;
  /** A studio item for this chat is being made or sent now. */
  sending: boolean;
  /** When the gap between media ends, if it hasn't; like `now`, in Dom's time zone with its offset. */
  next_at: string | null;
  now: string;
};
/** How readily Dom adds media on his own (`studio.spontaneity`): it scales every per-chat limit and gap, inside the global daily total. */
export type Spontaneity = "rarely" | "sometimes" | "often";
export type StudioLimitsView = {
  revision: string;
  limits: StudioLimits;
  spontaneity: Spontaneity;
  proactive?: boolean;
  local_exempt_from_budget?: boolean;
  owner: MediaStanding;
};

/** GET /api/studio/event-days and POST /api/studio/event-days/cancel: days in Dom's life that raise his media limits. */
export type StudioEventDay = {
  id: number;
  /** A date in Dom's time zone. */
  day: string;
  title: string;
  multiplier: number;
  cancelled: boolean;
  /** Today, and not cancelled. */
  active: boolean;
};
export type StudioEventDays = { events: StudioEventDay[]; ceiling: number; per_week: number };

/** GET /api/memory, GET /api/memory/file and the memory writes (dom/web/api_memory.py). */
/** A row that is Dom's to hand out is named by an opaque public id (a kind letter and 15 hex characters), never a number: ids are strings, and lists are ordered by their dates. */
/** `revision` (on every proposal and fact): the version shown, sent back with a decision on it (dom/review.py). A decision on
 * a version that is no longer current decides nothing: the answer has `approval: "changed"` and the current data. */
export type MemoryImportCard = { id: string; service: string; facts: { id: string; text: string; revision: string }[] };
/** `file`: the note a memory edit changes (a soul edit has none), so several edits to one note show as one group. */
export type MemoryEdit = { id: string; kind: "soul_edit" | "memory_edit"; label: string; title: string; revision: string; file?: string; diff: DiffRow[] };
/** A row of a proposed change (dom/word_diff.py): a diff line as it is, or a removed and an added line that read as one
 * line edited, as runs of text kept ("="), dropped ("-") or written ("+"), in reading order. */
export type DiffRow = string | { words: ["=" | "-" | "+", string][] };
/** An imported routine proposed as a reminder (plain reminder to approve, or assistant work flagged as not schedulable yet). */
export type MemoryReminder = { id: string; kind: "reminder"; label: string; title: string; revision: string; text: string; can_approve: boolean; unavailable?: string; held?: string; can_make_job?: boolean };
/**
 * `organizing`: approved imported facts still waiting for Dom's downtime to organize them into the notes. Of those,
 * `organizing_full` wait for room in a full note (by note, until it changes) and `organizing_stuck` failed too often
 * and wait for POST /api/memory/organize-retry {} (Try again), which answers a MemoryWaiting with `message`.
 * `organizing_disputed` are the ones Dom said a note already holds when the line he named (`file` and `line`, either
 * may be empty) doesn't: each waits for POST /api/memory/organize-disputed { id, decision: "there" | "add" }, which
 * answers the same way (404 once it is decided).
 */
export type DisputedFact = { id: string; text: string; file: string; line: string };
export type MemoryWaiting = {
  imports: MemoryImportCard[];
  edits: MemoryEdit[];
  reminders?: MemoryReminder[];
  organizing: number;
  organizing_full: { file: string; count: number }[];
  organizing_stuck: number;
  organizing_disputed: DisputedFact[];
};
/**
 * POST /api/memory/import-preview { filename, data } files nothing and answers what POST /api/memory/import { service,
 * filename, data } would file; the import answers the same under `result`, with `message` and the fresh MemoryWaiting.
 * Skipped, by reason: already known, rejected by the owner in an earlier import, over the length limit, lines that
 * aren't "- fact" bullets, past the fact limit.
 */
export type ImportParsed = {
  facts: { text: string }[];
  duplicates: number;
  rejected: number;
  too_long: number;
  ignored: number;
  over_limit: number;
};
export type ImportLimits = { max_facts: number; max_fact_length: number; max_bytes: number };
export type MemoryIndex = MemoryWaiting & {
  /** `archive`: the journal archive and the former files, read-only and folded by default. */
  sections: { heading: string; archive: boolean; files: { path: string; label: string }[] }[];
  /** Every chat's name by ID, for the preview's source chips ({chat -100123} reads "from: Weekend crew"). */
  chat_names: Record<string, string>;
  services: { id: string; label: string }[];
  export_prompt: string;
  import_limits: ImportLimits;
  /** The most ids one POST /api/waiting/approve-all takes; a group's Approve all sends more as several requests. */
  approve_all_max: number;
  max_soul_request: number;
  max_soul_turns: number;
  max_soul_chat: number;
  doctor: MemoryHealth;
};
/** GET /api/memory/doctor (dom/memory_doctor.py, `MemoryDoctor.summary`): the Memory health line. `enabled` follows
 * "Let Dom edit his own memory"; `jev` is false when no decisions model is set up, so only the simple checks run.
 * `status` is how the last run ended: done, no-jev, partial (its decisions spent), held (the spend rules) or
 * unanswered (Jev down); the rest waits for the next run. `failed_at` and `failure` (a short reason) are set while the
 * latest run failed; it is tried again later. `full` lists the notes past 90% of their cap. `archives` lists each place,
 * project or goal note that moved older lines to its archive (its former file) to make room: how many and the last
 * day. `needs_look` lists the notes an interrupted move left for the owner's look: no more lines move from one until
 * he saves it (dom/home.py, `Home.needs_look`). Older servers send neither. */
export type MemoryHealth = {
  enabled: boolean;
  running: boolean;
  jev: boolean;
  last_run: string | null;
  failed_at: string | null;
  failure: string | null;
  status: "done" | "no-jev" | "partial" | "held" | "unanswered" | null;
  counts: { notes?: number; lines?: number; checked?: number; filed?: number; questions?: number; decisions?: number };
  fixes: number;
  fix_notes: number;
  questions: number;
  full: { file: string; used: number; limit: number }[];
  archives?: { file: string; archive: string; count: number; last: string }[];
  needs_look?: string[];
};
/** GET /api/search (dom/web/api_search.py): hits by kind; `full` is false for another chat's one-line preview. */
export type SearchData = {
  query: string;
  /** The mode the search ran in: a meaning search with no meaning index runs by words, with `meaning_off`. */
  mode?: "keyword" | "meaning" | "entity";
  meaning_off?: boolean;
  groups: { kind: string; label: string; hits: SearchHit[] }[];
};
/** One hit. A meaning search adds `score` (higher is closer) and `match`, a coarse "strong", "good" or "weak";
 * keyword hits and older servers send neither. */
export type SearchHit = {
  title: string;
  text: string;
  href: string;
  at: string;
  full: boolean;
  score?: number | null;
  match?: string | null;
};
/** `entities` names each `kind:key` the file's `{entities ...}` groups link ("person:7" → "Robin"); older servers omit it. */
export type MemoryFile = { file: string; label: string; readonly: boolean; limit: number | null; soft_limit?: number; content: string; version: string; entities?: Record<string, string> };
/** GET /api/memory/core: every core memory, with who pinned it ("owner" or "dom"), the day and Dom's reason. */
export type CoreMemory = { file: string; text: string; source: string; by: "owner" | "dom"; day: string; why: string; raw?: string };
export type CoreMemories = { cap: number; items: CoreMemory[] };

/** GET /api/chats and the chat writes (dom/web/api_chats.py). Every write answers { message, ...ChatsData }. */
export type ChatSlider = { name: string; value: number; custom: boolean };
/** GET /api/chats/{id}/messages: full text only in the owner's DM (`full`), one line per message elsewhere. */
export type ChatMessages = {
  chat_id: number;
  full: boolean;
  /** `at` is a short local time. The owner's DM (full) adds what its bubbles need, and on Dom's messages the turn
   *  that sent them (null when none was running). */
  messages: ({ id: number; who: string; mine: boolean; text: string; at: string } & Partial<{
    iso: string;
    origin: string | null;
    edited: boolean;
    media: TalkMessage["media"];
    turn: MessageTurn | null;
  }>)[];
  /** The cursor for the next older page (GET …/messages?before=…), null at the start of the chat. */
  next_before: number | null;
  has_more: boolean;
};
/** The turn behind one of Dom's messages: tokens over every call of the turn, its cost from the usage rows written
 *  while it ran (null when none was), and the attention lane it ran in (null before the turn log kept lanes). */
export type MessageTurn = {
  id: number;
  model: string;
  fallback: boolean;
  calls: number;
  input_tokens: number | null;
  cached_tokens: number | null;
  output_tokens: number | null;
  cost_usd: number | null;
  /** Part of the cost is a guess: a model with no known price counts at the dearest known rate. */
  cost_estimated: boolean;
  duration_ms: number;
  first_bubble_ms: number | null;
  lane: string | null;
};
/** GET /api/chats/unreachable: chats the current bot can no longer reach (E74). Their history is kept. */
export type UnreachableChat = {
  id: number;
  title: string;
  scope: "owner_dm" | "friend_dm" | "group";
  prior_status: string;
  reason: string | null;
  since: string;
  hidden: boolean;
};
export type Chat = {
  id: number;
  title: string;
  scope: "owner_dm" | "friend_dm" | "group";
  state: "online" | "asleep" | "offline";
  until: string;
  unread: number;
  preset: { name: string; title: string } | null;
  own_preset: string;
  task: { reason: string; until: string } | null;
  sliders: ChatSlider[];
  /** The chat's own follow-up switch: whether Dom may check back here on what people told him (POST /api/chats/check-back). */
  check_back: boolean;
};
export type ChatsData = {
  chats: Chat[];
  presets: { name: string; title: string; description: string }[];
  everywhere: string;
  pending: number;
  vibe: { mode: "auto" | "locked" | "none"; title: string; description: string; reason: string; source: string; since: string };
  stickers: string[];
  unreachable: UnreachableChat[];
};

/** GET /api/work/* and the Work writes (dom/web/api_work.py). Every write answers { ok, message, ...the tab's data }. */
// steps_budget: the step budget the task started with (null on tasks from before v0.8.3); extra_steps: steps added since;
// auto_extra_steps: those of them the task added by itself.
export type StepBudget = {
  steps_budget: number | null;
  extra_steps: number;
  auto_extra_steps?: number;
  total_steps_budget?: number | null;
};
export type InspectOutcome = "ok" | "changed" | "no_change" | "failed" | "blocked" | "waiting_owner" | "unknown";
export type InspectObservation = {
  attempt: number;
  seq: number;
  kind: string;
  phase: string;
  outcome: InspectOutcome;
  artifact_kind: string | null;
  reason: string | null;
  at: string;
  action_label: string;
  outcome_label: string;
  summary: string;
  reason_label: string | null;
};
export type TaskInspect = {
  revisions?: { number: number; attempt: number; at: string; applied_at?: string; state: string; delta: string }[];
  attempt: number;
  active_attempt?: number;
  is_active_attempt?: boolean;
  headline: string;
  summary: string;
  last_action: string | null;
  last_outcome: InspectOutcome | null;
  last_result: string | null;
  last_at: string | null;
  age_seconds: number | null;
  age_label: string | null;
  observations: InspectObservation[];
};
// guest_chat and guest_asker are set only on a task that a group or a friend asked for (after the owner's OK).
export type GuestOrigin = { guest_chat?: string; guest_asker?: string };
export type DeskTask = {
  id: string;
  status: string;
  attempt?: number;
  container?: string;
  steps: number;
  brief: string;
  error: string | null;
  created_at: string;
  started_at?: string | null;
  project?: string | null;
  is_build?: boolean;
  headless?: boolean;
  inspect?: TaskInspect;
} & StepBudget & GuestOrigin;
export type DeskContainer = {
  name: string;
  host: string;
  status: string;
  state: string;
  tone: "waiting" | "starting" | "running" | "refused" | "error" | "off";
  detail: string;
  selected: boolean;
  task: { id: string; status: string; attempt?: number; brief?: string } | null;
};
export type DeskHistory = {
  id: string;
  status: string;
  container: string;
  steps: number;
  attempt?: number;
  project?: string | null;
  is_build?: boolean;
  headless?: boolean;
  receipt_lines?: string[];
  final_checks?: string[];
  inspect?: TaskInspect;
  brief: string;
  result: string;
  error: string;
  finished: string;
  created_at: string;
  finished_at: string | null;
} & StepBudget & GuestOrigin;
/** A computer's cold start under way: the stage it is on and the whole seconds since the start was asked for. */
export type DeskStartup = { stage: string; label: string; elapsed_seconds: number };
export type DeskData = {
  linked?: string | null;
  focused_inspect?: TaskInspect | null;
  enabled: boolean;
  status: string;
  /** Null unless `status` is "starting" and Dom starts the computer himself (never for a remote one). */
  startup?: DeskStartup | null;
  container: string | null;
  on_this_machine: boolean;
  error: string | null;
  handoff_host: string | null;
  task: DeskTask | null;
  viewer: string;
  containers: DeskContainer[];
  hosts: { name: string; running: number; max_containers: number; memory_floor: string }[];
  history: DeskHistory[];
};
export type OwnTask = {
  id: string;
  goal: string;
  why: string;
  status: string;
  tools: string[];
  sites: string[];
  minutes: number;
  steps_budget: number;
  steps: number;
  announced: string;
  starts: string;
  finished: string;
  result: string;
  error: string;
  files: string[];
  announced_at: string;
  finished_at: string | null;
  /** A build night: its own/ project, the checks it must pass and, once checked, its receipt in Dom's code's words. */
  build: {
    project: string;
    checks: string;
    new: boolean;
    lines: string[];
    /** A finished piece: the checked commit as a download, and its README's opening (the project's own words). */
    piece: { archive: string; readme: string } | null;
  } | null;
};
export type Skill = { name: string; description: string; body: string; hash: string; retired: boolean };
export type OwnData = {
  linked?: string | null;
  enabled: boolean;
  active: boolean;
  delay_hours: number;
  guard: { ok: boolean; detail: string; at: string } | null;
  tasks: OwnTask[];
  skills: Skill[];
};
export type Reminder = {
  id: string;
  due: string;
  /** When it is due, in Dom's time zone, as ISO (older servers send only `due`). */
  due_at?: string;
  importance: string;
  repeat: string | null;
  status: string;
  undeliverable: boolean;
  text: string;
  created_at: string;
  /** A done or cancelled one-off whose time has passed: it comes back only with a new time. */
  needs_time: boolean;
};
/** `linked`: the public id of the row a ?task=, ?own=, ?id= or ?proposal= link named (even by its old number), when it exists. */
export type RemindersData = { timezone: string; now: string; linked?: string | null; reminders: Reminder[]; /** every reminder, listed or not */ total?: number };
/** One row of the Between chats log: something Dom noticed or did between his chats. `shadow`: only logged, never done. */
export type BetweenItem = {
  id: number;
  kind: "ask" | "follow_up" | "news";
  what: string;
  who: string;
  source: string;
  source_scope: "group" | "friend_dm" | "owner_dm";
  chat_id: number;
  source_msg_id: number | null;
  target: string;
  due: string | null;
  why: string;
  state: "open" | "acting" | "waiting" | "done" | "dropped" | "expired";
  state_label: string;
  drop_reason: string | null;
  shadow: boolean;
  at: string;
  updated_at: string;
  deliveries: {
    id: number;
    kind: string;
    status: string;
    drop_reason: string | null;
    at: string;
    to: string;
    unsent_at: string | null;
    may_unsend: boolean;
  }[];
};
export type BetweenRule = { id: number; text: string; source: "words" | "button" | "dashboard"; at: string };
/** A chat's own "may be passed on" switch: every approved chat but the owner's DM, whether or not the log shows it. */
export type BetweenChat = { chat_id: number; title: string; scope: "group" | "friend_dm"; pass_on: boolean };
/** One page of the log, newest first; `next_before` is the page's last row when older ones remain (null otherwise). */
export type BetweenPage = { items: BetweenItem[]; next_before: number | null };
/** Something Dom started on his own, and what you made of it: `not_this` keeps him off that topic in that chat. */
export type StartedMessage = {
  id: number;
  kind: "opener" | "checkin" | "follow_up";
  chat: string;
  text: string;
  at: string;
  verdict: "good" | "not_this" | null;
  /** What someone in the chat wrote to make him drop it; empty when you pressed the button. */
  asked: string;
};
/** A chat that told Dom to be quiet: he starts no conversation there until `until`, unless you lift it. */
export type OpenerPause = { chat_id: number; chat: string; until: string; asked: string };
export type BetweenChatsData = BetweenPage & {
  pings: "off" | "shadow" | "on";
  follow_ups: ShadowMode;
  /** Passing news between chats: shadow only logs what Dom would have put on a card for you. */
  pass_on: ShadowMode;
  rules: BetweenRule[];
  chats: BetweenChat[];
  started: StartedMessage[];
  quiet: OpenerPause[];
};
export type JobRunState =
  | "generating"
  | "deferred"
  | "delivering"
  | "sent"
  | "nothing"
  | "held"
  | "failed"
  | "uncertain"
  | "blocked"
  | "missed"
  | "off"
  | "preview";
export type JobRun = {
  id: number;
  slot: string;
  is_preview: boolean;
  state: JobRunState;
  detail: string;
  output: string | null;
  turn_id: number | null;
  cost_usd: number;
  started_at: string;
  finished_at: string | null;
  time: string;
  retry_at: string | null;
};
export type ScheduledJob = {
  id: string;
  title: string;
  instruction: string;
  queries: string[];
  days: number;
  at: string;
  status: "active" | "paused";
  paused_reason: "" | "owner" | "failures" | "setup";
  failures: number;
  source: string;
  /** Where the job's words came from when they were outside content: Dom read it, an imported task or a held reminder ("" if not). */
  outside_content: "" | "read" | "imported" | "held";
  created_at: string;
  updated_at: string;
  in_sleep: boolean;
  next_run: string | null;
  next_run_iso: string | null;
  waits_for_tomorrow: boolean;
  today_slot_done: boolean;
  today_slot_state: string | null;
  avg_cost: number | null;
  last_run: JobRun | null;
};
export type JobsData = {
  enabled: boolean;
  timezone: string;
  now_local_time: string;
  now_weekday: number;
  setup: { jev: boolean; search: boolean };
  sleep: { start: string; end: string };
  budget: {
    day_usd: JobSpendLimit;
    run_usd: JobSpendLimit;
    active_limit: JobSpendLimit;
    active_count: number;
    spent_today: number;
  };
  jobs: ScheduledJob[];
  linked?: string | null;
};
export type JobRunsData = { job_id: string; runs: JobRun[] };
export type JobPreviewAnswer = JobsData & {
  ok: boolean;
  state: JobRunState | "busy";
  text: string | null;
  cost: number;
  detail: string;
};
export type Brief = { filename: string; title: string; markdown: string; blocks: { kind: "heading" | "code" | "ul" | "ol" | "p"; lines: string[]; language: string }[] };
export type BriefsData = { briefs: Brief[] };

/** GET /api/waiting and its writes (dom/web/api_waiting.py). Every write answers { ok, message, ...WaitingData }. */
export type Trial = { label: string; elapsed_ms: number; failed: boolean; detail: string };
export type WaitingCard =
  | { type: "import"; id: string; service: string; facts: { id: string; text: string; revision: string }[] }
  | ({ type: "proposal"; id: string; kind: string; label: string; title: string; revision: string } & {
      /** The note a memory edit or fact changes, as a path (private/NOTES.md). */
      file?: string;
      diff?: DiffRow[];
      description?: string;
      text?: string;
      network?: boolean;
      storage?: boolean;
      test_run?: Trial | null;
      review?: string;
      old?: string;
      new?: string;
      address_name?: string;
      places?: string[];
      macs?: string[];
      reason?: string;
      leak_score?: number | null;
      /** An opener Dom asks about (`cross_chat`, Ask first): what its leak check was when it was written. */
      opener?: { leak: string; leak_status?: "scored" | "local" | "off" | "unchecked" };
      can_approve?: boolean;
      unavailable?: string;
      held?: string;
      can_make_job?: boolean;
      /** Scheduled job proposal fields (`job`). */
      instruction?: string;
      queries?: string[];
      days?: number;
      at?: string;
      schedule?: string;
      jobs_enabled?: boolean;
      in_sleep_hours?: boolean;
      estimated_cost?: number | null;
      preview?: { state: string; text: string | null; cost: number; detail: string; at?: string } | null;
      /** Activity sharing's cards (activity_draft, activity_level): the entry, its family and rev, the chat. */
      family?: string;
      entry_id?: number;
      rev?: number;
      new_family?: boolean;
      chat_id?: number;
    });
export type DesktopAction =
  | "visit_site"
  | "fill_login"
  | "download"
  | "upload"
  | "background_work"
  | "calendar_create"
  | "calendar_add"
  | "calendar_move"
  | "calendar_delete"
  | "gmail_draft"
  | "doc_create"
  | "doc_append"
  | "sheet_create"
  | "sheet_append"
  | "sheet_update"
  | "guest_desktop"
  | "build_night"
  | "type_secret";
export type PermissionPolicy = "ask" | "allow" | "never";
export type SavedLogin = {
  id: number;
  site: string;
  label: string;
  username_hint: string;
  has_username: boolean;
  has_password: boolean;
  match_subdomains: boolean;
  created_at: string;
  updated_at: string;
};
export type OwnerSecret = { key: string; label: string; created_at: string; updated_at: string };
export type DesktopActionItem = {
  id: DesktopAction;
  label: string;
  description: string;
  site_scoped: boolean;
  asks_every_time: boolean;
  policy: PermissionPolicy;
  site_allow_count: number;
};
export type SiteRule = { site: string; action: "visit_site" | "fill_login" | "download" | "upload"; policy: PermissionPolicy; updated_at: string };
export type PendingPermission = {
  id: number;
  revision?: string;
  action: DesktopAction;
  action_label: string;
  google: boolean;
  site: string;
  detail: string;
  created_at: string;
  can_allow_always?: boolean;
  // A guest desktop request that may be allowed for a timed session; an owner-started run may not.
  can_allow_session?: boolean;
  session_hours?: number; // how long the screenshot window of that button lasts
  dashboard_only?: boolean;
  /** The guests a calendar change emails: decision "invites" allows it once and allows invites to them from now on. */
  invitees?: string[];
  task?: { id: string; attempt: number; status: string; brief: string };
};
export type ActiveBuildSummary = {
  id: string;
  attempt: number;
  status: string;
  brief: string;
  project: string | null;
  container: string;
  headline: string;
  last_at: string | null;
};
/** The button that answers a guest card with decision "invites". */
export function invitesLabel(count: number): string {
  return count === 1 ? "Always allow invites to this address" : `Always allow invites to these ${count} addresses`;
}
export type PermissionHistoryRow = {
  id: number;
  action: DesktopAction;
  action_label: string;
  google: boolean;
  site: string;
  detail: string;
  status: string;
  decided_via: string;
  created_at: string;
  decided_at: string | null;
};
export type PendingSecretRequest = {
  id: string;
  label: string;
  reason: string;
  target: "secret" | "env" | "login";
  target_key: string;
  created_at: string;
  expires_at: string;
};
export type SecretRequestLookup = PendingSecretRequest & { overwrites_existing: boolean };
/**
 * A lasting "yes" narrower than a whole kind (stage 5 safety §4.3): GET /api/access/allowances lists them newest first
 * (same-origin only); POST /api/access/allowances/remove { id } takes one back and answers with the list. Cards and
 * plugin approvals make them; no route adds one.
 */
export type Allowance = {
  id: number;
  kind: "calendar_invite" | "plugin_secret" | "site_secret";
  label: string;
  /** A secret's name for the secret kinds; empty for an invite. */
  subject: string;
  /** The email address, plugin or site it covers. */
  target: string;
  made_via: "card" | "dashboard" | "approval";
  created_at: string;
};
export type AllowancesData = { allowances: Allowance[] };
export type AccessData = {
  key_status: { configured: boolean; key_id: string | null; previous_present: boolean; total_entries: number; error: string };
  logins: SavedLogin[];
  owner_secrets: OwnerSecret[];
  actions: DesktopActionItem[];
  policies: Record<DesktopAction, PermissionPolicy>;
  site_rules: SiteRule[];
  pending_permissions: PendingPermission[];
  history: PermissionHistoryRow[];
  pending_secret_requests: PendingSecretRequest[];
};

/**
 * POST /api/waiting/approve-all { ids: string[1..approve_all_max], kind?, source? } approves the listed pending proposals whose kind
 * is in WaitingData.approve_all_kinds, oldest first, each through its own decision (a memory edit rebases onto the note
 * as it is). Send the ids the page is showing: anything newer is left alone. The answer is { ok, message, approved,
 * failed, skipped, ...WaitingData }: `ok` means none failed; `failed` ({ id, message }) are still pending and
 * `skipped` ({ id, reason: "already handled" | "needs its own approval" | "decided in the import review" }) were not touched.
 */
export type ApproveAllResult = {
  approved: string[];
  failed: { id: string; message: string }[];
  /** `changed`: not the version the page showed (or sent without its revision), so never approved: review it again. */
  skipped: { id: string; reason: string; changed?: boolean }[];
};
/** A message Dom drafted for another chat that goes out by itself at its time: POST /api/waiting/cancel-send { id } stops it. */
export type PendingSend = {
  id: number;
  proposal_id: string;
  title: string;
  text: string;
  reason: string;
  kind: "message" | "voice note" | "video note";
  /** null until the preview has reached the owner's DM: the undo window starts then. */
  seconds_left: number | null;
};
export type WaitingData = {
  decisions: number;
  automatic_sends: number;
  as_of: string;
  linked?: string | null;
  count: number;
  kind: string;
  source: string;
  kinds: string[];
  /** The proposal kinds POST /api/waiting/approve-all accepts (memory_edit, memory_fact). */
  approve_all_kinds?: string[];
  /** The most ids one approve-all request takes (200): the page sends more as several, oldest first. */
  approve_all_max?: number;
  jobs_enabled?: boolean;
  sleep_hours?: { start: string; end: string };
  timezone?: string;
  sources: string[];
  source_labels?: Record<string, string>; // each source in words, for the filter
  chats: { id: number; label: string; title: string; detail: string; first: string }[];
  sending: PendingSend[];
  cards: WaitingCard[];
  desktop_permissions?: PendingPermission[];
  active_builds?: ActiveBuildSummary[];
  secret_requests?: PendingSecretRequest[];
  settled: { id: string; label: string; status: string; outcome: string; title: string; created_at: string }[];
  notices: { network: string; storage: string };
};

/** GET /api/system/* and the plugin writes (dom/web/api_system.py). */
export type PluginRow = {
  name: string; status: string; ended: "rejected" | "retired" | null; hash: string; available: boolean; network: boolean; storage: boolean; test_run: Trial | null;
  page: boolean; // it has a page offered in the owner's DM
  group_page: boolean; // opens through a live group share
  uploads: number; // bytes of viewers' uploads to its page, in every chat
};
export type PluginShare = { id: string; plugin: string; chat: string; scope: string; expires_at: string };
export type PluginsData = {
  plugins: PluginRow[];
  pages_on: boolean; // plugin pages are served ([plugins.pages])
  shares: PluginShare[]; // pages shared into chats that still open
  panels: { plugin: string; id: string; title: string }[];
  notices: { network: string; storage: string };
};
export type PluginReview = {
  name: string;
  description: string;
  status: string;
  hash: string;
  network: boolean;
  storage: boolean;
  secrets: { name: string; set: boolean; short: boolean; allowed: boolean }[]; // allowed: false = saved again after a delete, waiting for Allow
  secret_network: string | null;
  surfaces_changed: boolean;
  reviewed: boolean;
  test_run: Trial | null;
  tools: { name: string; scopes: string[] }[];
  commands: { name: string; description: string; scopes: string[] }[];
  panels: { id: string; title: string }[];
  documents: { path: string; removed: boolean; text: string; changes: string[] }[];
  notices: { network: string; storage: string };
  /** The build that made this version (dom/web/api_system.py _build), or null for a plugin that was not built. */
  build: PluginBuild | null;
  update_note: string | null; // set for an update: the approved version it replaces is off while it waits
  /** A network plugin's live checks (dom/web/api_system.py _live): Approve waits for one that passed. Null offline. */
  live: { tries: number; left: number; passed: boolean; result: Trial | null } | null;
  /** The page it declares (spec §7), with the widths Dom's page check took screenshots at. Null without one. */
  page: PluginPage | null;
};
export type PluginPage = { title: string; scopes: string[]; send: boolean; uploads: boolean; shots: number[] };
export type PluginBuild = {
  task: string;
  project: string;
  commit: string;
  lines: string[];
  files_path: string | null;
  tests: { path: string; text: string }[];
};
export type PanelResult = {
  plugin: string;
  id: string;
  error: string | null;
  title: string;
  paragraphs: string[];
  pairs: string[][];
  columns: string[];
  rows: string[][];
};
export type Breakdown = { name: string; calls: number; spend: number; estimated: boolean }[];
export type UsageTokens = { calls: number; spend: number; estimated: boolean; input_tokens: number; output_tokens: number };
/** One kind's share of a day's bar, with what a tap on it shows. */
export type UsagePart = UsageTokens & { kind: string; y: number; height: number; models: (UsageTokens & { model: string })[] };
export type UsageData = {
  spent: number;
  estimated: boolean;
  cap: number;
  ratio: number;
  tone: "arc" | "amber" | "signal";
  kinds: Record<string, string>;
  fallbacks: number;
  today_kinds: Breakdown;
  today_models: Breakdown;
  month_kinds: Breakdown;
  month_models: Breakdown;
  bars: { date: string; spent: number; estimated: boolean; fallbacks: number; parts: UsagePart[] }[];
};
export type ModelCall = {
  kind: string;
  model: string;
  host: string | null;
  fallback: boolean | null;
  duration_ms: number;
  status: string | number | null;
  input_tokens: number | null;
  output_tokens: number | null;
  cached_tokens: number | null;
  gap_ms: number | null;
  between_tokens: number | null;
  system_hash: string | null;
  tools_hash: string | null;
  user_hash: string | null;
  user_prefix_hash: string | null;
};
export type Turn = {
  id: number;
  chat_id: string;
  /** Whether the debug tracer has this turn's full trace (traces are kept for `tracer.retention_days`). */
  has_trace: boolean;
  at: string;
  time: string;
  full_time: string;
  title: string;
  outcome: string;
  first_bubble_ms: number | null;
  last_bubble_ms: number | null;
  duration_ms: number;
  model: string;
  fallback: boolean;
  calls: number;
  steps: string[];
  /** Telegram refused a reaction on this turn, with its reasons (one per refused reaction). */
  reaction_rejected: boolean;
  reaction_reasons: string[];
  /** The compose lane the turn ran in, and how long it waited for its token; null when it never reached the attention loop. */
  lane: "main" | "fast" | null;
  queue_wait_ms: number | null;
  visits: { reason: string; behind: string; capped: string }[];
  timing: { label: string; ms: number }[];
  segments: { stage: string; label: string; x: number; ms: number }[];
  bar_ms: number;
  model_calls: ModelCall[];
};
export type TurnsData = {
  chat: string;
  stages: Record<string, string>;
  visible_stages: string[];
  choices: { id: string; title: string }[];
  visits: { title: string; duration_ms: number; depth: number; left: number; width: number; time: string }[];
  cache: { gap: string; returns: number; hit: number | null; between: number | null }[];
  cross_chat: { kind: string; source: string; target: string; status: string; drop_reason: string | null; created_at: string; queued_at: string | null; sending_at: string | null; updated_at: string; text: string }[];
  turns: Turn[];
  /** Reactions Telegram refused over the last `days` days, and the newest reasons. */
  reactions: { days: number; rejected: number; latest: { at: string; chat_id: string; reason: string }[] };
};

/** GET /api/system/context (dom/context_view.py): each scope's capability sheet and each chat's real context. */
export type CachePoint = {
  at: string;
  input_tokens: number | null;
  cached_tokens: number | null;
  cached_percent: number | null;
  system_hash: string | null;
  tools_hash: string | null;
  /** The system message or the tools differ from the turn before: the provider had to read the prompt again from there. */
  system_moved: boolean;
  tools_moved: boolean;
};
export type ChatContext = {
  chat_id: string;
  title: string;
  scope: "owner_dm" | "friend_dm" | "group";
  /** The chat's window, or for a forum chat one per topic (`thread_id`, named by `label`; the chat's own is "General"). */
  windows: {
    thread_id: number | null;
    label: string | null;
    messages: number;
    events: number;
    first_at: string | null;
    last_at: string | null;
    tokens: number;
    next_tokens?: number;
    trim_blocked?: boolean;
    fixed_tokens: number;
    trims: number;
    percent: number | null;
  }[];
  prefix: { chars: number; hash: string; matches_last_turn: boolean; parts: { name: string; chars: number }[] };
  notes: { captured_at: string | null; files: { name: string; chars: number }[] };
  cache: { turns: number; system_moves: number; tools_moves: number; moved_turns: number; cached_percent: number | null; series: CachePoint[] };
  /** A turned-on chat's <active_context> block for its next turn (PAC §12), in the per-turn tail, never the prefix. */
  active_context?: { text: string; chars: number } | null;
};
export type ContextData = {
  budget: { budget_tokens: number; keep_tokens: number; max_messages: number };
  capabilities: { scope: ChatContext["scope"]; label: string; text: string; chars: number }[];
  chats: ChatContext[];
};

/** GET /api/health (dom/web/api_system.py): `boot` is new in every process, so a restarted Dom answers with another. */
export type Health = { ok: boolean; boot: string; version: string };
/** POST /api/system/restart: refused with 409 and the reason while a desktop task or a card would be lost. */
export type RestartResult = { ok: boolean; message: string; boot: string };

/** GET /api/spend and POST /api/spend/caps (dom/web/spend_settings.py). A null cap means none is set. */
export type SpendArea = "chat" | "media" | "search" | "desktop" | "memory";
export type Money = { spent: number; estimated: boolean; cap: number | null; left: number | null };
export type SpendView = {
  revision: string;
  timezone: string;
  today: Money;
  month: Money;
  month_label: string;
  month_ends: string;
  cap_owner_dm: boolean;
  areas: (Money & { area: SpendArea; label: string; help: string })[];
  daily: { date: string; spent: number; estimated: boolean; areas: Record<SpendArea, number> }[];
  help: Record<"daily_spend_cap_usd" | "monthly_spend_cap_usd" | "cap_owner_dm" | "area_caps", string>;
  one_off_room: number | null;
};

/** GET/POST /api/leak-scan (dom/web/spend_settings.py). `custom`: a legacy threshold between the levels. */
export type LeakLevelId = "strict" | "standard" | "relaxed" | "off";
export type LeakScanView = {
  revision: string;
  level: LeakLevelId | "custom";
  cutoff: number | null;
  levels: { id: LeakLevelId; label: string; help: string; cutoff: number | null }[];
  available: boolean;
  help: string;
};

/** GET /api/services and POST /api/services/save|test (dom/web/services_settings.py). A secret field never carries
 * its value: only `is_set`. */
export type ServiceState = "ok" | "missing" | "error" | "off";
export type ServiceField = {
  name: string;
  label: string;
  kind: "text" | "url" | "secret" | "bool" | "int";
  value: string | number | boolean | null;
  is_set: boolean | null;
  editable: boolean;
  help: string;
  min: number | null;
  max: number | null;
};
/** Why the studio last refused a request, in allowlisted words only (dom/studio/client.py). */
export type StudioRefusal = {
  reason: "low_memory" | "worker_failed" | "busy" | "unavailable" | "timeout" | "token" | "not_allowed" | "invalid_request" | "other";
  request: "health" | "portrait" | "voice" | "photo" | "video_note" | "special";
  at: string;
};
export type StudioDiagnostics = {
  version: string | null;
  version_state: "reported" | "unreported" | "waiting" | "away" | "not_running";
  last_refusal: StudioRefusal | null;
};
export type Service = {
  configured: boolean | null;
  connected: boolean | null;
  permitted: boolean | null;
  working: boolean | null;
  pending_restart: boolean | null;
  /** The local studio's only, once it is switched on and set up. */
  diagnostics: StudioDiagnostics | null;
  id: string;
  label: string;
  state: ServiceState;
  detail: string;
  help: string;
  fields: ServiceField[];
  links: { label: string; kind: "telegram" | "command"; text: string }[];
  permissions: { id: string; label: string; detail: string }[];
  children: Service[];
  can_test: boolean;
  restart_required: boolean;
};
export type ServicesView = { revision: string; services: Service[]; notices: { id: string; glyph: "info"; text: string }[] };
export type ServiceTestResult = { ok: boolean; detail: string; latency_ms: number; version: string | null };

/** GET /api/integrations/google and its writes (dom/web/api_google.py). The client id and secret are only ever set or
 * not set; the tokens never leave Dom. */
export type GoogleSwitch = {
  id: "calendar_read" | "calendar_write" | "gmail_read" | "gmail_drafts" | "drive_files" | "contacts_read" | "tasks_read" | "calendar_list";
  label: string;
  on: boolean;
  granted: boolean;
  /** A scope Google is asked for only when its switch is wanted: when not granted, "Reconnect to allow" asks for just that. */
  extra: boolean;
};
export type GoogleView = {
  client_id_set: boolean;
  client_secret_set: boolean;
  redirect_uri: string | null;
  status: "disconnected" | "connected" | "needs_reconnect";
  connected_at: string | null;
  last_error: string;
  /** Whether Google granted `calendar.app.created`: without it Dom cannot keep calendars of his own. */
  own_calendars_granted: boolean;
  calendars: { id: string; name: string }[];
  switches: GoogleSwitch[];
  /** Whether GOOGLE_PICKER_API_KEY and GOOGLE_PROJECT_NUMBER are set, so the file picker page can open. */
  picker_ready: boolean;
  picker_path: string;
};
/** GET and POST /api/integrations/google/shared-calendars: the calendars that can show on the Today page. `id` is an opaque
 * key, not Google's id; `max` is the most that can be chosen. POST takes { ids } and answers the same. */
export type GoogleSharedCalendars = { calendars: { id: string; name: string; selected: boolean }[]; more: boolean; max: number };
/** GET /api/integrations/google/files: Dom's folder and the files he may see, names only. */
export type GoogleFiles = { folder: { name: string; url: string } | null; files: { name: string; kind: string }[]; more: boolean };
/** GET and POST /api/integrations/google/booking (dom/web/api_google.py, dom/booking.py): when the owner is willing to meet friends. */
export type BookingWindow = { days: ("mon" | "tue" | "wed" | "thu" | "fri" | "sat" | "sun")[]; start: string; end: string };
export type BookingView = {
  windows: BookingWindow[];
  notice_hours: number;
  ahead_days: number;
  invite_friends: boolean;
  /** The owner's timezone, which the windows are in. */
  zone: string;
  /** The calendar bookings go to, and whether Dom has made it. */
  calendar: string;
  calendar_made: boolean;
  /** Calendar read and Dom's own calendars are both on. */
  ready: boolean;
};
/** GET /api/integrations/google/calendars: Dom's calendars as Google shows them now. `upcoming` is null when Google could not say. */
export type GoogleCalendar = { id: string; name: string; color: string; upcoming: number | null; more: boolean };

/** GET /api/goals and its writes (dom/web/api_goals.py). Every write answers { ok, message, ...GoalsData }. */
export type GoalStatus = "active" | "paused" | "done" | "dropped";
export type Goal = {
  id: string;
  text: string;
  category: string;
  target_date: string | null;
  check_in_rhythm: string;
  status: GoalStatus;
  progress_note: string;
  last_checkin_at: string | null;
  created_at: string;
  updated_at: string;
  closed_at: string | null;
};
export type GoalsData = { goals: Goal[]; categories: string[]; rhythms: string[]; statuses: GoalStatus[] };

/** GET /api/noticings and its writes (dom/web/api_noticings.py), and Home's `for_you`. */
export type Noticing = {
  id: string;
  revision?: string;
  day: string;
  kind: "deadline" | "help" | "followup" | "idea";
  title: string;
  body: string;
  action_kind: string;
  source_label: string;
  status: "pending" | "accepted" | "dismissed";
  outcome: string;
  created_at: string;
};
export type NoticingsData = { noticings: Noticing[]; pending_count: number; kinds: string[]; statuses: string[] };
export type ForYou = { count: number; items: { id: string; kind: string; title: string; revision?: string; body: string; source_label: string; created_at: string }[] };

/** GET /api/media/files, /api/media/usage and /api/media/inputs (dom/web/api_media.py). */
export type MediaFile = {
  chat_id: number;
  chat: string;
  msg_id: number;
  kind: "photo" | "voice" | "video_note" | string;
  special: boolean;
  text: string;
  at: string;
  bytes: number | null;
  stored: boolean;
  url: string;
  still_url: string | null;
  /** Where it came from, from its linked usage rows; null for media made before 0.8.4. */
  made: MediaMade | null;
};
/** One generation: the cost adds up every linked call, so a cost reported late appears (`pending` until then). */
export type MediaPart = {
  source: "local" | "cloud";
  model: string;
  host: string | null;
  cost: number;
  pending: boolean;
  /** Every call behind it was the local studio, so it cost nothing. */
  free: boolean;
  redo: { cost: number; pending: boolean; free: boolean; kept: "first" | "second" } | null;
};
export type MediaMade = MediaPart & {
  outfit: string | null;
  preset: string | null;
  seconds: number | null;
  duration: number | null;
  voice: MediaPart | null;
  still: MediaPart | null;
};
export type MediaFiles = { files: MediaFile[]; next: string | null };
export type MediaUsage = { files: number; bytes: number; cap_bytes: number };
export type MediaInputs = {
  providers: { model: string; accepts: string[]; source: "config" | "list" | "probe" | "unknown" }[];
  route_accepts: string[];
};
export type SttView = {
  revision: string;
  base_url: string;
  model: string;
  api_key_env: string;
  key_set: boolean;
  language: string;
};

/** GET /api/memory/index/estimate and /progress, POST …/confirm and …/cancel (dom/web/api_memory.py). */
export type IndexEstimate = { items: number; rough_seconds: number; model: string; staged: boolean; rebuild: boolean; revision: string };
export type IndexProgress = { done: number; left: number; model: string; state: string; last_error: string; stale: boolean };

/** GET /api/world and the writes under /api/world (dom/web/api_world.py). The sheet itself saves through /api/memory/save. */
export type WorldPlace = { slug: string; name: string; note: string; photo: boolean };
export type WorldData = {
  sheet: { file: string; limit: number | null; content: string; version: string; entities: Record<string, string> };
  last_change: { day: string; reason: string } | null;
  interval_days: number;
  places: WorldPlace[];
  max_photo_mb: number;
};

/** One message in the owner DM, as the Talk page shows it. */
export type TalkMessage = {
  artifact?: import("./components/artifacts/artifacts").Card | null;
  id: number;
  msg_id: number | null;
  /** "event": a note in the chat's history that Dom reads (another chat's only; the owner's own notes among them). */
  kind?: "message" | "event";
  mine: boolean;
  who: string;
  text: string;
  at: string;
  /** "dashboard" when the owner wrote it on the Talk page. */
  origin: string | null;
  edited: boolean;
  /** `emoji` is a sticker's; `description` what Dom knows of the media (a sticker's from his sets, a GIF's search). */
  media: { kind: string; url: string | null; description: string | null; emoji?: string | null } | null;
  /** The owner's DM only, on Dom's messages: the turn that sent it (null when none was running). */
  turn?: MessageTurn | null;
};

/** GET /api/chats/list: the chat switcher. The owner's DM first, then the most recent; each with its last line (one
 *  line, privacy-filtered as the conversation shows it) and unread count. `more` counts what lives on All chats. */
export type ChatListItem = {
  id: number;
  title: string;
  scope: "owner_dm" | "friend_dm" | "group";
  state: "online" | "asleep" | "offline";
  until: string;
  unread: number;
  typing: boolean;
  last: { who: string; text: string; at: string } | null;
};
type Today = Extract<HomeData, { setup: false }>;
export type ChatSummary = Pick<Today, "dm_activity" | "dm_presence" | "desktop" | "waiting"> & {
  vibe: Pick<Today["vibe"], "mode" | "title">;
};
export type ChatList = { summary?: ChatSummary | null; chats: ChatListItem[]; more: { unreachable: number; hidden: number } };

/** One stored trace part (a turn, the work after it, or background work), as listed beside the messages. */
export type TraceSummary = { id: number; turn_id: number | null; kind: string; label: string; at: string; outcome: string; size: number };

/** A chat the Talk page can open: the owner's DM first, then every approved chat. */
export type TalkChat = { id: number; title: string; scope: string };

/** A side thread (docs/superpowers/specs/2026-12-08-side-threads.md): a short conversation off one message of a chat.
 *  In another chat than the DM its title and summary are one line, as its messages are. */
export type SideThread = {
  /** null: about to start from `anchor_msg_id`, made by the first message sent. */
  id: number | null;
  title: string;
  /** Dom's latest line on where it stands, which the main chat's turns read. */
  summary: string | null;
  anchor_msg_id: number | null;
  messages: number;
  last_at: string | null;
  kind: "replies" | "topic";
};

export type TalkData = {
  chat_id: number;
  /** The owner's DM, in full; any other chat is one line per message, with who wrote it. */
  full: boolean;
  /** On the first page only. */
  chats?: TalkChat[];
  messages: TalkMessage[];
  has_more: boolean;
  typing: boolean;
  traced: boolean;
  turns?: TraceSummary[];
  /** The main chat's side threads, for the chips under their anchors (not on a thread's own page). */
  side_threads?: SideThread[];
  /** A thread's own page: the thread, with the message it started from. */
  thread?: SideThread & { anchor: TalkMessage | null };
};

/** One event in a trace (dom/tracer.py); fields beyond these depend on `type`. */
export type TraceEvent = { type: string; at: string; t_ms: number; [field: string]: unknown };

export type TracePart = {
  version: number;
  turn_id: number | null;
  chat_id: string;
  scope: string;
  kind: "turn" | "after" | "background";
  label: string;
  started_at: string;
  ended_at: string;
  duration_ms: number;
  outcome: string;
  model: string;
  fallback: boolean;
  steps: string[];
  visits: { reason: string; duration_ms: number; behind: string | null; capped: string | null; depth: number }[];
  timings: { what: string; ms: number | null }[];
  first_bubble_ms: number | null;
  last_bubble_ms: number | null;
  events: TraceEvent[];
  dropped_events: number;
  redactions: number;
  media_stripped: number;
  truncated: boolean;
};

/** GET /api/memory/activities and every write under it (dom/web/api_activities.py): the whole page model. */
export type PacLevel = "general" | "nothing" | "specific";
export type PacCell = { level: PacLevel | null; origin: string | null; event_id: number | null };
export type ShadowMode = "off" | "shadow" | "on";
export type PacEntry = {
  id: number;
  predicate: string;
  rev: number;
  origin: string;
  sentence: string;
  uses: number;
  last_used: string | null;
  rarely_used: boolean;
  slot: "part" | "until" | null;
};
export type PacFamily = {
  family: string;
  general: { id: number; predicate: string; rev: number; slot: "part" | "until" | null; sentence: string };
  lifetime_minutes: number;
  entries: PacEntry[];
  count: number;
  max: number;
};
export type PacHears = { position: "activity" | "availability"; text: string; pending: boolean; visible_at?: string | null; event_id?: number | null };
export type PacChat = {
  chat_id: number;
  title: string;
  class: "groups" | "friends";
  on: boolean;
  on_at: string | null;
  own_levels: number;
  members: number | null;
  hears: PacHears[];
};
export type PacSettings = {
  revision: string;
  mode: ShadowMode;
  covers: boolean;
  hold_seconds: number;
  notify: "silent" | "sound";
  jev_model: string;
  leak_guard_on: boolean;
};
export type ActivitiesData = {
  state: {
    paused: boolean;
    degraded: boolean;
    degraded_reason: string | null;
    canary: { at: string; missed: string[]; reached: number; reason: string } | null;
    dropped: { at: string; events: number[] } | null;
  };
  now: {
    pick: {
      entry_id: number | null;
      cover: string | null;
      until: string | null;
      sentence: string;
      family: string | null;
      event_id: number | null;
      source_msg: number | null;
      source_at: string;
    } | null;
    typed: { position: "availability"; sentence: string; until: string | null; event_id: number | null }[];
    directives: { kind: "media" | "pace" | "tone"; value: string; target: string; until: string | null; sentence: string | null; skipped: string[]; event_id: number | null }[];
  };
  waiting: {
    drafts: { proposal_id: string; entry_id: number; rev: number; predicate: string; family: string; new_family: boolean; created: string }[];
    cards: { proposal_id: string; entry_id: number; chat_id: number; title: string; predicate: string | null; now_hears: string | null }[];
  };
  chats: PacChat[];
  families: PacFamily[];
  levels: {
    columns: { key: string; title: string }[];
    rows: { family: string; general: string; cells: Record<string, PacCell>; entries: { id: number; predicate: string; cells: Record<string, PacCell> }[] }[];
  };
  noticed: { entry_id: number; chat_id: number; days: string[]; proposal_id: string | null; snoozed_until: string | null; retired: boolean; predicate: string | null; title: string; snapshot: { rev: number | null; family_event: number | null; entry_event: number | null; on: boolean } }[];
  covers: { code: string; sentence: string; last_used: string | null }[];
  archive: { id: number; predicate: string; status: "rejected" | "expired" | "archived"; family: string; at: string; rev: number }[];
  history: { id: number; at: string; words: string; action: string }[];
  health: { counts: Record<string, number>; caps: Record<string, number>; shadow: Record<string, number> };
  limits: { families: number; specifics: number };
  has_history: boolean;
  settings: PacSettings;
  summary: string[];
};

/** GET /api/memory/carried (dom/active_context/history.py as_json): one page of statuses, newest first. */
export type CarriedHeard = {
  id: number;
  chat_id: number;
  title: string;
  rendering: "specific" | "general" | "cover" | "typed";
  sentence: string;
  from: string;
  until: string | null;
  ended: string | null;
  ended_words: string;
  withdrawn_how: string | null;
  withdrawn_via: string | null;
  event_id: number | null;
  replies: { searchable?: number; hidden?: number };
  gated: boolean;
};
export type CarriedStatus = {
  id: number;
  position: "activity" | "availability";
  specific: string | null;
  general: string | null;
  cover: string | null;
  state: { state: string; t: string | null } | null;
  source_msg: number | null;
  started: string;
  ended_at: string | null;
  ended: "expired" | "replaced" | "done" | "stopped" | "withdrawn" | null;
  ended_words: string;
  live: boolean;
  heard: CarriedHeard[];
  started_local: string;
};
export type CarriedData = {
  statuses: CarriedStatus[];
  chats: { chat_id: number; title: string }[];
  next: number | null;
  mode: ShadowMode;
  tz: string;
};

/** The setup wizard's steps (dom/onboarding/web.py). A secret field is write-only: nothing here carries its value. */
export type WizardField = {
  name: string;
  label: string;
  kind: "text" | "secret" | "choice" | "bool" | "number" | "time_range";
  default: string | null;
  choices: { value: string; label: string }[];
  help: string;
  required: boolean;
  /** The saved value can't be shown, so leaving this empty keeps it. */
  keeps_current: boolean;
  /** A new answer can change what else is asked: the page asks the server for the fields again. */
  refreshes: boolean;
};
export type WizardStep = {
  id: string;
  module: string;
  title: string;
  tier: "required" | "recommended" | "optional";
  /** False where the step can't run here (the bot token): `command` is what to run on the machine Dom runs on. */
  available: boolean;
  command: string;
  configured: boolean;
  detail: string;
  secrets_set: string[];
  fields: WizardField[];
  notices: { id: string; text: string }[];
};
export type WizardTest = {
  status: "ok" | "warn" | "fail";
  detail: string;
  checked: boolean;
  confirmation: string;
  bot: string;
  notices: { id: string; text: string }[];
};
export type WizardApply = {
  ok: boolean;
  changed: boolean;
  detail: string;
  needs_confirmation?: boolean;
  test: WizardTest;
  /** Dashboard only: the change is saved and takes effect at the next start. */
  restart_needed?: boolean;
};
/** Where the owner stands once Dom has started (or is about to): the bot's name and the line to send it. */
export type ClaimState = { bot: string; claimed: boolean; claim_line: string; phase?: "setup" | "start" };

/** GET /api/setup: the checklist, one row per part of Dom (dom/onboarding/status.py). */
export type SetupRow = {
  id: string;
  title: string;
  tier: "required" | "recommended" | "optional";
  status: "done" | "attention" | "not_set_up" | "unavailable";
  detail: string;
  /** The wizard's address, or "" where the browser can't set this up: run `command` on the host instead. */
  set_up: string;
  command: string;
  card_href: string;
  docs: string;
  can_test: boolean;
};
/** The last nightly self-test (dom/selftest.py): one line, and every check that wasn't fine. Null until one has run. */
export type SelfTestSummary = {
  ok: boolean;
  line: string;
  note: string;
  results: { status: "warn" | "fail" | "skip"; name: string; detail: string }[];
};
export type SetupData = { plugins_pending?: boolean; rows: SetupRow[]; required_failing: number; selftest: SelfTestSummary | null };
export type SetupCheck = { status: "ok" | "warn" | "fail"; name: string; id: string; detail: string };

/** GET /api/setup/jobs: whether scheduled jobs are on, and the starting points to file as a card. */
export type JobStarters = { enabled: boolean; templates: { id: string; title: string; schedule: string }[] };
