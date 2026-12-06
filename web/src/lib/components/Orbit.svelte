<script lang="ts" module>
  export type Activity = "idle" | "replying" | "desktop" | "job" | "asleep";

  export const ACTIVITY_LABELS: Record<Activity, string> = {
    idle: "Idle",
    replying: "Thinking or replying",
    desktop: "Working on the desktop",
    job: "Running a scheduled job",
    asleep: "Asleep",
  };
</script>

<script lang="ts">
  import { cn } from "$lib/utils";

  // The gyroscope: three gimbal rings precess around a glowing core. Its pose follows what Dom is doing (the Stage 1
  // design's Orbit poses): idle turns slowly; thinking or replying turns fast with a glow; on the desktop a small
  // screen rides the outer ring, and on a scheduled job a small clock does; asleep it dims and its core becomes a
  // crescent. `waiting` adds an amber dot on the rim, whatever the pose, when something needs the owner's yes or no.
  // All motion is CSS animation on classes (no inline styles, so Dom's CSP holds), and it stops under
  // prefers-reduced-motion, where the glyphs, colour and brightness still tell the poses apart. The status pill
  // always says the same in words, so the pose is never the only cue.
  let {
    activity = "idle",
    waiting = false,
    size = "lg",
    class: className,
  }: { activity?: Activity; waiting?: boolean; size?: "sm" | "md" | "lg"; class?: string } = $props();
  const uid = $props.id();
  const rider = $derived(activity === "desktop" || activity === "job");
</script>

<svg
  viewBox="-100 -100 200 200"
  role="img"
  aria-label={`Dom: ${ACTIVITY_LABELS[activity].toLowerCase()}${waiting ? ", and something needs you" : ""}`}
  data-activity={activity}
  data-waiting={waiting || undefined}
  class={cn("orbit", size === "sm" && "size-10", size === "md" && "size-28", size === "lg" && "size-44 sm:size-52", className)}
>
  <defs>
    <radialGradient id="{uid}-core" cx="0" cy="0" r="1" gradientUnits="objectBoundingBox" fx="0.4" fy="0.38">
      <stop offset="0" class="stop-bright" />
      <stop offset="0.55" class="stop-mid" />
      <stop offset="1" class="stop-edge" />
    </radialGradient>
    <radialGradient id="{uid}-glow">
      <stop offset="0" class="stop-glow" />
      <stop offset="1" class="stop-clear" />
    </radialGradient>
    <!-- Asleep, a second disc bites the core into a crescent. -->
    <mask id="{uid}-moon" maskUnits="userSpaceOnUse" x="-30" y="-30" width="60" height="60">
      <rect x="-30" y="-30" width="60" height="60" fill="white" />
      <circle cx="8" cy="-7" r="14" fill="black" />
    </mask>
  </defs>

  <g class="body">
    <g class="dial">
      <circle r="94" class="ticks" />
      <circle r="86" class="hairline" />
    </g>
    <circle r="46" class="glow" fill="url(#{uid}-glow)" />

    <g class="gimbal gimbal-a">
      <ellipse rx="74" ry="74" class="ring" />
      {#if activity === "desktop"}
        <!-- A small screen on its stand rides the outer ring. -->
        <g class="rider" transform="translate(74 0)">
          <rect x="-15" y="-13" width="30" height="20" rx="3" class="rider-face" />
          <path d="M-6 13 H6 M0 7 V13" class="rider-line" />
        </g>
      {:else if activity === "job"}
        <!-- A small clock rides it: a scheduled job, running now. -->
        <g class="rider" transform="translate(74 0)">
          <circle r="13" class="rider-face" />
          <path d="M0 -7 V0 L5 4" class="rider-line" />
        </g>
      {:else}
        <circle cx="74" cy="0" r="4.2" class="satellite" />
      {/if}
    </g>
    <g class="gimbal gimbal-b"><ellipse rx="62" ry="22" class="ring ring-tilted" /></g>
    <g class="gimbal gimbal-c"><ellipse rx="52" ry="52" class="ring ring-inner" /><circle cx="0" cy="-52" r="2.6" class="satellite satellite-small" /></g>

    <circle r="16" class="core" fill="url(#{uid}-core)" mask={activity === "asleep" ? `url(#${uid}-moon)` : undefined} />
  </g>
  {#if waiting}
    <!-- Something needs the owner: an amber dot on the rim, outside the dimmed body so it stays bright. -->
    <circle cx="64" cy="-64" r="15" class="waiting-dot" />
  {/if}
</svg>

<style>
  .orbit {
    --ring: var(--signal);
    --core: var(--signal-strong);
    --pace: 1;
    overflow: visible;
    flex: none;
  }
  .orbit[data-activity="replying"] {
    --pace: 0.28;
  }
  /* Amber is kept for the waiting dot alone; desktop and job work are told by the glyph riding the ring. */
  .orbit[data-activity="desktop"],
  .orbit[data-activity="job"] {
    --pace: 0.6;
  }
  .orbit[data-activity="asleep"] {
    --ring: var(--text-muted);
    --core: var(--text-muted);
    --pace: 3.2;
  }
  .orbit[data-activity="asleep"] .body {
    opacity: 0.62;
  }

  .stop-bright { stop-color: var(--core); stop-opacity: 1; }
  .stop-mid { stop-color: var(--ring); stop-opacity: 0.65; }
  .stop-edge { stop-color: var(--ring); stop-opacity: 0.08; }
  .stop-glow { stop-color: var(--ring); stop-opacity: 0.32; }
  .stop-clear { stop-color: var(--ring); stop-opacity: 0; }

  .ticks {
    fill: none;
    stroke: var(--ring);
    stroke-opacity: 0.35;
    stroke-width: 1.2;
    stroke-dasharray: 1.2 8.6;
  }
  .hairline { fill: none; stroke: var(--ring); stroke-opacity: 0.16; stroke-width: 0.8; }
  .ring { fill: none; stroke: var(--ring); stroke-width: 1.4; stroke-opacity: 0.85; }
  .ring-tilted { stroke-opacity: 0.55; }
  .ring-inner { stroke-opacity: 0.4; stroke-dasharray: 3 5; }
  .gimbal-b { transform: rotate(-24deg); }
  .satellite { fill: var(--core); }
  .satellite-small { fill: var(--ring); }
  .rider-face { fill: var(--orbit-bg, var(--canvas)); stroke: var(--core); stroke-width: 4; }
  .rider-line { fill: none; stroke: var(--core); stroke-width: 4; stroke-linecap: round; stroke-linejoin: round; }
  .waiting-dot { fill: var(--amber); stroke: var(--orbit-bg, var(--canvas)); stroke-width: 7; }

  /* Every rotating group turns about the SVG's centre (0,0). */
  .gimbal,
  .dial,
  .glow,
  .core {
    transform-box: view-box;
    transform-origin: 0 0;
  }

  @media (prefers-reduced-motion: no-preference) {
    .gimbal-a { animation: spin calc(26s * var(--pace)) linear infinite; }
    .gimbal-b { animation: precess calc(18s * var(--pace)) ease-in-out infinite; }
    .gimbal-c { animation: spin calc(40s * var(--pace)) linear infinite reverse; }
    .dial { animation: spin calc(120s * var(--pace)) linear infinite; }
    .glow { animation: breathe calc(6s * var(--pace)) ease-in-out infinite; }
    .core { animation: pulse calc(6s * var(--pace)) ease-in-out infinite; }
    .orbit[data-activity="replying"] .glow { animation-duration: 1.6s; }
    .orbit[data-activity="replying"] .core { animation-duration: 1.6s; }
    .orbit[data-activity="desktop"] .ticks,
    .orbit[data-activity="job"] .ticks { stroke-opacity: 0.6; }
  }

  .orbit[data-activity="replying"] .glow { opacity: 1; }
  .orbit[data-activity="asleep"] .glow { opacity: 0.35; }

  @keyframes spin {
    to { transform: rotate(360deg); }
  }
  /* The tilted ring swings through its plane, which reads as a gimbal turning in 3D. */
  @keyframes precess {
    0% { transform: rotate(-24deg) scaleY(1); }
    50% { transform: rotate(156deg) scaleY(-0.35); }
    100% { transform: rotate(336deg) scaleY(1); }
  }
  @keyframes breathe {
    0%, 100% { transform: scale(0.88); opacity: 0.7; }
    50% { transform: scale(1.08); opacity: 1; }
  }
  @keyframes pulse {
    0%, 100% { transform: scale(1); }
    50% { transform: scale(1.12); }
  }
</style>
