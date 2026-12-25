<script lang="ts">
  import { useLookScope } from "$lib/look.svelte";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";

  const look = useLookScope();

  // The confirm dialog every destructive Work action goes through (and the chat info's). `onconfirm` runs first, while the caller still holds what is being confirmed.
  let {
    open = $bindable(false),
    title,
    description,
    keep,
    action,
    onconfirm,
    destructive = true,
    sized = true,
  }: {
    open: boolean; title: string; description: string; keep: string; action: string; onconfirm: () => void; destructive?: boolean;
    sized?: boolean; // false keeps the dialog's own size in the new look too
  } = $props();
</script>

<AlertDialog.Root bind:open>
  <AlertDialog.Content class={sized && look() === "new" ? "max-h-[calc(100dvh-1.5rem)] overflow-y-auto [overflow-wrap:anywhere] [&_button]:min-h-11" : undefined}>
    <AlertDialog.Header>
      <AlertDialog.Title>{title}</AlertDialog.Title>
      <AlertDialog.Description>{description}</AlertDialog.Description>
    </AlertDialog.Header>
    <AlertDialog.Footer>
      <AlertDialog.Cancel variant="outline">{keep}</AlertDialog.Cancel>
      <AlertDialog.Action variant={destructive ? "destructive-solid" : "default"} onclick={() => { onconfirm(); open = false; }}>{action}</AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
