<script lang="ts" module>
  // What was being written in each chat (the DM's message, another chat's note), kept while the page is open, so
  // switching chats and back never loses it. Only text: an attachment goes when its chat does.
  const drafts = new Map<string, string>();
</script>

<script lang="ts">
  import ImagePlus from "@lucide/svelte/icons/image-plus";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import Paperclip from "@lucide/svelte/icons/paperclip";
  import SendIcon from "@lucide/svelte/icons/send";
  import X from "@lucide/svelte/icons/x";
  import { untrack } from "svelte";
  import { send } from "$lib/api";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import { toast } from "$lib/toast.svelte";
  import { cn } from "$lib/utils";

  // The conversation's composer. In your DM it is your own message to Dom, the same as typing it in Telegram (with a
  // photo or a file, POST /api/talk/send). In any other chat nothing goes to the chat from here: it adds a note to that
  // chat's context, which Dom reads on his next turn there and nobody in the chat sees (POST /api/talk/note).
  let {
    full,
    chatId,
    title,
    ready,
    composing,
    onfocus,
    onblur,
    sent,
    side = null,
    onthread,
    idPrefix = "talk",
  }: {
    full: boolean;
    chatId: number | null;
    title: string;
    ready: boolean;
    composing: boolean;
    onfocus: () => void;
    onblur: () => void;
    sent: (command?: boolean) => Promise<void>;
    /** In a side thread of the DM: the thread written in, or the message the first message starts one from. */
    side?: { thread: number | null; from: number | null } | null;
    /** The first message made the side thread: its id. */
    onthread?: (thread: number) => void;
    /** Two composers can be on screen (the chat and a side thread): each names its fields apart. */
    idPrefix?: string;
  } = $props();

  let sending = $state(false);
  const where = untrack(() => (side ? `:side${side.thread ?? `from${side.from}`}` : ""));
  const key = untrack(() => String(chatId ?? "dm") + where);
  let draft = $state(drafts.get(`${key}:message`) ?? "");
  let note = $state(drafts.get(`${key}:note`) ?? "");
  $effect(() => {
    drafts.set(`${key}:message`, draft);
    drafts.set(`${key}:note`, note);
  });

  // One attachment at a time: a photo (Dom sees it as a photo) or any file, which goes to Telegram as a document and
  // lands in the workspace as one sent there does. The limits are the server's (dom/talk.py).
  type Attachment = { kind: "photo" | "file"; name: string; data: string; mime: string };
  const LIMITS = { photo: 8_000_000, file: 20_000_000 } as const;
  let attachment = $state<Attachment | null>(null);
  let photoInput = $state<HTMLInputElement | null>(null);
  let fileInput = $state<HTMLInputElement | null>(null);
  let failedAttach = $state("");
  let reading = $state(false);
  let picks = 0;

  async function submit() {
    const text = draft.trim();
    // To the owner's Telegram DM only from the DM's own conversation, once it has loaded.
    if ((!text && !attachment) || sending || reading || !ready || !full) return;
    sending = true;
    try {
      const body =
        attachment?.kind === "photo"
          ? { text, photo: attachment.data, mime: attachment.mime }
          : attachment
            ? { text, file: attachment.data, name: attachment.name }
            : { text };
      const to = side?.thread != null ? { thread: side.thread } : side?.from != null ? { side_from: side.from } : {};
      const res = await send<{ msg_id: number; command?: boolean; thread?: number | null }>("/api/talk/send", { ...body, ...to });
      draft = "";
      clearAttachment();
      if (side?.thread == null && res.thread != null) {
        onthread?.(res.thread);
        return;
      }
      await sent(res.command);
    } catch {
      // send() showed the server's reason; the draft stays so nothing is lost
    } finally {
      sending = false;
    }
  }

  // A note for Dom in another chat: an event in that chat's history, which only he reads.
  async function addNote() {
    const text = note.trim();
    if (!text || sending || !ready || full || chatId === null) return;
    sending = true;
    try {
      const done = await send<{ message: string }>("/api/talk/note", { chat_id: chatId, text });
      note = "";
      toast.show("ok", done.message);
      await sent();
    } catch {
      // send() showed the server's reason; the note stays so nothing is lost
    } finally {
      sending = false;
    }
  }

  const onEnter = (action: () => void) => (event: KeyboardEvent) => {
    if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
      event.preventDefault();
      action();
    }
  };

  function pick(kind: Attachment["kind"], event: Event) {
    const input = event.currentTarget as HTMLInputElement;
    const file = input.files?.[0];
    input.value = ""; // the same file can be chosen again after it is removed
    if (!file) return;
    // Any pick replaces what was attached or still being read, even one that is then refused for its size.
    clearAttachment();
    if (file.size > LIMITS[kind]) {
      failedAttach = `That ${kind} is over ${LIMITS[kind] / 1_000_000} MB.`;
      return;
    }
    if (!file.size) {
      failedAttach = "That file is empty.";
      return;
    }
    failedAttach = "";
    // Nothing is attached until this file is read, and a read that finishes after another pick (or a remove) is
    // dropped, so Send can never carry the previous file.
    const pick = ++picks;
    reading = true;
    const reader = new FileReader();
    reader.onload = () => {
      if (pick !== picks) return;
      const url = String(reader.result);
      attachment = { kind, name: file.name, data: url.slice(url.indexOf(",") + 1), mime: file.type };
      reading = false;
    };
    reader.onerror = () => {
      if (pick !== picks) return;
      failedAttach = `Couldn't read that ${kind}. Choose it again.`;
      reading = false;
    };
    reader.readAsDataURL(file);
  }
  function clearAttachment() {
    picks += 1;
    attachment = null;
    reading = false;
  }

  const field =
    "field-sizing-content max-h-40 min-h-10 min-w-0 flex-1 resize-none rounded-lg border bg-raised px-3 py-2 text-body outline-none disabled:cursor-not-allowed disabled:opacity-60 placeholder:text-muted-foreground focus-visible:ring-3 focus-visible:ring-ring/50";
  const form = $derived(cn("border-t p-2.5 sm:p-3", !composing && "pb-[max(0.625rem,env(safe-area-inset-bottom))]"));
</script>

{#if full}
  <form
    class={form}
    onsubmit={(event) => {
      event.preventDefault();
      submit();
    }}
  >
    {#if attachment}
      {@const Icon = attachment.kind === "photo" ? ImagePlus : Paperclip}
      <div class="mb-2 flex items-center gap-2">
        <!-- No thumbnail: Dom's CSP allows images from its own address only, not blob: or data: URLs. -->
        <Icon class="size-5 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span class="min-w-0 flex-1 truncate text-meta text-muted-foreground">Attached {attachment.name}</span>
        <IconButton label={`Remove the ${attachment.kind}`} icon={X} onclick={clearAttachment} />
      </div>
    {/if}
    {#if failedAttach}<p class="mb-2 text-meta text-status-failed" role="alert">{failedAttach}</p>{/if}
    <fieldset disabled={!ready} class="flex min-w-0 items-end gap-1 sm:gap-2">
      <input bind:this={photoInput} type="file" accept="image/jpeg,image/png,image/webp" class="sr-only" id={`${idPrefix}-photo`} tabindex="-1" aria-label="Photo to send" onchange={(event) => pick("photo", event)} />
      <input bind:this={fileInput} type="file" class="sr-only" id={`${idPrefix}-file`} tabindex="-1" aria-label="File to send" onchange={(event) => pick("file", event)} />
      <IconButton label="Attach a photo" icon={ImagePlus} onclick={() => photoInput?.click()} variant="ghost" size="icon" />
      <IconButton label="Attach a file" icon={Paperclip} onclick={() => fileInput?.click()} variant="ghost" size="icon" />
      <label for={`${idPrefix}-draft`} class="sr-only">{side ? "Message to Dom in this side thread" : "Message to Dom"}</label>
      <textarea id={`${idPrefix}-draft`} bind:value={draft} onkeydown={onEnter(submit)} {onfocus} {onblur} rows="1" maxlength="4000" placeholder={side ? "Reply in this side thread" : "Message Dom"} class={field}></textarea>
      <!-- Pressing Send keeps the draft's focus, so a phone's keyboard stays up and the card doesn't resize under the tap. -->
      <IconButton label={sending ? "Sending…" : "Send"} shortcut="Enter" icon={SendIcon} type="submit" onmousedown={(event: MouseEvent) => event.preventDefault()} disabled={!ready || sending || reading || (!draft.trim() && !attachment)} variant="default" size="icon" />
    </fieldset>
  </form>
{:else}
  <!-- Another chat: no message goes there from here. A note joins its context for Dom's next turn there. -->
  <form
    class={form}
    onsubmit={(event) => {
      event.preventDefault();
      addNote();
    }}
  >
    <fieldset disabled={!ready} class="flex min-w-0 items-end gap-1 sm:gap-2">
      <label for={`${idPrefix}-note`} class="sr-only">Note for Dom in {title}</label>
      <textarea id={`${idPrefix}-note`} bind:value={note} onkeydown={onEnter(addNote)} {onfocus} {onblur} rows="1" maxlength="500" placeholder="A note only Dom sees" class={cn(field, "border-dashed")}></textarea>
      <IconButton label={sending ? "Adding…" : "Add the note"} shortcut="Enter" icon={NotebookPen} type="submit" onmousedown={(event: MouseEvent) => event.preventDefault()} disabled={!ready || sending || !note.trim()} variant="default" size="icon" />
    </fieldset>
  </form>
{/if}
