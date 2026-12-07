<script lang="ts">
  import { send } from "$lib/api";
  import * as AlertDialog from "$lib/components/ui/alert-dialog";
  import { Button } from "$lib/components/ui/button";
  import { Label } from "$lib/components/ui/label";
  import { toast } from "$lib/toast.svelte";

  // Send as Dom, in a group's info: your own words to the group as Dom's message, word for word (POST /api/talk/relay,
  // the dashboard's /relay). It is never the conversation's composer, which in a group only adds a note for Dom. It
  // needs the "Send messages to other chats without a card" switch, asks once more before it sends, and goes out only
  // once the private-text and leak checks clear it.
  let { chatId, title, relay }: { chatId: number; title: string; relay: boolean } = $props();

  const MAX = 1000; // dom/cross_chat.py MAX_TEXT
  let text = $state("");
  let asking = $state(false);
  let sending = $state(false);
  const id = $derived(`send-as-dom-${Math.abs(chatId)}`);

  async function go() {
    const words = text.trim();
    if (!words || sending) return;
    sending = true;
    try {
      const done = await send<{ message: string }>("/api/talk/relay", { chat_id: chatId, text: words, confirm: true });
      text = "";
      toast.show("ok", done.message);
    } catch {
      // send() showed the reason (the switch is off, or a check refused it); the text stays so nothing is lost
    } finally {
      sending = false;
    }
  }
</script>

{#if relay}
  <form
    class="grid gap-2"
    onsubmit={(event) => {
      event.preventDefault();
      if (text.trim()) asking = true;
    }}
  >
    <Label for={id} class="text-meta font-normal text-muted-foreground">Everyone in {title} sees this as Dom's own message.</Label>
    <textarea
      {id}
      bind:value={text}
      rows="3"
      maxlength={MAX}
      placeholder="What Dom says"
      class="min-h-20 w-full resize-y rounded-lg border bg-raised px-3 py-2 text-body outline-none placeholder:text-muted-foreground focus-visible:ring-3 focus-visible:ring-ring/50"
    ></textarea>
    <div><Button type="submit" variant="outline" size="sm" disabled={sending || !text.trim()}>{sending ? "Sending…" : "Send as Dom…"}</Button></div>
  </form>
{:else}
  <p class="text-meta text-muted-foreground">
    Off. Turn on “Send messages to other chats without a card” in <a href="/app/system" class="text-signal-strong underline underline-offset-2 hover:decoration-2">Settings</a> → What Dom may do to send your own words here as Dom.
  </p>
{/if}

<AlertDialog.Root open={asking} onOpenChange={(open) => !open && (asking = false)}>
  <AlertDialog.Content>
    <AlertDialog.Header>
      <AlertDialog.Title>Send this to {title} as Dom?</AlertDialog.Title>
      <AlertDialog.Description>Everyone in the group sees it as Dom's own message, word for word. It goes out once the private-text and leak checks clear it.</AlertDialog.Description>
    </AlertDialog.Header>
    <p class="rounded-lg border bg-raised px-3 py-2 text-body whitespace-pre-wrap [overflow-wrap:anywhere]">{text.trim()}</p>
    <AlertDialog.Footer>
      <AlertDialog.Cancel variant="outline">Don't send</AlertDialog.Cancel>
      <AlertDialog.Action onclick={() => ((asking = false), go())}>Send as Dom</AlertDialog.Action>
    </AlertDialog.Footer>
  </AlertDialog.Content>
</AlertDialog.Root>
