<script lang="ts">
  import MobileSetting from "./MobileSetting.svelte";
  import Skeleton from "$lib/components/kit/Skeleton.svelte";
  import Activity from "@lucide/svelte/icons/activity";
  import ArrowDown from "@lucide/svelte/icons/arrow-down";
  import ArrowUp from "@lucide/svelte/icons/arrow-up";
  import AudioLines from "@lucide/svelte/icons/audio-lines";
  import Video from "@lucide/svelte/icons/video";
  import Brain from "@lucide/svelte/icons/brain";
  import ChevronDown from "@lucide/svelte/icons/chevron-down";
  import CalendarClock from "@lucide/svelte/icons/calendar-clock";
  import Clock from "@lucide/svelte/icons/clock";
  import Cloud from "@lucide/svelte/icons/cloud";
  import FolderOpen from "@lucide/svelte/icons/folder-open";
  import ImageIcon from "@lucide/svelte/icons/image";
  import MessageCircle from "@lucide/svelte/icons/message-circle";
  import Monitor from "@lucide/svelte/icons/monitor";
  import Radio from "@lucide/svelte/icons/radio";
  import ShieldCheck from "@lucide/svelte/icons/shield-check";
  import LoaderCircle from "@lucide/svelte/icons/loader-circle";
  import Pencil from "@lucide/svelte/icons/pencil";
  import Plus from "@lucide/svelte/icons/plus";
  import SearchIcon from "@lucide/svelte/icons/search";
  import Server from "@lucide/svelte/icons/server";
  import Trash from "@lucide/svelte/icons/trash";
  import { onDestroy, untrack, type Component } from "svelte";
  import {
    getJSON, remembered,
    send,
    type ModelSettings,
    ApiError,
    type AccessLevel,
    type ActionControl,
    type Permission,
    type Permissions,
    type ProfileInterval,
    type ProviderSetup,
    type ProviderView,
    type ServicesView,
    type SettingsRole,
    type StudioChain,
    type StudioFallback,
    type TestResult,
  } from "$lib/api";
  import PageHeader from "$lib/components/PageHeader.svelte";
  import SettingsSurface from "./SettingsSurface.svelte";
  import SectionHeading from "$lib/components/kit/SectionHeading.svelte";
  import Facts from "./Facts.svelte";
  import { navigate, route as page } from "$lib/router.svelte";
  import ActivitySettings from "$lib/components/settings/ActivitySettings.svelte";
  import AssistantCard from "$lib/components/settings/AssistantCard.svelte";
  import BetweenChatsPings from "$lib/components/settings/BetweenChatsPings.svelte";
  import DesktopSteps from "$lib/components/settings/DesktopSteps.svelte";
  import EnvKeys from "$lib/components/settings/EnvKeys.svelte";
  import JobsLimits from "$lib/components/settings/JobsLimits.svelte";
  import LeakScan from "$lib/components/settings/LeakScan.svelte";
  import MeaningIndex from "$lib/components/settings/MeaningIndex.svelte";
  import MediaInputs from "$lib/components/settings/MediaInputs.svelte";
  import ReplyControls from "$lib/components/settings/ReplyControls.svelte";
  import { SERVICE_STATE } from "$lib/components/settings/ServiceCard.svelte";
  import Services from "$lib/components/settings/Services.svelte";
  import SttProvider from "$lib/components/settings/SttProvider.svelte";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import RestartBanner from "$lib/components/system/RestartBanner.svelte";
  import { STATUS, type Status } from "$lib/components/kit/status";
  import EventDays from "$lib/components/settings/EventDays.svelte";
  import MediaLimits from "$lib/components/settings/MediaLimits.svelte";
  import { forgetLists } from "$lib/components/settings/modelLists.svelte";
  import ProviderEditor from "$lib/components/settings/ProviderEditor.svelte";
  import RoutePrivacy from "$lib/components/settings/RoutePrivacy.svelte";
  import RoleEditor from "$lib/components/settings/RoleEditor.svelte";
  import {
    ACCOUNT_ZDR_NOTE, KIND_INFO, POLICY_INFO, ROLE_INFO, TYPE_INFO, TYPES, ZDR_RECOMMENDATION, host, fitsRole, isDeepSeekChat, seconds, useLabel,
  } from "$lib/components/settings/roles";
  import StudioBackupEditor from "$lib/components/settings/StudioBackupEditor.svelte";
  import { CHAIN_INFO, CHAINS, STUDIO_PROVIDERS } from "$lib/components/settings/studio";
  import StatusNote from "$lib/components/StatusNote.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Badge } from "$lib/components/ui/badge";
  import NativeSelect from "$lib/components/kit/NativeSelect.svelte";
  import * as Select from "$lib/components/ui/select";
  import { Button } from "$lib/components/ui/button";
  import { Input } from "$lib/components/ui/input";
  import * as Card from "$lib/components/ui/card";
  import Segmented from "$lib/components/kit/Segmented.svelte";
  import type { Destination, Tab } from "$lib/nav";
  import { toast } from "$lib/toast.svelte";

  let { destination, tab }: { destination: Destination; tab: Tab } = $props();

  let models = $state<ModelSettings | null>(null);
  let permissions = $state<Permission[]>([]);
  let desktopSteps = $state<Permissions["desktop_steps"] | null>(null);
  let replyControls = $state<Permissions["reply_controls"] | null>(null);
  let jobsLimits = $state<Permissions["jobs_limits"] | null>(null);
  let pings = $state<Permissions["between_chats_pings"] | null>(null);
  let followUps = $state<Permissions["between_chats_follow_ups"]>("shadow");
  let passOn = $state<Permissions["between_chats_pass_on"]>("shadow");
  let profileEvery = $state<ProfileInterval>(14);
  // One revision for the whole page: both GETs hash the same config.toml, and every save moves it.
  let revision = $state("");
  let failed = $state("");
  // ?section= opens one section (the Memory page links to What Dom may do); ?google=connected or ?google=failed, which
  // Google's sign-in sends the owner back with, opens Services.
  const PAGE_SECTIONS = ["models", "providers", "permissions", "services"];
  const section = $derived.by(() => {
    const params = new URLSearchParams(page.search);
    const asked = params.get("section") ?? "";
    return params.has("google") ? "services" : PAGE_SECTIONS.includes(asked) ? asked : "models";
  });
  const go = (value: string) => navigate("/app/system?section=" + value);
  // One edit at a time across both tabs: each save takes the revision the last one returned.
  type Editing = { role: SettingsRole; adding?: boolean } | { provider: ProviderSetup | null } | { studio: StudioChain; index: number | null } | { stt: true };
  let editing = $state<Editing | null>(null);
  const isEditingStt = () => editing !== null && "stt" in editing;
  // The speech-to-text card edits in place: its open editor is one of the page's edits.
  function setSttEditing(open: boolean) {
    if (open) editing = { stt: true };
    else if (isEditingStt()) editing = null;
  }
  // The jobs Dom routes to a model, in the order they matter to a reply: each is a primary and the fallbacks tried
  // after it. Triage (a decisions model) decides whether to reply at all, so it sits beside chat.
  const JOBS: SettingsRole[] = ["chat", "triage", "media", "search", "drafting", "escalation"];
  // The local studio as Settings → Services sees it: what serves voice notes, photos and video notes before any backup.
  let studioService = $state<ServicesView["services"][number] | null>(null);
  let reordering = $state(""); // the role whose fallback is moving up, which shows its progress
  let tests = $state<Record<string, TestResult | "running">>({});
  let pending = $state<Permission | null>(null); // a switch waiting on its confirm dialog
  let removing = $state<ProviderSetup | null>(null); // a provider waiting on its remove dialog
  let removingBackup = $state<{ chain: StudioChain; index: number; item: StudioFallback } | null>(null);
  // One permission save at a time: each takes the revision the last one returned.
  let savingPermission = $state(false);
  let actions = $state<ActionControl[]>([]);
  type Control = Permission | ActionControl;
  let candidate = $state<Control | null>(null);
  let choice = $state<AccessLevel>("off");
  let refusal = $state("");
  let review = $state(false);
  let servicesRestart = $state(false); // a saved service (desktop hosts, T3) waits for a restart

  let havePermissions = $state(false);
  let modelRestart = $state(false);
  const ready = $derived(section === "services" || (section === "permissions" ? havePermissions
    : models !== null && (section === "providers" || havePermissions)));

  // Models also owns the page-wide restart notice. On Services and Permissions use the
  // response only for that flag in the background, never to advance an editor's revision.
  let generation = 0;
  // A cached form or confirmation belongs to the config it opened against.
  // Remount panel-local drafts only on a changed read, never on an ordinary save.
  let snapshot = $state(0);
  function refreshSnapshot(stamp: string) {
    if (!revision || stamp === revision) return;
    if (editing || removing || removingBackup || pending || candidate) {
      toast.show("error", "Settings changed elsewhere. Review the latest values before trying again.");
    }
    editing = null;
    removing = null;
    removingBackup = null;
    pending = null;
    candidate = null;
    tests = {};
    snapshot++;
  }

  async function load() {
    const request = ++generation;
    const target = section;
    failed = "";
    const modelRead = getJSON<ModelSettings>("/api/models", undefined, { keep: true });
    if (target === "permissions" || target === "services") {
      void modelRead.then(result => {
        if (request === generation) modelRestart = result.restart_required;
      }, () => {});
    }
    if (target === "services") return;
    try {
      const [routes, controls] = await Promise.all([
        target === "permissions" ? null : modelRead,
        target === "providers" ? null : getJSON<Permissions>("/api/permissions", undefined, { keep: true }),
      ]);
      if (request !== generation || section !== target) return;
      // Do not pair a previous section's stale fields with an unrelated, newer save revision.
      if (routes && controls && routes.revision !== controls.revision) {
        throw new Error("Settings changed while loading. Reload to see the latest values");
      }
      const stamp = routes?.revision ?? controls!.revision;
      refreshSnapshot(stamp);
      if (stamp !== revision) {
        if (!routes) models = null;
        if (!controls) havePermissions = false;
      }
      if (routes) {
        models = routes;
        modelRestart = routes.restart_required;
      }
      if (controls) take(controls);
      revision = stamp;
    } catch (error) {
      if (request === generation) failed = error instanceof Error ? error.message : "Unknown error";
    }
  }

  function tested(key: string) {
    const result = tests[key];
    return result && result !== "running" ? result.ok : undefined;
  }

  function take(loadedPermissions: Permissions) {
    havePermissions = true;
    permissions = loadedPermissions.items;
    actions = loadedPermissions.actions;
    desktopSteps = loadedPermissions.desktop_steps;
    replyControls = loadedPermissions.reply_controls;
    jobsLimits = loadedPermissions.jobs_limits;
    pings = loadedPermissions.between_chats_pings;
    followUps = loadedPermissions.between_chats_follow_ups;
    passOn = loadedPermissions.between_chats_pass_on;
    profileEvery = loadedPermissions.profile_photo_every_days;
  }

  // A remembered snapshot can paint immediately. Only pair matching config revisions.
  {
    const keptModels = remembered<ModelSettings>("/api/models");
    const keptPermissions = remembered<Permissions>("/api/permissions");
    if (keptModels) {
      modelRestart = keptModels.restart_required;
      models = keptModels;
      revision = keptModels.revision;
    }
    if (keptPermissions && (!keptModels || keptPermissions.revision === keptModels.revision)) {
      take(keptPermissions);
      revision = keptPermissions.revision;
    }
  }

  async function loadStudio() {
    try {
      studioService = (await getJSON<ServicesView>("/api/services")).services.find((item) => item.id === "studio") ?? null;
    } catch {
      studioService = null; // the backups still show; the in-use line says the studio's state is unknown
    }
  }
  // A studio saved under Services shows here when the owner comes back to Models.
  $effect(() => {
    const current = section;
    untrack(() => {
      void load();
      if (current === "models") void loadStudio();
    });
  });

  function saved(result: ModelSettings, message = "Saved.") {
    models = result;
    modelRestart = result.restart_required;
    revision = result.revision;
    editing = null;
    tests = {};
    toast.show("ok", result.restart_required ? `${message} Restart Dom to apply.` : message);
  }

  function providerSaved(result: ModelSettings) {
    forgetLists(); // an address may have moved; the next picker fetches again
    saved(result, "Provider saved.");
  }

  const editingLabel = $derived(
    editing === null ? "" : "role" in editing ? ROLE_INFO[editing.role].label
      : "stt" in editing ? "speech-to-text"
      : "studio" in editing ? `the ${CHAIN_INFO[editing.studio].label.toLowerCase()} backup`
      : (editing.provider?.name ?? "the new provider"),
  );
  const isEditingStudio = (chain: StudioChain, index: number | null) =>
    editing !== null && "studio" in editing && editing.studio === chain && editing.index === index;
  const isEditingRole = (role: SettingsRole) => editing !== null && "role" in editing && editing.role === role;
  const isEditingProvider = (name: string | null) =>
    editing !== null && "provider" in editing && (editing.provider?.name ?? null) === name;

  /** Run one test, showing it as running under `key`; a failed request (the toast says why) leaves no result. */
  async function runTest(key: string, url: string, body: object) {
    tests[key] = "running";
    try {
      tests[key] = await send<TestResult>(url, { revision, ...body });
    } catch {
      delete tests[key];
    }
  }

  /** Test a saved slot (index), or the whole saved search chain (null). */
  const test = (role: SettingsRole, index: number | null) => runTest(`${role}:${index}`, "/api/models/test", { role, index });
  const testProvider = (provider: ProviderSetup) => runTest(`provider:${provider.name}`, "/api/providers/test", { name: provider.name });

  /** A saved slot as the save route takes it back. */
  function slotBody(settings: ModelSettings, role: SettingsRole, view: ProviderView) {
    if (role === "search") {
      const needsModel = settings.search_providers.find((item) => item.id === view.provider)?.needs_model ?? false;
      return { provider: view.provider, base_url: view.base_url, model: needsModel ? view.model : "", api_key_env: view.api_key_env };
    }
    if (role === "triage") return { base_url: view.base_url, model: view.model, api_key_env: view.api_key_env };
    return { base_url: view.base_url, model: view.model, api_key_env: view.api_key_env, reasoning_effort: view.reasoning_effort };
  }

  /** Move a fallback one place up; the first fallback becomes the primary. Moved slots are not tested again. */
  async function moveUp(settings: ModelSettings, role: SettingsRole, index: number) {
    const route = settings.roles[role];
    const chain = [route.primary!, ...route.fallbacks].map((view) => slotBody(settings, role, view));
    [chain[index - 1], chain[index]] = [chain[index], chain[index - 1]];
    reordering = role;
    try {
      const [primary, ...fallbacks] = chain;
      saved(await send<ModelSettings>("/api/models", { revision, role, primary, fallbacks }), `${ROLE_INFO[role].label}: order saved.`);
    } catch {
      // the toast says why; the saved order stands
    } finally {
      reordering = "";
    }
  }

  async function studioAction(chain: StudioChain, url: string, index: number, done: string) {
    reordering = `studio-${chain}`;
    try {
      saved(await send<ModelSettings>(url, { revision, chain, index }), `${CHAIN_INFO[chain].label}: ${done}`);
    } catch {
      // the toast says why
    } finally {
      reordering = "";
    }
  }

  /** Move a studio backup one place up. It applies at once and tests nothing: no new provider is reached. */
  const moveStudio = (chain: StudioChain, index: number) => studioAction(chain, "/api/studio/move", index, "order saved.");

  function removeStudio(chain: StudioChain, index: number) {
    removingBackup = null;
    return studioAction(chain, "/api/studio/remove", index, "backup removed.");
  }

  const testStudio = (chain: StudioChain, index: number) => runTest(`studio:${chain}:${index}`, "/api/studio/test", { chain, index });

  const INTERVALS: { days: ProfileInterval; label: string }[] = [
    { days: 1, label: "Day" }, { days: 7, label: "Week" }, { days: 14, label: "2 weeks" }, { days: 30, label: "Month" },
  ];
  let savingInterval = $state(false);

  async function saveInterval(days: ProfileInterval) {
    if (savingInterval || days === profileEvery) return;
    const before = profileEvery;
    profileEvery = days;
    savingInterval = true;
    try {
      const result = await send<Permissions>("/api/permissions/profile-interval", { revision, days });
      permissions = result.items;
      actions = result.actions;
      revision = result.revision;
      profileEvery = result.profile_photo_every_days;
      toast.show("ok", `The profile photo now changes at most every ${INTERVALS.find((item) => item.days === days)!.label.toLowerCase()}.`);
    } catch {
      profileEvery = before;
    } finally {
      savingInterval = false;
    }
  }

  async function removeProvider(provider: ProviderSetup) {
    removing = null;
    try {
      saved(await send<ModelSettings>("/api/providers/remove", { revision, name: provider.name }), `${provider.name} removed.`);
    } catch {
      // the toast says why
    }
  }

  // The server offers Ask first on openers only while its rollout is enabled. The other approval
  // policies already apply independently of that flag, including memory proposals and relay review.
  const opener = (id: string) => id === "openers_groups" || id === "openers_friends";
  const rollout = $derived(permissions.some(item => opener(item.id) && item.levels.includes("ask")));
  function word(item: Control, value: AccessLevel) {
    if (value === "off") return "Off";
    if (item.id === "owner_group_mail") return value === "ask" ? "Preview" : "When asked";
    if (value === "ask") return rollout ? "Ask first" : "Approval";
    return item.id === "cross_chat_auto_send" ? "Undo window" : "Allow";
  }

  function explain(item: Control, value: AccessLevel) {
    if (value === "off") return "Dom will skip this.";
    if (item.id === "owner_group_mail") {
      return value === "ask" ? "See the exact line in your DM and approve it before anything goes to the group."
        : "Explicitly ask Dom to tell this group one verified time or deadline. You can cancel in your DM. Other requests get a private preview.";
    }
    if (item.id === "cross_chat_auto_send") {
      return value === "ask" ? "Every draft needs approval. /relay is disabled."
        : "Eligible drafts send after the undo period. /relay sends immediately. Sensitive drafts still need approval.";
    }
    if (value === "allow") return "Other safeguards and account permissions still apply.";
    if (opener(item.id)) return "Approve the text in your DM within two hours. A new message in that chat cancels the draft.";
    if (["visit_site", "fill_login", "download", "upload", "type_secret"].includes(item.id)) {
      return "Your tasks pause for approval. In a friend or group task the step is refused.";
    }
    return "Dom waits for your approval in your DM.";
  }

  function edit(item: Control | null) {
    candidate = item;
    choice = item?.level ?? "off";
    refusal = "";
    review = false;
  }

  async function setPermission(item: Control, confirmed = false) {
    if (savingPermission || review || !candidate || candidate.id !== item.id || !item.levels.includes(choice)) return;
    if (item.id === "leak_check" && choice === "off" && !confirmed && "enabled" in item) {
      pending = item;
      return;
    }
    pending = null;
    savingPermission = true;
    refusal = "";
    // Keep the revision from the moment the editor opened, even when another panel has saved since.
    const key = { revision: candidate.level_revision, id: item.id };
    try {
      const action = "area" in item;
      const result = !action && !item.levels.includes("ask")
        ? await send<Permissions>("/api/permissions", { ...key, enabled: choice === "allow" })
        : await send<Permissions>("/api/permissions/level", { ...key, kind: action ? "action" : "setting", level: choice });
      actions = result.actions;
      // An action write only compares the action policy. It cannot validate the page's config revision.
      if (!action) {
        permissions = result.items;
        revision = result.revision;
      }
      toast.show("ok", item.label + " saved.");
      edit(null);
    } catch (error) {
      review = error instanceof ApiError && (error.status === 409 || error.lost);
      refusal = review ? "Review the latest permissions before saving again." : "Permission unchanged.";
    } finally {
      savingPermission = false;
    }
  }

  // "What Dom may do": the switches in sections, each with the panels that belong to it, narrowed by the search box.
  type SectionId = "messaging" | "assistant" | "jobs" | "media" | "desktop" | "memory" | "files" | "sharing" | "safety";
  // `panels` counts the cards a section shows besides its switches, for the heading's count.
  const SECTIONS: { id: SectionId; label: string; summary: string; icon: Component; ids: string[]; words: string; panels: number }[] = [
    {
      id: "messaging", label: "Messaging", icon: MessageCircle, panels: 2,
      summary: "When Dom starts a conversation, where he may answer privately, how he handles other bots, and pings between chats.",
      ids: ["openers", "openers_friends", "openers_groups", "ephemeral_replies", "owner_group_mail", "bot_media"],
      words: "triage jev confidence silent ignore react bot loop depth cap cooldown reply media voice photo between chats pings asks for you shadow follow-ups check back",
    },
    {
      id: "assistant", label: "Assistant", icon: CalendarClock, panels: 1, ids: ["assistant"],
      summary: "A morning plan and an evening wrap-up in your DM.",
      words: "assistant mode morning plan evening wrap-up schedule time reminders goals calendar day",
    },
    {
      id: "jobs", label: "Scheduled jobs", icon: Clock, panels: 1, ids: ["jobs"],
      summary: "Owner-approved scheduled searches and briefs in your DM.",
      words: "scheduled jobs budget daily limit per run active no limit unlimited spend cap",
    },
    {
      id: "media", label: "Media", icon: ImageIcon, panels: 2,
      summary: "What Dom may send from the studio, and how often.",
      ids: ["studio_voice", "studio_video", "studio_images", "studio_special", "studio_profile"],
      words: "media limits voice notes video photos gap per day week left spend event days special trip birthday proactive nudge spontaneity pace local studio exempt",
    },
    {
      id: "desktop", label: "Desktop", icon: Monitor, panels: 1, ids: ["plugin_pitches"],
      summary: "Tasks Dom runs on a computer for you.", words: "desktop tasks steps step budget computer plugins pitch builds",
    },
    { id: "memory", label: "Memory", icon: Brain, panels: 0, ids: ["memory_self_edit"], summary: "How Dom keeps his own notes.", words: "" },
    {
      id: "files", label: "Files", icon: FolderOpen, panels: 0, ids: ["workspace_share"],
      summary: "Who may read the shared workspace folder.", words: "workspace shared folder documents groups friends read",
    },
    {
      id: "sharing", label: "What other chats may know", icon: Radio, panels: 1, ids: [],
      summary: "What chats you turn on may hear about what you're up to.",
      words: "activity activities sharing status mode shadow covers cover story hold undo note sound silent jev model chats other know",
    },
    {
      id: "safety", label: "Safety", icon: ShieldCheck, panels: 1, ids: ["leak_check"],
      summary: "The privacy screen on what Dom sends.", words: "leak scan level strict standard relaxed off private",
    },
  ];
  let permissionQuery = $state("");
  let jumpTarget = $state("");
  let stopJump: (() => void) | undefined;
  onDestroy(() => stopJump?.());

  function jumpToPermission(id: string) {
    stopJump?.();
    queueMicrotask(() => { jumpTarget = ""; });
    const target = document.getElementById(id)?.closest("section");
    if (!target?.parentElement) return;
    target.focus({ preventScroll: true });
    target.scrollIntoView({ block: "start" });

    // The separate panels above the destination can expand even after the fonts settle.
    // Follow that layout only until the owner moves on.
    const events = new AbortController();
    const observer = new ResizeObserver(() => {
      if (document.activeElement !== target) return stop();
      if (Math.abs(target.getBoundingClientRect().top - top) > 1) {
        target.scrollIntoView({ block: "start" });
        top = target.getBoundingClientRect().top;
      }
    });
    function stop() {
      observer.disconnect();
      events.abort();
      stopJump = undefined;
    }
    let top = target.getBoundingClientRect().top;
    stopJump = stop;
    observer.observe(target.parentElement);
    target.addEventListener("blur", stop, { signal: events.signal });
    for (const event of ["wheel", "pointerdown", "touchstart", "keydown"]) {
      window.addEventListener(event, stop, { signal: events.signal, capture: true, passive: true });
    }
  }

  const matches = (text: string, query: string) => query.split(/\s+/).every((word) => text.toLowerCase().includes(word));
  // The subscription agents' switches (the pilot) sit on the Models tab with the jobs they serve, not in this list.
  const acpItems = $derived(permissions.filter((item) => item.id.startsWith("acp_")));
  const visibleSections = $derived.by(() => {
    const query = permissionQuery.trim().toLowerCase();
    const placed = new Set([...SECTIONS.flatMap((group) => group.ids), ...acpItems.map((item) => item.id)]);
    return SECTIONS.map((group) => {
      // A switch the page doesn't know yet still shows, under Messaging, rather than vanishing.
      const own = permissions.filter((item) => group.ids.includes(item.id) || (group.id === "messaging" && !placed.has(item.id)));
      const items = query ? own.filter((item) => matches(`${group.label} ${item.label} ${item.description}`, query)) : own;
      const extras = group.words !== "" && (!query || matches(`${group.label} ${group.words}`, query));
      return { ...group, items, extras };
    }).filter((group) => group.items.length || group.extras);
  });

  const actionGroups = $derived.by(() => {
    const query = permissionQuery.trim().toLowerCase();
    return (["google", "desktop", "guests"] as const).map(area => ({
      area, label: { google: "Google actions", desktop: "Desktop actions", guests: "Guest actions" }[area],
      items: actions.filter(item => item.area === area && matches(`${area} ${item.label} ${item.description}`, query)),
    })).filter(group => group.items.length);
  });

  // Panels that save only their own settings still advance the shared config revision.
  // Replace the rows, leaving any open editor bound to its original snapshot.
  let refreshingPermissions = $state(false);
  $effect(() => {
    const expected = revision;
    if (section === "services" || section === "providers") return;
    if (!expected || !permissions.some(item => item.level_revision !== expected)) return;
    const request = new AbortController();
    refreshingPermissions = true;
    getJSON<Permissions>("/api/permissions", request.signal).then(loaded => {
      if (request.signal.aborted || loaded.revision !== expected) return;
      permissions = loaded.items;
    }).catch(() => {
      // Keep the old stamps on failure so a stale write still conflicts.
    }).finally(() => {
      if (!request.signal.aborted) refreshingPermissions = false;
    });
    return () => {
      request.abort();
      refreshingPermissions = false;
    };
  });

  type KeyState = "none" | "set" | "missing";
  const keyState = (variable: string | null, set: boolean): KeyState => (!variable ? "none" : set ? "set" : "missing");
  const slotName = (settings: ModelSettings, view: ProviderView) =>
    view.model || settings.search_providers.find((item) => item.id === view.provider)?.label;

  // Models → Jobs: one line per job; its routes, notes and actions open on a tap, or while it is being edited.
  let indexStatus = $state("Checking…");
  let indexAlert = $state(false);
  let openJobs = $state<SettingsRole[]>([]);
  const jobOpen = (role: SettingsRole) => openJobs.includes(role) || isEditingRole(role);
  function toggleJob(role: SettingsRole) {
    openJobs = openJobs.includes(role) ? openJobs.filter((other) => other !== role) : [...openJobs, role];
  }
  /** A job's state on its line: a glyph in the status colours, with its words for screen readers and on hover. */
  function jobState(settings: ModelSettings, role: SettingsRole): { status: Status; word: string } {
    const route = settings.roles[role];
    const outcome = tests[`${role}:${role === "search" ? null : 0}`];
    if (outcome === "running") return { status: "running", word: "Testing" };
    if (outcome && !outcome.ok) return { status: "failed", word: "Its last test failed" };
    if (!route.primary) return role === "escalation" ? { status: "done", word: "Uses the drafting providers" } : { status: "cancelled", word: "Not set" };
    if (route.primary.api_key_env && !route.primary.key_set) return { status: "failed", word: `${route.primary.api_key_env} is missing` };
    const missing = route.fallbacks.find((item) => item.api_key_env && !item.key_set);
    if (missing) return { status: "partial", word: `A fallback's ${missing.api_key_env} is missing` };
    return { status: "done", word: "Ready" };
  }
</script>

{#snippet keyBadge(state: KeyState)}
  {#if state === "none"}
    <Badge variant="outline">No key needed</Badge>
  {:else if state === "set"}
    <Badge variant="secondary">Key set</Badge>
  {:else}
    <Badge variant="destructive">Key missing</Badge>
  {/if}
{/snippet}

<!-- A slot's host and effort under its model: the line breaks between model and host, and a host too long for the card
     ends in an ellipsis with the full value in its tooltip, so the effort always shows. -->
{#snippet hostLine(url: string, effort: string | null | undefined, extra: string)}
  <p class={["flex min-w-0 items-baseline text-muted-foreground", extra]}>
    <span class="min-w-0 truncate" title={host(url)}>{host(url)}</span>
    {#if effort}<span class="shrink-0 whitespace-pre">{` · ${effort} effort`}</span>{/if}
  </p>
{/snippet}

{#snippet processing(settings: ModelSettings, role: SettingsRole, index: number, slot: ProviderView)}
  {@const provider = settings.providers.find(p => p.uses.some(use => use.role === role && use.index === index))}
  <p class="text-sm [overflow-wrap:anywhere]">
    {provider?.name ?? host(slot.base_url)} · {slot.kind === "local" ? "Local" : "Hosted"}
  </p>
  {#if slot.kind === "cloud"}
    <p class="text-xs text-muted-foreground">
      {slot.data_retention || (provider?.kind === "openrouter" && role !== "triage" ? "Zero data retention required." : "Provider retention terms apply.")}
    </p>
  {/if}
  <Facts configured={!slot.api_key_env || slot.key_set} restart={settings.restart_required}
    working={tested(role + ":" + index)} />
{/snippet}

{#snippet slotTest(role: SettingsRole, index: number, name: string)}
  <Button variant="ghost" size="xs" onclick={() => test(role, index)} disabled={tests[`${role}:${index}`] === "running"}>
    <Activity data-icon="inline-start" aria-hidden="true" /> Test <span class="sr-only">{name}</span>
  </Button>
{/snippet}

{#snippet result(key: string)}
  {@const outcome = tests[key]}
  <p class="min-h-5 text-sm empty:min-h-0" aria-live="polite">
    {#if outcome === "running"}
      <span class="text-muted-foreground">Testing…</span>
    {:else if outcome?.ok}
      <Badge>OK · {seconds(outcome.latency_ms)}</Badge>
      <span class="ml-1 text-muted-foreground">{outcome.provider ? `${outcome.provider}: ` : ""}{outcome.reply}</span>
    {:else if outcome}
      <span class="text-coral">{seconds(outcome.latency_ms)} · {outcome.error}</span>
    {/if}
  </p>
{/snippet}

{#snippet waitNote(id: string)}
  {#if editing !== null}
    <!-- One edit at a time: each save takes the revision the last one returned. -->
    <p {id} class="text-xs text-muted-foreground">Finish editing {editingLabel} first.</p>
  {/if}
{/snippet}

{#snippet permissionRow(item: Control)}
  <li>
    {#if "available" in item && !item.available && !item.id.startsWith("acp_")}
      <MobileSetting inset icon={ShieldCheck} title={item.label} warn={item.enabled}
        summary={word(item, item.level) + " · Unavailable"}>
        {@render permissionControls(item)}
      </MobileSetting>
    {:else}
      {@render permissionControls(item)}
    {/if}
  </li>
{/snippet}

{#snippet permissionControls(item: Control)}
  {@const open = candidate?.id === item.id}
  {@const unavailable = "available" in item && !item.available}
  {@const guide = "docs/guides/models-and-providers.md#subscription-agents-pilot"}
  {@const suffix = "; see " + guide + "."}
  {@const compact = !open && !unavailable && !item.id.startsWith("acp_") && item.id !== "studio_profile"}
  <div class={["flex flex-wrap items-start justify-between gap-x-4 gap-y-2 px-5 py-4", compact && "max-xl:flex-nowrap max-xl:items-center max-xl:gap-2 max-xl:px-4 max-xl:py-2"]}>
    <div class="min-w-0 flex-1 basis-60">
      <p class="font-semibold">{item.label}</p>
      <p class={["mt-1 text-sm text-muted-foreground", compact && "max-xl:hidden"]}>
        {#if item.id.startsWith("acp_") && item.description.endsWith(suffix)}
          {item.description.slice(0, -suffix.length)}.
          <a class="underline" href={"https://github.com/lcwlouis/dom/blob/main/" + guide} target="_blank" rel="noopener noreferrer">Setup guide ↗</a>
        {:else}{item.description}{/if}
      </p>
      {#if unavailable || ("available" in item && item.id.startsWith("studio_"))}
        <Facts configured={item.id.startsWith("studio_") && "available" in item ? item.available : undefined}
          working={unavailable ? false : undefined} />
      {/if}
      {#if "available" in item && !item.available}
        <p id={`perm-${item.id}-hint`} class="mt-0.5 text-sm {item.enabled ? 'text-coral' : 'text-muted-foreground'}">
          {item.enabled ? (item.id.startsWith("acp_") ? "On, but it never starts. " : "On, but nothing can serve it: Dom sends text instead. ") : ""}{item.needs}
          {#if item.id.startsWith("studio_") && item.id !== "studio_profile"}
            <button type="button" class="text-signal-strong underline underline-offset-2" onclick={() => (go("models"))}>
              Studio under Models
            </button>
          {/if}
        </p>
      {/if}
      {#if item.id === "studio_profile"}
        <div class="mt-2 flex flex-wrap items-center gap-2">
          <span id="profile-interval-label" class="text-sm">Change at most every</span>
          <Select.Root type="single" value={String(profileEvery)} onValueChange={(value) => saveInterval(Number(value) as ProfileInterval)}>
            <Select.Trigger class="h-8 w-32" aria-labelledby="profile-interval-label" disabled={savingInterval}>
              {INTERVALS.find((option) => option.days === profileEvery)?.label}
            </Select.Trigger>
            <Select.Content>
              {#each INTERVALS as option (option.days)}
                <Select.Item value={String(option.days)} label={option.label} />
              {/each}
            </Select.Content>
          </Select.Root>
          {#if savingInterval}
            <span role="status" class="flex items-center gap-1.5 text-xs text-muted-foreground">
              <LoaderCircle class="size-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…
            </span>
          {/if}
        </div>
      {/if}
    </div>
    <Button variant="outline" class="min-h-11 max-w-full shrink-0 whitespace-normal" aria-label={"Change " + item.label}
      aria-expanded={open} disabled={savingPermission || refreshingPermissions || (unavailable && item.level === "off")}
      onclick={() => edit(open ? null : item)}>
      {word(item, item.level)} <ChevronDown aria-hidden="true" class={open ? "rotate-180" : ""} />
    </Button>
    {#if open}
      <div class="grid min-w-0 basis-full gap-3 rounded-xl bg-tint p-3">
        <Segmented name={"permission-" + item.id} label={item.label} value={choice} size="sm"
          options={item.levels.map(value => ({ value, label: word(item, value) }))}
          disabled={savingPermission || review} onchange={value => choice = value} class="w-full max-w-sm" />
        <p class="text-sm">{explain(item, choice)}</p>
        {#if refusal}<p role="alert" class="text-sm text-coral">{refusal}</p>{/if}
        <div class="flex flex-wrap justify-end gap-2 max-sm:flex-col">
          <Button variant="outline" disabled={savingPermission} onclick={() => edit(null)}>Cancel</Button>
          {#if review}
            <Button onclick={() => location.reload()}>Reload settings</Button>
          {:else}
            <Button disabled={choice === item.level || savingPermission || (unavailable && choice !== "off")}
              onclick={() => setPermission(item)}>{savingPermission ? "Saving…" : "Save permission"}</Button>
          {/if}
        </div>
      </div>
    {/if}
  </div>
{/snippet}

<!-- A role's routes: its primary, what it tries if that fails, its note and its test results. The Jobs list opens it
     under a job's line; Search by meaning shows it in a card. -->
{#snippet roleBody(settings: ModelSettings, role: SettingsRole)}
  {@const info = ROLE_INFO[role]}
  {@const route = settings.roles[role]}
  {@const inherited = role === "escalation" && !route.primary}
  {@const testKey = `${role}:${role === "search" ? null : 0}`}
  {@const busy = editing !== null || reordering !== ""}
  {#if route.primary}
    {@const primary = route.primary}
    <div class="rounded-xl border bg-raised/40 p-3.5">
      <div class="flex items-start justify-between gap-2">
        <p class="min-w-0 font-mono text-sm break-words text-signal-strong">{slotName(settings, primary)}</p>
        <Badge variant={primary.kind === "local" ? "default" : "outline"}>{primary.kind === "local" ? "Local" : "Cloud"}</Badge>
      </div>
      {@render processing(settings, role, 0, primary)}
      {@render hostLine(primary.base_url, primary.reasoning_effort, "mt-1 text-sm")}
      <RoutePrivacy url={primary.base_url} local={primary.kind === "local"} class="mt-2" />
      {#if primary.api_key_env && !primary.key_set}
        <p class="mt-2 text-sm text-coral">
          Add {primary.api_key_env} to .env{role === "triage" ? ", then press Test. Until then triage and the leak check are off." : ""}
        </p>
      {/if}
      {#if role === "search"}
        <!-- The footer tests the whole chain; this tests the primary alone. -->
        <div class="mt-2">{@render slotTest(role, 0, `${info.label} primary`)}</div>
        {@render result(`${role}:0`)}
      {/if}
    </div>
    <div>
      <p class="kicker">If it fails</p>
      {#if route.fallbacks.length}
        <ol class="mt-1.5 grid gap-1">
          {#each route.fallbacks as fallback, index (index)}
            <li class="text-sm">
              <div class="flex items-start gap-2">
                <span class="font-mono text-xs text-muted-foreground">{String(index + 1).padStart(2, "0")}</span>
                <div class="min-w-0 flex-1">
                  <p class="font-mono [overflow-wrap:anywhere]">{slotName(settings, fallback)}</p>
                  {@render processing(settings, role, index + 1, fallback)}
                  {@render hostLine(fallback.base_url, fallback.reasoning_effort, "text-xs")}
                </div>
              </div>
              <div class="ml-6 flex flex-wrap items-center gap-1">
                {@render slotTest(role, index + 1, `${info.label} fallback ${index + 1}`)}
                <Button
                  variant="ghost"
                  size="xs"
                  onclick={() => moveUp(settings, role, index + 1)}
                  disabled={busy}
                  aria-describedby={editing !== null ? `${role}-wait` : undefined}
                >
                  <ArrowUp data-icon="inline-start" aria-hidden="true" /> Move up
                  <span class="sr-only">{info.label} fallback {index + 1}{index === 0 ? ", making it the primary" : ""}</span>
                </Button>
              </div>
              <RoutePrivacy url={fallback.base_url} local={fallback.kind === "local"} class="ml-6" />
              {#if fallback.api_key_env && !fallback.key_set}<p class="ml-6 text-coral">Add {fallback.api_key_env} to .env</p>{/if}
              <div class="ml-6">{@render result(`${role}:${index + 1}`)}</div>
            </li>
          {/each}
        </ol>
      {:else}
        <div class="mt-1.5 flex flex-wrap items-center justify-between gap-2">
          <p class="text-sm text-muted-foreground">
            {role === "drafting" ? "The chat route" : "No backup"}
          </p>
          <Button variant="ghost" size="xs" onclick={() => (editing = { role, adding: true })} disabled={busy}>
            <Plus data-icon="inline-start" aria-hidden="true" /> Add backup <span class="sr-only">for {info.label}</span>
          </Button>
        </div>
      {/if}
    </div>
  {:else}
    <div class="flex flex-wrap items-center justify-between gap-2 rounded-xl border border-dashed p-3.5">
      <p class="text-sm text-muted-foreground">{inherited ? "Not set: uses the drafting providers." : "Not set."}</p>
      {#if !settings.providers.some((item) => fitsRole(item, role))}
        <Button variant="ghost" size="xs" onclick={() => { go("providers"); editing = { provider: null }; }} disabled={busy}>
          <Plus data-icon="inline-start" aria-hidden="true" /> Add provider <span class="sr-only">for {info.label}</span>
        </Button>
      {/if}
    </div>
  {/if}
  {#if info.note}<p class="text-xs text-muted-foreground">{info.note}</p>{/if}
  {#if reordering === role}
    <p role="status" class="flex items-center gap-1.5 text-xs text-muted-foreground">
      <LoaderCircle class="size-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…
    </p>
  {/if}
  {@render result(testKey)}
{/snippet}

{#snippet roleActions(settings: ModelSettings, role: SettingsRole)}
  {@const info = ROLE_INFO[role]}
  {@const route = settings.roles[role]}
  {@const inherited = role === "escalation" && !route.primary}
  {@const testKey = `${role}:${role === "search" ? null : 0}`}
  {@const busy = editing !== null || reordering !== ""}
  <Button variant="secondary" onclick={() => (editing = { role })} disabled={busy} aria-describedby={editing !== null ? `${role}-wait` : undefined}>
    <Pencil data-icon="inline-start" aria-hidden="true" /> {route.primary ? "Edit" : "Set up"}
    <span class="sr-only">{info.label}</span>
  </Button>
  {#if route.primary || inherited}
    <Button variant="ghost" onclick={() => test(role, role === "search" ? null : 0)} disabled={tests[testKey] === "running"}>
      <Activity data-icon="inline-start" aria-hidden="true" /> {role === "search" ? "Test chain" : "Test"}
      <span class="sr-only">{info.label}</span>
    </Button>
  {/if}
  {@render waitNote(`${role}-wait`)}
{/snippet}

{#snippet disclosure(Icon: typeof Brain, title: string, summary: string, body: import("svelte").Snippet, warn = false)}
  <li>
    <details class="group/row">
      <summary class="flex cursor-pointer list-none items-center gap-3 px-4 py-3 hover:bg-raised/50 [&::-webkit-details-marker]:hidden">
        <span class="grid size-9 shrink-0 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true"><Icon class="size-4" /></span>
        <span class="min-w-0 flex-1">
          <span class="block font-medium">{title}</span>
          <span class={["block text-xs", warn ? "text-coral" : "text-muted-foreground"]}>{summary}</span>
        </span>
        <ChevronDown class="size-4 shrink-0 text-muted-foreground group-open/row:rotate-180" aria-hidden="true" />
      </summary>
      <div class="border-t bg-raised/20">{@render body()}</div>
    </details>
  </li>
{/snippet}

<!-- One job on Models: its glyph, name, model and state on one line, a button that opens the rest beneath it. -->
{#snippet jobRow(settings: ModelSettings, role: SettingsRole)}
  {@const info = ROLE_INFO[role]}
  {@const route = settings.roles[role]}
  {@const open = jobOpen(role)}
  {@const state = jobState(settings, role)}
  {@const look = STATUS[state.status]}
  {@const backups = route.fallbacks.length}
  <li>
    <button
      type="button"
      class="flex w-full items-center gap-3 px-4 py-3 text-left outline-none hover:bg-raised/50 focus-visible:ring-[3px] focus-visible:ring-ring/50 focus-visible:ring-inset"
      aria-expanded={open}
      aria-controls={`${role}-details`}
      onclick={() => toggleJob(role)}
    >
      <span class="grid size-9 shrink-0 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true"><info.icon class="size-4" /></span>
      <span class="min-w-0 flex-1">
        <span id={`${role}-title`} class="block font-medium">{info.label}</span>
        <span class="flex min-w-0 gap-1 text-xs text-muted-foreground">
          <span class="min-w-0 truncate font-mono">{route.primary ? slotName(settings, route.primary) : role === "escalation" ? "Drafting's providers" : "Not set"}</span>
          {#if backups}
            <span class="shrink-0">· {backups} fallback{backups === 1 ? "" : "s"}</span>
          {/if}
        </span>
      </span>
      <span class={["shrink-0", look.tone]} title={state.word}>
        <look.icon class={["size-4", state.status === "running" && "status-spin"]} aria-hidden="true" />
        <span class="sr-only">{state.word}</span>
      </span>
      <ChevronDown class={["size-4 shrink-0 text-muted-foreground transition-transform duration-(--motion-quick)", open && "rotate-180"]} aria-hidden="true" />
    </button>
    <div id={`${role}-details`} hidden={!open} class="border-t bg-raised/20 px-4 py-4">
      {#if isEditingRole(role)}
        <RoleEditor {role} {settings} {revision} adding={editing !== null && "role" in editing && editing.adding} onsaved={(result) => saved(result)} oncancel={() => (editing = null)} />
      {:else}
        <div class="flex flex-col gap-4">
          <p class="text-sm text-muted-foreground">{info.summary}</p>
          {@render roleBody(settings, role)}
          <div class="flex flex-wrap gap-2">{@render roleActions(settings, role)}</div>
        </div>
      {/if}
    </div>
  </li>
{/snippet}

{#snippet studioInUse(chainName: StudioChain)}
  <!-- What makes this kind of media first: the local studio, with its state from Settings → Services and the switch
       under What Dom may do that lets Dom send it. -->
  {@const service = studioService}
  {@const look = service ? SERVICE_STATE[service.state] : null}
  {@const address = service?.fields.find((field) => field.name === "base_url")?.value}
  {@const allowed = permissions.find((item) => item.id === CHAIN_INFO[chainName].permission)}
  <div class="rounded-xl border bg-raised/40 p-3.5">
    <div class="flex items-start justify-between gap-2">
      <p class="min-w-0 font-medium text-signal-strong">Local studio</p>
      <Badge>Local</Badge>
    </div>
    <p class="mt-1 text-sm break-all text-muted-foreground">{typeof address === "string" && address ? host(address) : "No address yet"}</p>
    {#if look && service}
      <p class="mt-2 flex items-start gap-1.5 text-sm {look.tone}" data-studio-state={service.state}>
        <look.icon class="mt-0.5 size-4 shrink-0" aria-hidden="true" />
        <span class="text-muted-foreground">{service.detail}</span>
      </p>
    {:else}
      <p class="mt-2 text-sm text-muted-foreground">State unknown: Services didn't answer.</p>
    {/if}
    <Facts configured={service?.configured} connected={service?.connected} permitted={allowed?.enabled}
      working={service?.working} restart={service?.pending_restart ?? service?.restart_required} />
    {#if allowed && !allowed.enabled}
      <p class="mt-2 text-sm text-muted-foreground">
        Dom doesn't send {CHAIN_INFO[chainName].label.toLowerCase()} yet:
        <button type="button" class="text-signal-strong underline underline-offset-2" onclick={() => (go("permissions"))}>turn on “{allowed.label}”</button>.
      </p>
    {/if}
  </div>
{/snippet}

{#snippet providerCard(settings: ModelSettings, provider: ProviderSetup, n: string)}
  {@const testKey = `provider:${provider.name}`}
  <!-- A media provider's backups each set their own data policy, so the search services' notes don't apply. -->
  {@const search = provider.type === "media" ? undefined : settings.search_providers.find((item) => item.id === provider.kind)}
  {#if isEditingProvider(provider.name)}
    <ProviderEditor original={provider} {settings} {revision} onsaved={providerSaved} oncancel={() => (editing = null)} />
  {:else}
    <Card.Root aria-labelledby={`provider-${n}`}>
      <Card.Header>
        <div class="flex items-center gap-3">
          <span class="grid size-9 shrink-0 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true">
            {#if provider.is_local}<Server class="size-4" />{:else}<Cloud class="size-4" />{/if}
          </span>
          <div class="min-w-0">
            <Card.Title id={`provider-${n}`} class="text-base break-all">{provider.name}</Card.Title>
            <div class="mt-1 flex flex-wrap gap-1">
              <Badge variant="secondary">{TYPE_INFO[provider.type].label}</Badge>
              <Badge variant="outline">{KIND_INFO[provider.kind].label}</Badge>
              <Badge variant={provider.is_local ? "default" : "outline"}>{provider.is_local ? "Local" : "Cloud"}</Badge>
              {@render keyBadge(keyState(provider.api_key_env, provider.key_set))}
            </div>
          </div>
        </div>
      </Card.Header>
      <Card.Content class="flex flex-1 flex-col gap-3">
        <p class="rounded-lg bg-raised/60 px-3 py-2 font-mono text-xs break-all text-muted-foreground">
          {host(provider.base_url)}{provider.api_key_env ? ` · ${provider.api_key_env}` : ""}
        </p>
        <Facts configured={!provider.api_key_env || provider.key_set} working={tested(testKey)} restart={settings.restart_required} />
        {#if provider.api_key_env && !provider.key_set}<p class="text-sm text-coral">Add {provider.api_key_env} to .env</p>{/if}
        {#if provider.kind === "openai" && isDeepSeekChat(provider.base_url)}
          <RoutePrivacy url={provider.base_url} />
        {/if}
        {#if search}
          <p class="text-xs text-muted-foreground">
            {search.data_retention}
            {#if search.policy_url}
              <a class="text-signal-strong underline underline-offset-2" href={search.policy_url} target="_blank" rel="noopener noreferrer">{search.policy_label ?? "Data policy"}</a>
            {/if}
          </p>
        {/if}
        <div>
          <p class="kicker">Used by</p>
          <p class="mt-1 text-sm">{provider.uses.length ? provider.uses.map(useLabel).join(" · ") : "Nothing yet"}</p>
        </div>
        {#if !provider.saved}
          <p class="text-xs text-muted-foreground">Found in config.toml's {provider.type === "media" ? "studio backups" : "roles"}. Edit to name and save it here.</p>
        {/if}
        {@render result(testKey)}
      </Card.Content>
      <Card.Footer class="flex-wrap gap-2">
        <Button variant="secondary" onclick={() => (editing = { provider })} disabled={editing !== null} aria-describedby={editing !== null ? `provider-${n}-wait` : undefined}>
          <Pencil data-icon="inline-start" aria-hidden="true" /> Edit <span class="sr-only">{provider.name}</span>
        </Button>
        <Button variant="ghost" onclick={() => testProvider(provider)} disabled={tests[testKey] === "running"}>
          <Activity data-icon="inline-start" aria-hidden="true" /> Test <span class="sr-only">{provider.name}</span>
        </Button>
        {#if provider.saved}
          <Button variant="ghost" onclick={() => (removing = provider)} disabled={editing !== null}>
            <Trash data-icon="inline-start" aria-hidden="true" /> Remove <span class="sr-only">{provider.name}</span>
          </Button>
        {/if}
        {@render waitNote(`provider-${n}-wait`)}
      </Card.Footer>
    </Card.Root>
  {/if}
{/snippet}

<PageHeader kicker={`${destination.label} / Configuration`} title="Settings" subtitle="Fine-tune how Dom thinks and what he may do." />
<SettingsSurface {destination} {tab} current={section}>

{#key snapshot}
{#if !ready && failed}
  <StatusNote tone="error" title="Couldn't load settings" detail={`Dom's dashboard answered: ${failed}.`}>
    <Button variant="secondary" onclick={load}>Retry</Button>
  </StatusNote>
{:else if !ready}
  <Skeleton shape="cards" label="Loading settings…" />
{:else}
  {#if modelRestart || servicesRestart}
    <RestartBanner
      title="Restart Dom to apply"
      detail={modelRestart ? "The running model routes differ from config.toml." : "A saved service is used only after a restart."}
      class="mb-5"
    />
  {/if}

    {#if section === "models" && models}
      {@const settings = models}
      <section aria-labelledby="routing-title" class="mb-8">
        <h2 id="routing-title" class="sr-only">Model routes</h2>
        <Card.Root class="py-0">
          <ul class="divide-y" aria-labelledby="routing-title">
            {#each JOBS as role (role)}{@render jobRow(settings, role)}{/each}
          </ul>
        </Card.Root>
      </section>
      {#if acpItems.length}
        <section aria-labelledby="acp-title" aria-describedby="acp-warning" class="mb-8">
          <SectionHeading id="acp-title" title="Subscription agents" kicker="Escalation and drafting · your DM only">
            {#snippet badge()}<Badge variant="outline">Pilot</Badge>{/snippet}
          </SectionHeading>
          <p id="acp-warning" class="mb-3 text-sm text-coral">
            Providers retain prompts. Bot use may breach subscription terms. Only Claude can be enabled, for drafting and escalation in your DM.
          </p>
          <Card.Root class="py-0">
            <ul class="divide-y">
              {#each acpItems as item (item.id)}
                {@const unavailable = "available" in item && !item.available}
                {#snippet agent()}<ul>{@render permissionRow(item)}</ul>{/snippet}
                {@render disclosure(Brain, item.label, word(item, item.level) + (unavailable ? " · Unavailable" : ""), agent, unavailable && item.enabled)}
              {/each}
            </ul>
          </Card.Root>
        </section>
      {/if}
      <section aria-labelledby="meaning-title" class="mb-8">
        <SectionHeading id="meaning-title" title="Search and inputs" />
        <Card.Root class="py-0">
          <ul class="divide-y">
            {@render jobRow(settings, "embedding")}
            {#snippet indexBody()}<MeaningIndex version={settings.revision} bind:summary={indexStatus} bind:attention={indexAlert} />{/snippet}
            {@render disclosure(SearchIcon, "Meaning index", indexStatus, indexBody, indexAlert)}
            {#snippet inputs()}<MediaInputs />{/snippet}
            {@render disclosure(ImageIcon, "Chat inputs", "Photos, voice and files", inputs)}
          </ul>
        </Card.Root>
      </section>
      <section aria-labelledby="studio-title">
        <SectionHeading id="studio-title" title="Studio" kicker="In use, then cloud backups" />
        <div class="grid min-w-0 max-xl:divide-y max-xl:rounded-2xl max-xl:border max-xl:bg-card xl:grid-cols-3 xl:gap-4">
          {#each CHAINS as chainName (chainName)}
            {@const group = CHAIN_INFO[chainName]}
            {@const chain = settings.studio[chainName]}
            {@const busy = editing !== null || reordering !== ""}
            {@const missing = chain.some(item => !item.key_set)}
            {@const failedTest = chain.some((_, i) => tested(`studio:${chainName}:${i}`) === false)}
            {@const state = studioService ? SERVICE_STATE[studioService.state].label : "Unknown"}
            {@const disabled = permissions.find(p => p.id === group.permission)?.enabled === false}
            <MobileSetting inset title={group.label} icon={chainName === "voice" ? AudioLines : chainName === "image" ? ImageIcon : Video}
              summary={[`Local studio ${state.toLowerCase()}`, disabled && "Sending off",
                `${chain.length} backup${chain.length === 1 ? "" : "s"}`, missing && "Key missing", failedTest && "Test failed"].filter(Boolean).join(" · ")}
              warn={failedTest || missing || studioService?.state === "error"}>
            {#if isEditingStudio(chainName, null)}
              <StudioBackupEditor chain={chainName} index={null} original={null} providers={settings.providers} {revision} onsaved={(result) => saved(result, `${group.label}: backup saved.`)} oncancel={() => (editing = null)} />
            {/if}
            {#each chain as item, index (index)}
              {#if isEditingStudio(chainName, index)}
                <StudioBackupEditor chain={chainName} {index} original={item} providers={settings.providers} {revision} onsaved={(result) => saved(result, `${group.label}: backup saved.`)} oncancel={() => (editing = null)} />
              {/if}
            {/each}
            <Card.Root aria-labelledby={`studio-${chainName}-title`}>
              <Card.Header>
                <Card.Title id={`studio-${chainName}-title`} class="text-lg">{group.label}</Card.Title>
                <Card.Description>{group.job}</Card.Description>
              </Card.Header>
              <Card.Content class="flex flex-1 flex-col gap-4">
                {@render studioInUse(chainName)}
                <div>
                  <p class="kicker">If it fails</p>
                  {#if chain.length}
                    <ol class="mt-1.5 grid gap-3">
                      {#each chain as item, index (index)}
                        {@const name = `${group.label} backup ${index + 1}`}
                        <li class="text-sm">
                          <div class="flex items-start gap-2">
                            <span class="font-mono text-xs text-muted-foreground">{String(index + 1).padStart(2, "0")}</span>
                            <div class="min-w-0 flex-1">
                              <p class="font-mono break-all">{item.model}</p>
                              <p class="flex flex-wrap items-center gap-x-1 text-xs text-muted-foreground">
                                {STUDIO_PROVIDERS[item.provider]?.label ?? item.provider}{item.provider === "gemini_tts" ? (item.paid ? " · paid key" : " · skipped until marked paid") : ` · ${POLICY_INFO[item.data_policy].label}`}
                                {#if item.data_policy !== "zdr"}<InfoGlyph label="Zero data retention" class="size-5">{ZDR_RECOMMENDATION} {ACCOUNT_ZDR_NOTE}</InfoGlyph>{/if}
                              </p>
                              <Facts configured={item.key_set} working={tested(`studio:${chainName}:${index}`)} restart={settings.restart_required} />
                              {#if !item.key_set}<p class="text-coral">Add {item.api_key_env} to .env</p>{/if}
                            </div>
                          </div>
                          <div class="ml-6 flex flex-wrap items-center gap-1">
                            <Button variant="ghost" size="xs" onclick={() => (editing = { studio: chainName, index })} disabled={busy}>
                              <Pencil data-icon="inline-start" aria-hidden="true" /> Edit <span class="sr-only">{name}</span>
                            </Button>
                            <Button variant="ghost" size="xs" onclick={() => testStudio(chainName, index)} disabled={tests[`studio:${chainName}:${index}`] === "running"}>
                              <Activity data-icon="inline-start" aria-hidden="true" /> Test <span class="sr-only">{name}</span>
                            </Button>
                            {#if index > 0}
                              <Button variant="ghost" size="xs" onclick={() => moveStudio(chainName, index)} disabled={busy}>
                                <ArrowUp data-icon="inline-start" aria-hidden="true" /> Move up <span class="sr-only">{name}</span>
                              </Button>
                            {/if}
                            {#if index < chain.length - 1}
                              <Button variant="ghost" size="xs" onclick={() => moveStudio(chainName, index + 1)} disabled={busy}>
                                <ArrowDown data-icon="inline-start" aria-hidden="true" /> Move down <span class="sr-only">{name}</span>
                              </Button>
                            {/if}
                            <Button variant="ghost" size="xs" onclick={() => (removingBackup = { chain: chainName, index, item })} disabled={busy}>
                              <Trash data-icon="inline-start" aria-hidden="true" /> Remove <span class="sr-only">{name}</span>
                            </Button>
                          </div>
                          <div class="ml-6">{@render result(`studio:${chainName}:${index}`)}</div>
                        </li>
                      {/each}
                    </ol>
                  {:else}
                    <div class="mt-1.5 flex flex-wrap items-center justify-between gap-2">
                      <p class="text-sm text-muted-foreground">No cloud backup</p>
                      {#if !settings.providers.some((item) => item.type === "media")}
                        <Button variant="ghost" size="xs" onclick={() => { go("providers"); editing = { provider: null }; }} disabled={busy}>
                          <Plus data-icon="inline-start" aria-hidden="true" /> Add provider <span class="sr-only">for {group.label.toLowerCase()}</span>
                        </Button>
                      {/if}
                    </div>
                  {/if}
                </div>
                {#if reordering === `studio-${chainName}`}
                  <p role="status" class="flex items-center gap-1.5 text-xs text-muted-foreground">
                    <LoaderCircle class="size-3.5 animate-spin motion-reduce:animate-none" aria-hidden="true" /> Saving…
                  </p>
                {/if}
              </Card.Content>
              <Card.Footer class="flex-wrap gap-2">
                <Button variant="secondary" onclick={() => (editing = { studio: chainName, index: null })} disabled={busy || chain.length >= 5} aria-describedby={editing !== null ? `studio-${chainName}-wait` : undefined}>
                  <Plus data-icon="inline-start" aria-hidden="true" /> Add backup <span class="sr-only">for {group.label.toLowerCase()}</span>
                </Button>
                {@render waitNote(`studio-${chainName}-wait`)}
              </Card.Footer>
            </Card.Root>
            </MobileSetting>
          {/each}
        </div>
      </section>
    {:else if section === "providers" && models}
      {@const settings = models}
      <div class="mb-5 flex flex-wrap items-center justify-between gap-3">
        <p class="flex items-center gap-1 text-sm text-muted-foreground">
          {settings.providers.length} {settings.providers.length === 1 ? "provider" : "providers"}
          <InfoGlyph label="About providers">
            Each provider is an address and a key variable. Key values live in .env; this page only shows whether each is set.
          </InfoGlyph>
        </p>
        <!-- The wait note sits beside the button it explains, so the button stays at the row's end. -->
        <div class="flex flex-wrap items-center justify-end gap-x-3 gap-y-1">
          {@render waitNote("provider-add-wait")}
          <Button onclick={() => (editing = { provider: null })} disabled={editing !== null} aria-describedby={editing !== null ? "provider-add-wait" : undefined}>
            <Plus data-icon="inline-start" aria-hidden="true" /> Add provider
          </Button>
        </div>
      </div>
      {#if isEditingProvider(null)}
        <div class="mb-8 grid"><ProviderEditor original={null} {settings} {revision} onsaved={providerSaved} oncancel={() => (editing = null)} /></div>
      {/if}
      {#each TYPES as group (group)}
        {@const list = settings.providers.filter((item) => item.type === group)}
        <section aria-labelledby={`providers-${group}`} aria-describedby={`providers-${group}-summary`} class="mb-4 xl:mb-8">
          <SectionHeading
            id={`providers-${group}`}
            title={TYPE_INFO[group].heading}
            summary={TYPE_INFO[group].summary}
            kicker={`${String(list.length).padStart(2, "0")} ${list.length === 1 ? "provider" : "providers"}`}
          />
          {#if list.length === 0}
            <StatusNote
              title={`No ${TYPE_INFO[group].heading.toLowerCase()}`}
              detail={group === "media" ? "Add one, then pick it for a studio backup under Models." : "Add one, then pick it for a role under Models."}
            >
              <Button variant="secondary" size="sm" onclick={() => (editing = { provider: null })} disabled={editing !== null}>
                <Plus data-icon="inline-start" aria-hidden="true" /> Add provider <span class="sr-only">for {TYPE_INFO[group].heading.toLowerCase()}</span>
              </Button>
            </StatusNote>
          {/if}
          <div class="grid min-w-0 max-xl:divide-y max-xl:rounded-2xl max-xl:border max-xl:bg-card xl:grid-cols-3 max-xl:empty:hidden xl:gap-3">
            {#each list as provider, n (provider.name)}
              {@const missing = Boolean(provider.api_key_env && !provider.key_set)}
              {@const failedTest = tested(`provider:${provider.name}`) === false}
              <MobileSetting inset title={provider.name} icon={provider.is_local ? Server : Cloud} warn={missing || failedTest}
                summary={`${KIND_INFO[provider.kind].label} · ${provider.is_local ? "Local" : "Cloud"}${missing ? " · Key missing" : ""}${failedTest ? " · Test failed" : ""}`}>
                {@render providerCard(settings, provider, `${group}-${n}`)}
              </MobileSetting>
            {/each}
          </div>
        </section>
      {/each}
      <section aria-labelledby="providers-stt" aria-describedby="providers-stt-summary" class="mb-8">
        <SectionHeading
          id="providers-stt"
          title="Speech-to-text"
          summary="Transcribes voice notes, audio files and video soundtracks when the chat model doesn't take audio."
          kicker="Your network only"
        />
        <div class="grid gap-3 xl:grid-cols-3">
          <SttProvider bind:revision bind:editing={isEditingStt, setSttEditing} locked={editing !== null} />
        </div>
      </section>
      <EnvKeys onchanged={load} />
    {:else if section === "permissions"}
      <div class="mb-6 flex flex-wrap items-center gap-2">
        <label for="permission-search" class="sr-only">Find a setting</label>
        <div class="relative min-w-0 flex-1 basis-64">
          <SearchIcon class="pointer-events-none absolute top-1/2 left-3 size-4 -translate-y-1/2 text-muted-foreground" aria-hidden="true" />
          <Input id="permission-search" type="search" bind:value={permissionQuery} placeholder="Find a setting" class="pl-9" />
        </div>
        {#if visibleSections.length + actionGroups.length > 1}
          <NativeSelect aria-label="Jump to permission section" class="max-w-full" bind:value={jumpTarget}
            onchange={(event) => jumpToPermission(event.currentTarget.value)}>
            <option value="">Jump to section…</option>
            {#each visibleSections as group (group.id)}
              <option value={"perm-section-" + group.id}>{group.label}</option>
            {/each}
            {#each actionGroups as group (group.area)}
              <option value={"actions-" + group.area}>{group.label}</option>
            {/each}
          </NativeSelect>
        {/if}
        <InfoGlyph label="How these settings apply">Save one permission at a time. Google consent and site rules apply separately.</InfoGlyph>
      </div>
      {#if visibleSections.length === 0 && actionGroups.length === 0}
        <StatusNote title="No setting matches" detail="Try another word, such as photos, groups or leak." />
      {/if}
      <!-- Each section: its glyph, name and what it covers over its cards, as on Models; the cards are one width, so
           none leaves a column short. -->
      <div class="grid gap-9">
        {#each visibleSections as group (group.id)}
          {@const count = group.items.length + (group.extras ? group.panels : 0)}
          <section tabindex="-1" class="scroll-mt-4" aria-labelledby={`perm-section-${group.id}`} aria-describedby={`perm-section-${group.id}-summary`}>
            <header class="mb-3 flex flex-wrap items-end justify-between gap-x-4 gap-y-1">
              <div class="flex min-w-0 items-center gap-3">
                <span class="grid size-9 shrink-0 place-items-center rounded-lg border bg-raised text-signal" aria-hidden="true"><group.icon class="size-4" /></span>
                <div class="min-w-0">
                  <h2 id={`perm-section-${group.id}`} class="text-lg font-semibold">{group.label}</h2>
                  <p id={`perm-section-${group.id}-summary`} class="text-sm text-muted-foreground">{group.summary}</p>
                </div>
              </div>
              <p class="kicker">{String(count).padStart(2, "0")} {count === 1 ? "setting" : "settings"}</p>
            </header>
            <div class="grid min-w-0 content-start gap-4">
              {#if group.items.length}
                <Card.Root class="py-0">
                  <ul class="divide-y">
                    {#each group.items as item (item.id)}{@render permissionRow(item)}{/each}
                  </ul>
                  {#if group.id === "safety" && group.extras}
                    <div class="border-t"><LeakScan bind:revision /></div>
                  {/if}
                </Card.Root>
              {:else if group.id === "safety" && group.extras}
                <Card.Root class="py-0"><LeakScan bind:revision /></Card.Root>
              {/if}
              {#if group.id === "messaging" && group.extras && replyControls}
                <ReplyControls bind:revision controls={replyControls} onsaved={(result) => { permissions = result.items; replyControls = result.reply_controls; }} />
              {/if}
              {#if group.id === "messaging" && group.extras && pings}
                <BetweenChatsPings
                  bind:revision
                  {pings}
                  {followUps}
                  {passOn}
                  onsaved={(result) => {
                    permissions = result.items;
                    pings = result.between_chats_pings;
                    followUps = result.between_chats_follow_ups;
                    passOn = result.between_chats_pass_on;
                  }}
                />
              {/if}
              {#if group.id === "media" && group.extras}
                <MediaLimits bind:revision />
                <EventDays />
              {/if}
              {#if group.id === "assistant" && group.extras}
                <AssistantCard bind:revision enabled={permissions.find((item) => item.id === "assistant")?.enabled ?? false} />
              {/if}
              {#if group.id === "jobs" && group.extras && jobsLimits}
                <JobsLimits bind:revision limits={jobsLimits} onsaved={(result) => { permissions = result.items; jobsLimits = result.jobs_limits; }} />
              {/if}
              {#if group.id === "sharing" && group.extras}
                <ActivitySettings bind:revision />
              {/if}
              {#if group.id === "desktop" && group.extras && desktopSteps}
                <DesktopSteps bind:revision budget={desktopSteps} onsaved={(result) => { permissions = result.items; desktopSteps = result.desktop_steps; }} />
              {/if}
            </div>
          </section>
        {/each}
        {#each actionGroups as group (group.area)}
          <section tabindex="-1" class="scroll-mt-4" aria-labelledby={"actions-" + group.area}>
            <SectionHeading id={"actions-" + group.area} title={group.label} />
            {#if group.area !== "guests"}
              <p class="mb-3 text-sm text-muted-foreground">
                {group.area === "google" ? "Google access also needs consent and the corresponding service switch. Calendar events with guests still require approval."
                  : "Site rules in Access take precedence over these defaults."}
              </p>
            {/if}
            <Card.Root class="py-0">
              <ul class="divide-y">{#each group.items as item (item.id)}{@render permissionRow(item)}{/each}</ul>
            </Card.Root>
          </section>
        {/each}
      </div>
    {:else if section === "services"}
      <Services bind:revision bind:restartNeeded={servicesRestart} />
    {/if}
{/if}

{/key}

<AlertDialog.Root open={pending !== null} onOpenChange={(open) => !open && (pending = null)}>
  <AlertDialog.Content>
    <AlertDialog.Header>
      <AlertDialog.Title>Turn off the leak check?</AlertDialog.Title>
      <AlertDialog.Description>
        Dom's replies and network plugin calls go out without Jev screening them for private information.
      </AlertDialog.Description>
    </AlertDialog.Header>
    <AlertDialog.Footer>
      <AlertDialog.Cancel variant="outline">Keep it on</AlertDialog.Cancel>
      <AlertDialog.Action variant="destructive-solid" onclick={() => pending && setPermission(pending, true)}>Turn off</AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>

<AlertDialog.Root open={removingBackup !== null} onOpenChange={(open) => !open && (removingBackup = null)}>
  <AlertDialog.Content>
    {#if removingBackup}
      <AlertDialog.Header>
        <AlertDialog.Title>Remove {removingBackup.item.model}?</AlertDialog.Title>
        <AlertDialog.Description>
          It leaves the {CHAIN_INFO[removingBackup.chain].label.toLowerCase()} backups in config.toml. Its key stays in .env,
          and you can add it again later.
        </AlertDialog.Description>
      </AlertDialog.Header>
      <AlertDialog.Footer>
        <AlertDialog.Cancel variant="outline">Keep it</AlertDialog.Cancel>
        <AlertDialog.Action variant="destructive-solid" onclick={() => removingBackup && removeStudio(removingBackup.chain, removingBackup.index)}>Remove</AlertDialog.Action>
      </AlertDialog.Footer>
    {/if}
  </AlertDialog.Content>
</AlertDialog.Root>

<AlertDialog.Root open={removing !== null} onOpenChange={(open) => !open && (removing = null)}>
  <AlertDialog.Content>
    {#if removing?.uses.length}
      <AlertDialog.Header>
        <AlertDialog.Title>{removing.name} is still in use</AlertDialog.Title>
        <AlertDialog.Description>
          {removing.uses.map(useLabel).join(", ")} {removing.uses.length === 1 ? "uses" : "use"} it. Pick another provider for
          {removing.uses.length === 1 ? "that role" : "those roles"} under Models first.
        </AlertDialog.Description>
      </AlertDialog.Header>
      <AlertDialog.Footer>
        <AlertDialog.Cancel variant="outline">OK</AlertDialog.Cancel>
      </AlertDialog.Footer>
    {:else if removing}
      <AlertDialog.Header>
        <AlertDialog.Title>Remove {removing.name}?</AlertDialog.Title>
        <AlertDialog.Description>
          Its table leaves config.toml. Nothing uses it, and you can add it again later.
        </AlertDialog.Description>
      </AlertDialog.Header>
      <AlertDialog.Footer>
        <AlertDialog.Cancel variant="outline">Keep it</AlertDialog.Cancel>
        <AlertDialog.Action variant="destructive-solid" onclick={() => removing && removeProvider(removing)}>Remove</AlertDialog.Action>
      </AlertDialog.Footer>
    {/if}
  </AlertDialog.Content>
</AlertDialog.Root>

</SettingsSurface>
