<script lang="ts">
  import type { StudioDiagnostics, StudioRefusal } from "$lib/api";
  import InfoGlyph from "$lib/components/kit/InfoGlyph.svelte";
  import { ago } from "$lib/components/kit/status";

  // The studio's version and why it last refused a request. Every word here is ours: the server sends only
  // allowlisted names and a validated version (dom/studio/client.py). `tested` is what a Test just heard from the studio:
  // its version, null when the studio gave none, undefined when no Test has succeeded.
  let { diagnostics, tested }: { diagnostics: StudioDiagnostics; tested?: string | null } = $props();

  const REASONS: Record<StudioRefusal["reason"], string> = {
    low_memory: "Not enough free memory",
    worker_failed: "The model failed",
    busy: "Its queue was full",
    unavailable: "It wasn't available",
    timeout: "It took too long",
    token: "It refused the token",
    not_allowed: "It doesn't allow this machine",
    invalid_request: "It didn't accept the request",
    other: "It gave no known reason",
  };
  const REQUESTS: Record<StudioRefusal["request"], string> = {
    health: "Health check",
    portrait: "Profile photo",
    voice: "Voice note",
    photo: "Photo",
    video_note: "Video note",
    special: "Special video note",
  };
  const VERSIONS: Record<Exclude<StudioDiagnostics["version_state"], "reported">, string> = {
    unreported: "Not reported",
    waiting: "Waiting for a good health check",
    away: "Unavailable while the studio is away",
    not_running: "Unavailable until Dom restarts",
  };

  const version = $derived(
    tested !== undefined ? (tested ?? VERSIONS.unreported)
      : diagnostics.version_state === "reported" ? (diagnostics.version ?? VERSIONS.unreported)
        : VERSIONS[diagnostics.version_state],
  );
  const refusal = $derived(diagnostics.last_refusal);
</script>

<div class="flex items-start gap-1.5 text-xs" data-studio-diagnostics>
  <dl class="flex min-w-0 flex-wrap gap-x-4 gap-y-1">
    <div class="flex flex-wrap gap-x-1">
      <dt class="text-muted-foreground">Version</dt>
      <dd class="font-medium">{version}</dd>
    </div>
    <div class="flex flex-wrap gap-x-1">
      <dt class="text-muted-foreground">Last refusal</dt>
      <dd class="font-medium">
        {#if refusal}
          {REASONS[refusal.reason]} · {REQUESTS[refusal.request]} · <time datetime={refusal.at} title={new Date(refusal.at).toLocaleString()}>{ago(refusal.at)}</time>
        {:else if diagnostics.version_state === "not_running"}
          {VERSIONS.not_running}
        {:else}
          None recorded
        {/if}
      </dd>
    </div>
  </dl>
  <InfoGlyph label="About the studio's version and last refusal" class="-mt-1">
    From the requests Dom already makes. The last refusal is kept until Dom restarts or you save the studio.
  </InfoGlyph>
</div>
