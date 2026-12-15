<script lang="ts">
  import SectionTabs from "$lib/components/kit/SectionTabs.svelte";
  import { visibleTabs, type Destination, type Tab } from "$lib/nav";

  let { destination, tab }: { destination: Destination; tab?: Tab } = $props();
  const items = $derived(visibleTabs(destination).map(item => ({
    value: item.id, label: item.label, href: item.href, count: item.badge?.(),
  })));
</script>

<div class="mb-4 min-w-0">
  <SectionTabs label="Library sections" current={tab?.id ?? "notes"} {items} />
</div>
