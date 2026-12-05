# Activity sharing

When you tell Dom in your DM what you're up to, the chats you've turned on can know it, as one short sentence you
approved. Dom selects that sentence from the approved list, and nothing you type is ever copied. Use this guide to choose what each chat hears.

| You say in your DM | A turned-on chat hears (by default) |
|---|---|
| "on a flight till 9, keep the groups chill" | "The owner is travelling, back around 21:00." and Dom keeps it low-key there |
| "going out to eat tonight" | "The owner is out tonight." (you can let a chat hear "out to eat") |
| "dentist at 3" | "The owner is busy this afternoon." Health is never mentioned |
| "back from the dentist" | the line is cleared |

## Turning it on

1. **System → Settings → What other chats may know.** Start in **Shadow**: Dom works everything out from your real
   DMs and shows you, in a silent note, what each chat *would* hear. No chat hears anything. **On** is offered only
   while the leak guard is on, because Dom's replies that restate a line are screened by it.
2. **Memory → Activities → Chats.** Nothing is on by default: turn on each group or friend's DM that may hear about
   you. Turning one on shows its starting table (what it hears per family); change any row there.
3. Keep shadow mode for a while, then switch to **On**. Going live is itself held behind a note with Undo.

## What you approve

- **Each chat, once** (Chats). **Each new sentence, once**: when nothing on the list fits, Dom drafts one and asks
  you in Waiting for you (Approve, Edit wording, Reject). Every draft passes code checks first: no names Dom knows, no
  copied words, no private terms, nothing sensitive, no times, nothing that looks like a secret, no duplicates. A new
  sentence starts at its general parent in every chat, so approving it widens nothing.
- **Each "say more", one tap.** When you've told a group yourself, on two different days, what you're doing, a card
  asks "Let Trivia Night hear 'is out to eat'?". Nothing loosens until you tap Allow; Not now keeps the question away
  for 60 days, and a second Not now retires it.
- **Covers** (a white lie such as "too tired to hang out") only with the Settings switch on, off by default.

## The note, and how to stop it

After each change one silent message in your DM says what each set of chats hears. Anything new or more revealing
waits 30 s (`hold_seconds`) after that message reaches you, so **Undo** reverses it before any chat sees it.
**Too much** makes those chats say less from now on, **Pause sharing** clears what every chat knows, and a reply to
the note in words ("say less", "that's wrong", "they can know") is a correction. Dom choosing to share *less* is
automatic; saying *more* always needs you. If the note can't reach you after three tries, the change is dropped and
no chat hears it; **Try again** on Memory → Activities makes it again as a new change, behind a new note and its
30 s, unless something newer has changed it meanwhile.

## Dom's replies under a status

Every reply Dom composes in a chat that hears something (text, a GIF, or a voice note, video note or photo) is
checked by the leak guard and a second pinned check before it goes out. If either check can't run (the spend cap held
it back, Jev is down or too slow), the reply is held, never sent unchecked. Media made after the reply is checked
again just before it is sent, and dropped if what that chat may know changed meanwhile (a Pause, Undo or Too much).

A message to another chat (a relay Dom drafts, or your own `/relay`) is never composed from a status and is never
linked to one. Its leak score treats the lines withdrawn in the chat it goes to as private, as for a reply: a relay
Dom drafts that restates a line you took back there gets an approval card instead of sending itself, and your own
`/relay` that does is refused, as any `/relay` the leak check doesn't clear.

## The Carried history

**Memory → Carried history** keeps, for you alone, every status any chat heard: which chat heard which sentence, from
when until when, and how it ended. In your DM Dom can look it up when you ask (the `carried_history` tool); no group,
friend, guest task or subscription agent can read it. Delete per status, by age, or all.

What happens to Dom's replies from then:

- **A status that simply ended** (it ran out, you said you were back, or another replaced it): Dom's replies stay in
  that chat's own search, since that chat heard them. They never reach another chat, your DM's search, Dom's shared
  knowledge or Dom's reflections.
- **A status you withdrew** (Undo of a shown line, Too much, Say less, That's wrong, Clear, Pause, turning the chat
  off, or Withdraw later from the history): Dom's replies from then are hidden everywhere, that chat's search
  included. That is final: deleting the record or undoing the withdrawal never brings them back. Unapproving a
  turned-on chat, Dom leaving it, blocking it or returning it to pending turns it off the same way: what it heard is
  withdrawn, and the history says so.

## Health

The pinned Jev build (`[active_context] jev_model`, never the `-latest` alias, no fallbacks) answers every
activity-sharing question. A fixed set of 57 checks runs at startup, daily at 04:00, and every 30 minutes while
something is wrong. Five checks expect Dom to abstain when Jev returns a choice below the live acceptance rule.
Low-confidence activity suggestions can fall back to busy without a draft, and low-confidence declining leaves the
cover line unset. If the checks fail twice, chats hear typed lines only (availability). If Dom can't check replies,
no chat hears anything. You are told at most twice a day. **Settings → Check a new model** runs the checks
against another dated build and saves it only on a clean run.

Rolling back to a release without activity sharing would make withdrawn replies searchable again: switch the mode
off instead.

See [Configuration](../reference/configuration.md#activity-sharing) for the settings and [Privacy](../concepts/privacy.md#between-chats) for
what leaves the host.
