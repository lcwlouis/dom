<script lang="ts">
  // The morning scene behind a greeting: a sky, a sun, a city's blocks, a train on its viaduct and trees. Decorative
  // only (all presence and time are in the text beside it), drawn here with no remote assets and no location data.
  // It fades into the panel's own sky on its left, so text laid over that side keeps its contrast; the page removes it
  // first when text needs the room. It never moves.
  let { class: className }: { class?: string } = $props();
  const uid = $props.id();
  const blocks = [
    [250, 92, 34, 114], [292, 70, 40, 136], [340, 100, 30, 106], [380, 58, 44, 148], [432, 84, 36, 122], [476, 48, 46, 158], [528, 76, 40, 130],
  ];
  const trees = [0, 38, 74, 112, 150, 190, 228, 266, 304, 344, 382, 420, 458, 498, 536, 574];
</script>

<svg class={className} viewBox="0 0 580 206" preserveAspectRatio="xMaxYMax slice" aria-hidden="true" focusable="false">
  <defs>
    <linearGradient id="{uid}-sky" x2="0" y2="1">
      <stop offset="0" stop-color="#bcdcd8" />
      <stop offset=".65" stop-color="#ffe6bb" />
    </linearGradient>
    <linearGradient id="{uid}-haze">
      <stop offset="0" stop-color="var(--sky)" />
      <stop offset=".42" stop-color="var(--sky)" stop-opacity="0" />
    </linearGradient>
    <pattern id="{uid}-windows" width="9" height="9" patternUnits="userSpaceOnUse">
      <rect width="5" height="4" fill="#4c7c78" />
    </pattern>
  </defs>
  <rect width="580" height="206" fill="url(#{uid}-sky)" />
  <circle cx="300" cy="84" r="44" fill="#ffb06d" />
  <circle cx="300" cy="84" r="37" fill="#ff8a4f" />
  <path fill="#fff5de" d="M150 60q16-9 32-7 14-22 38-9 18-2 26 10 24 1 38 6zM380 38q12-7 26-6 12-13 27-6 18-22 42-5 20-2 28 10l40 7z" />
  <path fill="#9ab7a2" d="M0 140Q150 70 300 126T580 96v110H0" />
  {#each blocks as [x, y, w, h] (x)}
    <rect {x} {y} width={w} height={h} fill="#fff3d8" />
    <rect x={x + 4} y={y + 6} width={w - 8} height={h - 8} fill="url(#{uid}-windows)" />
    <rect x={x - 2} {y} width={w + 4} height="4" fill="#df8458" />
  {/each}
  <g transform="rotate(-3 380 160)">
    <path stroke="#345c56" stroke-width="12" d="M200 166v44m100-44v44m100-44v44m100-44v44" />
    <path stroke="#294e4c" stroke-width="9" d="M90 166h520" />
    <rect x="250" y="142" width="300" height="18" rx="5" fill="#fff6df" stroke="#47665e" />
    <path stroke="#e56439" stroke-width="3.5" d="M250 155h300" />
    {#each [262, 300, 338, 376, 414, 452, 490, 524] as x (x)}
      <rect {x} y="146" width="16" height="5" rx="1.5" fill="#254b4b" />
    {/each}
  </g>
  {#each trees as x, i (x)}
    <ellipse cx={x} cy={194 + (i % 3) * 4} rx="26" ry="17" fill={i % 2 ? "#3a6c57" : "#285a51"} />
  {/each}
  <rect width="580" height="206" fill="url(#{uid}-haze)" />
</svg>
