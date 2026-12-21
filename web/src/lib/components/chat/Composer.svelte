<script lang="ts">
  import * as DropdownMenu from "$lib/components/ui/dropdown-menu";
  import ImagePlus from "@lucide/svelte/icons/image-plus";
  import NotebookPen from "@lucide/svelte/icons/notebook-pen";
  import Paperclip from "@lucide/svelte/icons/paperclip";
  import SendIcon from "@lucide/svelte/icons/send";
  import X from "@lucide/svelte/icons/x";
  import { onMount, untrack } from "svelte";
  import type { Card } from "$lib/components/artifacts/artifacts";
  import { ApiError, send } from "$lib/api";
  import IconButton from "$lib/components/kit/IconButton.svelte";
  import { Button } from "$lib/components/ui/button";
  import { useLookScope } from "$lib/look.svelte";
  import { toast } from "$lib/toast.svelte";
  import { cn } from "$lib/utils";
  import { destinationLabel, draftKey, drafts, type Attachment, type Purpose, type SendError, type Submission } from "./drafts";

  // The conversation's composer. In your DM it is your own message to Dom, the same as typing it in Telegram (with a
  // photo or a file, POST /api/talk/send). In any other chat nothing goes to the chat from here: it adds a note to that
  // chat's context, which Dom reads on his next turn there and nobody in the chat sees (POST /api/talk/note). The two
  // never share a handler: a note can't become a message.
  //
  // What is being written is kept in the page's draft book (drafts.ts), by destination, so switching chats and back
  // never loses it. Sending locks the destination; the answer clears only what was sent, and a failure keeps it.
  let {
    revision = $bindable(null),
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
    owner = undefined,
    blocked = "",
    recheck,
  }: {
    revision?: Card | null;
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
    /** The new look: the signed-in owner (their DM's id), part of every draft's key. */
    owner?: number;
    /** The new look: why nothing can be sent from here now (the chat or the thread's message is gone). The draft stays. */
    blocked?: string;
    /** The new look: read the conversation again, after a send whose answer was lost. */
    recheck?: (requestId?: string) => Promise<number | null>;
  } = $props();

  const look = useLookScope();
  const fresh = $derived(look() === "new");

  // Where this composer writes, fixed for its life: the page mounts one per chat and side thread (Conversation).
  const where = untrack(() => (side ? `:side${side.thread ?? `from${side.from}`}` : ""));
  const lockedSide = untrack(() => (side ? { ...side } : null));
  const lockedChat = untrack(() => chatId);
  const keyed = untrack(() => owner);
  // The new look keys a draft by owner, chat, topic, thread or anchor, and purpose; the classic page keeps its keys.
  const keyFor = (purpose: Purpose) =>
    keyed === undefined
      ? `${lockedChat ?? "dm"}${where}:${purpose === "note" ? "note" : "message"}`
      : draftKey({ owner: keyed, chat: lockedChat ?? keyed, thread: lockedSide?.thread, anchor: lockedSide?.from, purpose });
  const messagePurpose: Purpose = untrack(() => (side ? "side" : "message"));
  const messageKey = keyFor(messagePurpose);
  const noteKey = keyFor("note");
  const to = (purpose: Purpose) => destinationLabel(purpose, untrack(() => title));

  // Every keystroke goes to the book at once, so an answer arriving between two never works from an older draft.
  let draft = $state(drafts.text(messageKey));
  let note = $state(drafts.text(noteKey));
  const writeDraft = (value: string) => drafts.setText(messageKey, (draft = value));
  const writeNote = (value: string) => drafts.setText(noteKey, (note = value));

  // One attachment at a time: a photo (Dom sees it as a photo) or any file, which goes to Telegram as a document and
  // lands in the workspace as one sent there does. The limits are the server's (dom/talk.py). The new look keeps it
  // with the draft for this destination; the classic page lets it go with the chat.
  const LIMITS = { photo: 8_000_000, file: 20_000_000 } as const;
  let attachment = $state.raw<Attachment | null>(untrack(() => (fresh ? drafts.attachment(messageKey) : null)));
  function attach(value: Attachment | null) {
    attachment = value;
    if (fresh) drafts.setAttachment(messageKey, value);
  }
  let photoInput = $state<HTMLInputElement | null>(null);
  let fileInput = $state<HTMLInputElement | null>(null);
  let failedAttach = $state("");
  let reading = $state(false);
  let picks = 0;
  let activeReader: FileReader | null = null;

  // A send to this destination still out (perhaps from before a switch), and what became of the last one.
  let pending = $state.raw<Submission | null>(drafts.pending(messageKey) ?? drafts.pending(noteKey));
  let failure = $state.raw<SendError | null>(drafts.error(messageKey) ?? drafts.error(noteKey));
  let done = $state("");
  const sending = $derived(pending !== null);

  let alive = true;
  onMount(() => () => {
    alive = false;
    activeReader?.abort();
    // The classic page lets an attachment go with its chat: the book keeps none for it.
    if (!fresh && !drafts.pending(messageKey)) drafts.setAttachment(messageKey, null);
  });

  /** The book changed under this composer (an answer to a send from before a switch): show what it holds now. */
  function reread() {
    if (!alive) return;
    draft = drafts.text(messageKey);
    note = drafts.text(noteKey);
    if (fresh) attachment = drafts.attachment(messageKey);
    pending = drafts.pending(messageKey) ?? drafts.pending(noteKey);
    failure = drafts.error(messageKey) ?? drafts.error(noteKey);
  }
  onMount(() => drafts.listen((key, thread) => {
    if (key === null || key === messageKey || key === noteKey) reread();
    if (key === messageKey && thread !== undefined) onthread?.(thread);
  }));

  const reason = (error: unknown) => (error instanceof Error ? error.message : "Something went wrong.");

  async function submit() {
    // To the owner's Telegram DM only from the DM's own conversation, once it has loaded.
    if (reading || !ready || !full || blocked) return;
    drafts.setText(messageKey, draft);
    drafts.setAttachment(messageKey, attachment);
    const submission = drafts.submit(messageKey, to(messagePurpose), fresh && lockedSide?.from != null);
    if (!submission) return;
    pending = submission;
    failure = null;
    done = "";
    const body =
      submission.attachment?.kind === "photo"
        ? { text: submission.text, photo: submission.attachment.data, mime: submission.attachment.mime }
        : submission.attachment
          ? { text: submission.text, file: submission.attachment.data, name: submission.attachment.name }
          : { text: submission.text };
    const target = lockedSide?.thread != null ? { thread: lockedSide.thread } : lockedSide?.from != null ? { side_from: lockedSide.from, request_id: submission.requestId } : {};
    const selected = revision;
    const artifact = selected ? { artifact_id: selected.id, artifact_version: selected.version } : {};
    let res: { command?: boolean; thread?: number | null };
    try {
      res = await send("/api/talk/send", { ...body, ...target, ...artifact }, { quiet: fresh });
    } catch (error) {
      // The draft stays so nothing is lost; a lost answer is never sent again by itself.
      if (keyed === undefined) drafts.setAttachment(messageKey, null);
      const lost = error instanceof ApiError && error.lost;
      // Keep this submission locked while resolving its receipt. A recovered
      // acknowledgement follows the normal path, including any later typing.
      const thread = lost && submission.requestId ? await recheck?.(submission.requestId) : null;
      if (thread == null) {
        drafts.fail(submission, reason(error), lost);
        if (lost && !submission.requestId) await recheck?.();
        return;
      }
      res = { thread };
    }
    const carried = submission.attachment !== null && attachment === submission.attachment;
    drafts.acknowledge(submission);
    if (lockedSide?.from != null && res.thread != null) {
      const thread = res.thread;
      const threadKey = keyed === undefined
        ? `${lockedChat ?? "dm"}:side${thread}:message`
        : draftKey({ owner: keyed, chat: lockedChat ?? keyed, thread, purpose: "side" });
      // Only the composer currently showing this anchor should change the address.
      drafts.move(messageKey, threadKey, thread);
      return;
    }
    if (!alive) return;
    if (revision === selected) revision = null;
    if (carried) clearAttachment();
    done = `Sent to ${submission.to}.`;
    await sent(res.command);
  }

  // A note for Dom in another chat: an event in that chat's history, which only he reads.
  async function addNote() {
    if (!ready || full || lockedChat === null || blocked) return;
    drafts.setText(noteKey, note);
    const submission = drafts.submit(noteKey, to("note"));
    if (!submission) return;
    pending = submission;
    failure = null;
    done = "";
    let answer: { message: string };
    try {
      answer = await send<{ message: string }>("/api/talk/note", { chat_id: lockedChat, text: submission.text }, { quiet: fresh });
    } catch (error) {
      drafts.fail(submission, reason(error), error instanceof ApiError && error.lost);
      if (error instanceof ApiError && error.lost) await recheck?.();
      return;
    }
    drafts.acknowledge(submission);
    if (!fresh) toast.show("ok", answer.message);
    if (!alive) return;
    done = answer.message;
    await sent();
  }

  function retry() {
    if (full) submit();
    else addNote();
  }
  function dismiss() {
    drafts.dismiss(messageKey);
    drafts.dismiss(noteKey);
    failure = null;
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
    activeReader = reader;
    reader.onload = () => {
      if (!alive || pick !== picks) return;
      activeReader = null;
      const url = String(reader.result);
      attach({ kind, name: file.name, data: url.slice(url.indexOf(",") + 1), mime: file.type });
      reading = false;
    };
    reader.onerror = () => {
      if (!alive || pick !== picks) return;
      activeReader = null;
      failedAttach = `Couldn't read that ${kind}. Choose it again.`;
      reading = false;
    };
    reader.readAsDataURL(file);
  }
  function clearAttachment() {
    picks += 1;
    activeReader?.abort();
    activeReader = null;
    attach(null);
    reading = false;
  }

  const field =
    "field-sizing-content max-h-40 min-h-10 min-w-0 flex-1 resize-none rounded-lg border bg-raised px-3 py-2 text-body outline-none disabled:cursor-not-allowed disabled:opacity-60 placeholder:text-muted-foreground focus-visible:ring-3 focus-visible:ring-ring/50";
  const freshField =
    "field-sizing-content max-h-40 min-h-11 min-w-0 flex-1 resize-none border-0 bg-transparent px-2.5 py-2.5 text-body outline-none disabled:cursor-not-allowed disabled:opacity-60 placeholder:text-muted-foreground";
  const form = $derived(cn("border-t p-2.5 sm:p-3", !composing && "pb-[max(0.625rem,env(safe-area-inset-bottom))]"));
  const freshForm = $derived(cn("@container px-1 pt-2", composing ? "pb-1.5" : "pb-[max(0.5rem,env(safe-area-inset-bottom))]"));
  const hint = $derived(
    !full
      ? `Only Dom sees this, on his next turn in ${title}. Nothing is posted in the chat.`
      : side
        ? "Goes to your Telegram DM as a reply in this side thread."
        : "Goes to your Telegram DM with Dom, as if you typed it there.",
  );
</script>

{#if revision && full}
  <div class="flex items-center gap-2 border-t bg-tint px-3 py-1 text-meta">
    <span class="min-w-0 flex-1 truncate">Revising {revision.title} · v{revision.version}</span>
    <IconButton label="Remove artifact" icon={X} onclick={() => revision = null} />
  </div>
{/if}

{#snippet status()}
  <!-- What became of the last send here: polite while it goes and once it went, assertive when it didn't. -->
  <p class="sr-only" aria-live="polite" data-composer-status>{pending ? `Sending to ${pending.to}…` : done}</p>
  {#if failure}
    <div role="alert" class="mb-2 flex flex-wrap items-center gap-x-3 gap-y-1 rounded-xl border border-look-attention/50 bg-look-attention-tint px-3 py-2 text-meta text-look-attention-ink">
      <p class="min-w-0 flex-1 basis-60">
        {#if failure.lost}
          Dom's answer didn't arrive, so this may or may not have reached {failure.to}. Check the conversation before you send it again. Your draft is kept.
        {:else}
          Not sent to {failure.to}: {failure.message} Your draft is kept.
        {/if}
      </p>
      <span class="flex shrink-0 gap-1">
        <Button size="sm" variant="outline" disabled={!ready || !!blocked} onclick={retry}>{failure.lost ? "Send it again" : "Try again"}</Button>
        <Button size="sm" variant="ghost" onclick={dismiss}>Dismiss</Button>
      </span>
    </div>
  {/if}
  {#if blocked}
    <p class="mb-2 rounded-xl border border-dashed px-3 py-2 text-meta text-muted-foreground" data-composer-blocked>{blocked}</p>
  {/if}
{/snippet}

{#if fresh}
  <!-- The new look: the field and its button in one rounded box, and under it a line on where this goes. -->
  <form
    class={freshForm}
    data-composer={full ? messagePurpose : "note"}
    onsubmit={(event) => {
      event.preventDefault();
      if (full) submit();
      else addNote();
    }}
  >
    {@render status()}
    {#if full && attachment}
      {@const Icon = attachment.kind === "photo" ? ImagePlus : Paperclip}
      <div class="mb-2 flex items-center gap-2 px-1">
        <Icon class="size-5 shrink-0 text-muted-foreground" aria-hidden="true" />
        <span class="min-w-0 flex-1 truncate text-meta text-muted-foreground">Attached {attachment.name}</span>
        <IconButton label={`Remove the ${attachment.kind}`} icon={X} size="icon" onclick={clearAttachment} />
      </div>
    {/if}
    {#if failedAttach}<p class="mb-2 text-meta text-status-failed" role="alert">{failedAttach}</p>{/if}
    <fieldset
      disabled={!ready}
      class={cn("flex min-w-0 items-end gap-0.5 rounded-2xl border @max-xs:flex-wrap bg-surface p-1", !full && "border-dashed")}
    >
      {#if full}
        <input bind:this={photoInput} type="file" accept="image/jpeg,image/png,image/webp" class="sr-only" id={`${idPrefix}-photo`} tabindex="-1" aria-label="Photo to send" onchange={(event) => pick("photo", event)} />
        <input bind:this={fileInput} type="file" class="sr-only" id={`${idPrefix}-file`} tabindex="-1" aria-label="File to send" onchange={(event) => pick("file", event)} />
        <DropdownMenu.Root>
          <DropdownMenu.Trigger type="button" aria-label="Add attachment" class="grid size-11 shrink-0 place-items-center rounded-lg bg-raised text-signal-strong hover:bg-tint">
            <Paperclip class="size-5" aria-hidden="true" />
          </DropdownMenu.Trigger>
          <DropdownMenu.Content align="start" side="top">
            <DropdownMenu.Item class="min-h-11" onSelect={() => photoInput?.click()}><ImagePlus /> Send as photo</DropdownMenu.Item>
            <DropdownMenu.Item class="min-h-11" onSelect={() => fileInput?.click()}><Paperclip /> Send as original file</DropdownMenu.Item>
          </DropdownMenu.Content>
        </DropdownMenu.Root>
        <label for={`${idPrefix}-draft`} class="sr-only">{side ? "Message to Dom in this side thread" : "Message to Dom"}</label>
        <textarea
          id={`${idPrefix}-draft`}
          bind:value={() => draft, writeDraft}
          onkeydown={onEnter(submit)}
          {onfocus}
          {onblur}
          rows="1"
          maxlength="4000"
          aria-describedby={`${idPrefix}-hint`}
          placeholder={side ? "Reply in side thread…" : "Message Dom…"}
          class={cn(freshField, "@max-xs:order-first @max-xs:basis-full")}
        ></textarea>
        <IconButton
          label={sending ? "Sending…" : "Send"}
          shortcut="Enter"
          icon={SendIcon}
          type="submit"
          onmousedown={(event: MouseEvent) => event.preventDefault()}
          disabled={!ready || sending || reading || !!blocked || (!draft.trim() && !attachment)}
          variant="default"
          size="icon-lg"
          class="size-11 rounded-xl @max-xs:ml-auto"
        />
      {:else}
        <label for={`${idPrefix}-note`} class="sr-only">Private note for Dom in {title}</label>
        <textarea
          id={`${idPrefix}-note`}
          bind:value={() => note, writeNote}
          onkeydown={onEnter(addNote)}
          {onfocus}
          {onblur}
          rows="1"
          maxlength="500"
          aria-describedby={`${idPrefix}-hint`}
          placeholder="Private note for Dom…"
          class={freshField}
        ></textarea>
        <IconButton
          label={sending ? "Adding…" : "Add the note"}
          shortcut="Enter"
          icon={NotebookPen}
          type="submit"
          onmousedown={(event: MouseEvent) => event.preventDefault()}
          disabled={!ready || sending || !!blocked || !note.trim()}
          variant="default"
          size="icon-lg"
          class="size-11 rounded-xl"
        />
      {/if}
    </fieldset>
    <p id={`${idPrefix}-hint`} class="mt-1.5 px-1 wrap-anywhere text-caption text-muted-foreground">{hint}</p>
  </form>
{:else if full}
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
      <textarea id={`${idPrefix}-draft`} bind:value={() => draft, writeDraft} onkeydown={onEnter(submit)} {onfocus} {onblur} rows="1" maxlength="4000" placeholder={side ? "Reply in this side thread" : "Message Dom"} class={field}></textarea>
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
      <textarea id={`${idPrefix}-note`} bind:value={() => note, writeNote} onkeydown={onEnter(addNote)} {onfocus} {onblur} rows="1" maxlength="500" placeholder="A note only Dom sees" class={cn(field, "border-dashed")}></textarea>
      <IconButton label={sending ? "Adding…" : "Add the note"} shortcut="Enter" icon={NotebookPen} type="submit" onmousedown={(event: MouseEvent) => event.preventDefault()} disabled={!ready || sending || !note.trim()} variant="default" size="icon" />
    </fieldset>
  </form>
{/if}
