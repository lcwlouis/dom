<script lang="ts">
  import { visibleTabs, type Destination } from "$lib/nav";
  import SectionTabs from "$lib/components/kit/SectionTabs.svelte";

  let { destination, current }: { destination: Destination; current: string } = $props();
  const pages = $derived(visibleTabs(destination).filter(tab => tab.id !== "settings")
    .map(({ id, label, href }) => ({ value: id, label, href })));
  const primary = new Set(["access", "plugins", "spend"]);
  const sections = $derived([
    { label: "Models", value: "models", href: "/app/system" },
    { label: "Providers", value: "providers", href: "/app/system?section=providers" },
    { label: "Permissions", value: "permissions", href: "/app/system?section=permissions" },
    { label: "Services", value: "services", href: "/app/system?section=services" },
    ...pages.filter(page => primary.has(page.value)),
  ]);
</script>

<SectionTabs compact items={sections} more={pages.filter(page => !primary.has(page.value))} {current} label="Settings sections" />
