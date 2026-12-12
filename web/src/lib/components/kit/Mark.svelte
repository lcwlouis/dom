<script lang="ts">
  // Dom's mark in the new look: a dog's face. Brand and Dom's own identity only, never the owner or a contact.
  // Decorative: whatever it stands beside says in words who it is. Its colours are fixed, so it reads on both themes.
  let { size = 36, class: className }: { size?: number; class?: string } = $props();
</script>

<svg class={className} width={size} height={size} viewBox="0 0 48 48" aria-hidden="true" focusable="false">
  <g stroke="#253b32" stroke-width="2.4" stroke-linejoin="round">
    <path fill="#ed9651" d="M15 10Q5 5 2 24q-1 10 11 5m20-19q10-5 13 14 1 10-11 5" />
    <path fill="#fff2d6" d="M10 23Q9 5 24 5t14 18q7 17-14 17T10 23Z" />
    <path fill="#dd7837" stroke="none" d="M23 6.3Q11 6 11 22q10 9 12-15.7" />
    <path fill="#f37b53" d="M19 34v5q5 10 10 0v-5" />
    <path d="M16 31q2 7 8 2 6 5 8-2M24 33v-4" fill="none" stroke-linecap="round" />
  </g>
  <g fill="#20382f">
    <ellipse cx="17" cy="21" rx="2.1" ry="2.8" />
    <ellipse cx="31" cy="21" rx="2.1" ry="2.8" />
    <path d="M19 27q0-3 5-3t5 3q-5 8-10 0" />
  </g>
</svg>
