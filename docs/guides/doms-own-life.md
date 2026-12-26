# Dom's own life

Dom has a life of his own beside your chats: a journal, things he's into, reading he does by himself, and small
projects he builds. It grows from his own stream (his reading, the approved groups and his journal), never from you
adding to it. You can read all of it and switch any part off. With [layered memory](../concepts/memory.md#layered-memory),
**Library → Dom's life** shows it in one place; before the move, the **World** tab and the Memory page do.

## The nightly journal

In the hour before he sleeps, Dom writes one entry about one real thing from his day in `memory/JOURNAL.md`, and, if
you talked in your DM, one in `private/JOURNAL.md`. A quiet day may be one line. The public entry may mention what he
read on his own, after the same checks a search query gets. See
[The nightly journal](../reference/memory-files.md#the-nightly-journal).

Nothing in the journal becomes a fact about you. On **Dom's life**, **Copy to my page** on a journal line opens it in
an edit box so you can reword it as a fact about you, and **Save to my page** files your words on your page.

## What he's into

`memory/INTERESTS.md` holds what he's into lately (at most 5), the opinions he formed (at most 8) and the topics he
moved on from. Only the nightly journal changes it, and only from his own reading, the approved groups or his own
reflection. Each new line is checked first: no one he knows, nothing private, nothing that reads like an instruction,
and nothing you asked him to take up. "You should get into knitting" gets an answer in the chat and nothing is
written. An interest he doesn't touch for three weeks moves on by itself.

In conversation, every chat's turn note carries a line with two of his current interests. In your DM he may bring one
up; in groups and friends' DMs he only joins in if the chat gets there. At most once a week he may send you an
interest card about something he touched that week: **Let's do it** has him tell you about it from what he actually
read, and **Not now** means that topic never comes back as a card. When the card comes from a finished reading of his,
it [says what he found](#takes-jokes-and-discoveries) instead of offering to.

**Your control:** with layered memory, **Remove** a line on **Dom's life**. Its words are kept so it never comes
back. See
[Dom's interests](../reference/memory-files.md#doms-interests-memoryinterestsmd).

## Takes, jokes and discoveries

Three small things in conversations Dom is already part of. None adds a message, and each does nothing when in doubt.
`[dispatch] companion = false` in `config.toml` turns all three off.

- **His earlier take.** In your DM, when you are back on a subject he gave his own view on (more than half a day ago),
  he is reminded of that one message of his. He holds the view unless you give him a reason or something has changed,
  and says what changed his mind. It comes from what he said in your chat, never from his journal or his interests
  note, and the same one comes back at most once a week.
- **A shared joke.** Dom is normally asked to reword a phrase he has worn out. A name or bit that you have used too,
  and not only quoted back at him, is let through when he hasn't used it for three days. It ends after a month without
  you using it, rests after two of his that nobody picks up, and is dropped for good in that chat once someone asks him
  to stop. A joke never leaves the chat it was made in. In a group it works only when he is answering someone who
  shares it.
- **A discovery.** The weekly interest card says what he found in one reading of his own, in a couple of sentences that
  ask for nothing, with **Tell me more** and **Not this one** under it. It takes the card's place, so he writes first
  no more often. When a reading holds nothing worth telling, that week has no card. If it can't be drafted, you get the
  usual card.

The first two need a decisions model ([Jev](models-and-providers.md)), which decides whether the moment is right. They
send it the messages concerned: the new ones and the earlier ones of that chat and topic, with secrets masked.
Messages you deleted or asked him to forget are never read back. An older reply of his may repeat something forgotten,
so once you forget anything, or ask him to, or start a chat fresh, nothing said before then is brought back. Words like
"delete" or "remove" can count as asking. A voice note or other media among the messages he is answering keeps the
repeat check as it was.

## His places

With layered memory, **Dom's life → Places** lists only Dom's own places: the ones his life sheet names, that have
his reference photo, or that you added there. Your own places (your home, your work) are your pages in **Memory**, and a
photo can't be added to them, since a photo is what makes a place his. A place you add here is kept as his beside the
sheet, not on it, so no chat is told it on every turn: like his other places, it comes up when his routine names it.

## Things he noticed

After the journal, Dom may offer you a few things he noticed about your goals and your chats, as cards in your DM:
**Let's do it** sets the card's reminder, plans its Own work or has him follow up in your DM (anything for another chat
still asks you on a card), and **Not now** dismisses it and teaches him what you don't want. A tap either gets you help,
a question for the one thing he's missing (such as a reminder's time), or a plain "I couldn't finish it", which says
whether anything may already have changed. In that follow-up he only reads and searches, apart from the brief or
approval card the card is for, so ask him in a message for anything else. If Dom restarts in the middle, he picks up a
follow-up he hadn't started when the tap is under a day old. One he had started he doesn't repeat: he tells you. These are owner-only: they exist only in your DM and on your
dashboard ([Goals and noticings](../concepts/privacy.md#between-chats)).

When you keep asking him for something he can't do, on at least two different days in your DM, and a small plugin
could do it, one of those cards may offer to build that plugin: **Build it** starts the build (its card still waits
for your review; for a plugin that reads the web, the card lists up to three public sample pages the build saves for
its offline tests), **Not now** lets it come back after 30 days, and **Not that** keeps a like offer away for six
months. At most one a week, only with builds on and a desktop connected, and none while you have not written to him
for three days. The offer comes to your DM even with openers off (`[openers] enabled = false`): it is the only card
that does. One that never reached you and waited a week is dropped without counting as a no. Turn it off in **Settings → What Dom may do → Desktop → Pitch plugins** (`[plugins] pitches`), or tell Dom
to stop pitching plugins.

## Reading on his own

With a local desktop host and a decisions model, Dom may plan a small piece of reading each night: public sites,
found with search, with a time and step budget. Topics may come from the public notes, the approved groups and your DM
with him, but each must leave as a general public topic and pass a sensitive-topic check, and one that is there only
because you asked him to take it up is never planned. **Today → Own work** lists each task, and `/ownwork` lets you
cancel or delete them. Set `[self_work] enabled = false` to turn it off. See
[Self-directed work](desktop.md#self-directed-work).

## Build nights

Off by default. With `[self_work] build_nights = true`, a night's one task may instead be a build on one of his own
small projects in `projects/own/`, cut off from the internet, installing no packages, on the home model. Every build
night asks you first, on a **Build nights** card, and a night nobody approves never starts. Finished projects are kept
in the Library. See [Build nights](desktop.md#build-nights).
