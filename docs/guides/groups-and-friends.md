# Groups and friends

Use this guide to choose which groups and friends can talk to Dom, and to send a message across chats from your DM.

## Approve a chat

When you add Dom to a group or someone new sends a DM, the chat starts pending. Use the buttons in your DM to
decide, or send `/pending` to get the pending cards again. Dom stays quiet in a pending chat. Use **Chats** on the
dashboard to see each chat's status and presence.

Turn off Group Privacy in BotFather before inviting the bot so it can receive ordinary messages, or make the bot
a group administrator. Bot-to-Bot Communication Mode in BotFather is optional. Dom limits bot-to-bot exchanges
and waits for a human message after reaching that limit. [Telegram bot settings](https://core.telegram.org/bots/features).

## Presence and conversation starters

Send `/wake` or `/sleep` in your DM for that chat, or include an approved chat ID to apply it there. Use
`/preset` to set a preset for one chat or for everywhere. Dom can start conversations when you enable openers
in `[openers]`; the owner DM, groups and friends' DMs have separate switches. Group and friend openers apply to
approved chats. See [Presence and openers in the configuration reference](../reference/configuration.md#presence).

## What Dom rereads in a group

In a group, Dom's prompt leaves out his older messages so he repeats his own jokes and bits less. Everyone else's
messages stay. When the chat's window is trimmed, only his last 4 remain
([`group_own_history`](../reference/configuration.md)), and what he says afterwards stays in view until the next trim,
or until three times that many of his messages are in view again. Starting the chat fresh or undoing it chooses again. Nothing is deleted: search and the memory pass still read every
message, and when someone replies to a hidden one, Dom sees how it began. DMs show his messages as before.

## How Dom fits each group

Dom reads how each group texts from its last two weeks (how long, emoji, shorthand, punctuation, stickers, and whether
it is lively or quiet right now) and is told about it, never told to copy it. He also keeps to his share of the talking:
when he has said well over his share in the last hour and nobody spoke to him, he replies only when he is very sure
he should, and otherwise reacts or stays out. Being addressed always gets an answer. See
[How a reply is shaped](../reference/configuration.md#how-a-reply-is-shaped).

## When someone asks for you

When someone in a group mentions you by your handle or replies to one of your messages, Dom sends you a short alert in
your DM, and in a group or a friend's DM he can send you a note in his own words. With **Pings** set to **On** in
**Settings → What Dom may do → When someone asks for you**, Dom also remembers each ask for a day: asked again in the same chat, he says he already
told you instead of pinging you twice, and the ask closes when you write in that group yourself. He also notices an
ask that does not name you ("anyone know if he's coming?"), in a group or a friend's DM, and lets a reply to you that
only chats with you go by. The ping reads like a text from a friend ("Sam's asking in Trivia Night if you're still
coming tonight"); asks within two minutes arrive as one message, asks that come while you said you are away wait for
the time you gave, and an urgent one comes at once. To answer, reply to the ping (or just say the answer, if it is
clear which ask it is for): Dom passes it back to that chat with the usual 30-second preview, and the ask closes. After it
is sent the preview offers **Unsend** for 48 hours. The default,
**Shadow**, keeps today's alert and only logs what Dom would have done. **Today → Between chats** lists every ask, where
it came from and what became of it.

Tell Dom what you want in your DM: "stop pinging me from the book club", "never ping me about Sam", or "don't ping me
about polls". A plain rule (a chat or a person, never or ask me first) is kept exactly. One with reasons ("polls are
never for me") is weighed when Jev judges whether someone is asking for you: a mention it may cover pings you only when
Jev is sure someone still wants you. A rule about a chat or a person also holds for anything Dom drafts to them: he
shows you a card first, and a "never" rule about everything there stops it. A rule you save while a message waits to go
stops that message too. The preview of an answer Dom is passing on also has **Don't do that**: it stops that message
(or says it is too late) and asks what to stop. **This chat** and **This person** make their next answers wait for your
card; **Things like this** makes every answer wait for it, until you remove the rule; **Never mind** saves nothing. **Today → Between chats** lists your rules
with **Remove**, and each chat has a switch, **Things said here may be passed on**: off, that chat's pings always come
as the fixed line and are never put in Dom's words.

**Follow-ups** (in the same settings) let Dom check back on something someone told him, like a friend would: "how did
the half-marathon go?". In **Shadow** (the default) Dom notes what he would check back on and when, and **Today →
Between chats** shows it; he sends nothing. **On**, he asks in his own words: in his reply when he is answering that
very person there, or otherwise as a reply to their message at a quiet moment. Before he asks, Jev looks again at
anything said since he decided. One that falls more than 6 hours behind while Dom was down or Jev could not answer
is skipped; one only waiting for a quiet moment (your quiet hours, a busy chat, the day's budget) waits until it
expires, 48 hours after it was due. He checks back in the chat where it was said, with two exceptions for groups.
Something one-to-one said in a group (a job interview, a job change or application, an exam, waiting on exam,
interview or application results) he checks back on only in that person's own DM with him, if you have approved it,
never in the group and never woven into a reply there; if you haven't, he lets it go rather than keep it for later. There he says only the gist, never
the group's name or who else was in it, and like anything he carries between chats you see it first in your DM:
"Sending this to Sam in 30 s" with **Cancel** and **Don't do that** (a card when the leak check does not clear it),
then **Unsend** once it has gone. **Don't do that** asks what to stop: checking back in that DM, with that person,
or on things like it. Something sensitive said in a group (health, including any test or lab result, money trouble,
a relationship or breakup, a death, religion, politics, legal matters, identity) he never checks back on, not even
in their DM. A single sensitive word in the message is enough: "how the interview went after the funeral" is
about the funeral. He checks back once per person every 3 days, and never beyond the day's budget of
4 messages he starts outside your DM, which openers to groups and friends share. On applies in every approved chat,
whatever the openers' **Groups** and **Friends** switches say; to keep him from checking back in one chat, turn off
**Dom may check back here** in that chat's info. For a job interview said in a group, that switch counts in both the
group and the person's DM: off in either, he does not ask, and neither does he when the group's **Things said here may
be passed on** is off. "Stop checking in on Sam" in your DM makes a rule, like the ones for
pings; for checking back only "never" is kept. Switching follow-ups back to **Shadow** or **Off**, or two failed daily
checks of the classifier, settles anything he was about to ask as not sent.

**Passing news on** (in the same settings) lets Dom notice news said in one group that someone in another chat would
want to hear. In **Shadow** (the default) he only shows on **Today → Between chats** what he would have asked you, on a
card, to pass on and to whom; nothing is sent. He never passes on anything said in a DM, anything sensitive, or anything
someone asked to keep quiet, and he only considers a friend who was in the group when it was said and has not spoken
there since. "Never pass on what the book club says" in your DM makes a rule; for news only "never" is kept, and a
chat's **Things said here may be passed on** switch turned off keeps everything said there in it.

## Relays

Send `/relay <chat> <text>` in your DM using the approved group's exact title. With `cross_chat_auto_send` on and
the privacy check passed, Dom queues your exact text to send without an approval card. A draft Dom writes while answering you can go to
an approved group or friend's DM after an undo window. Cancel it from your DM or **Waiting for you**. Drafts
outside a reply, drafts that fail the check and drafts from a reply that read
[outside content](../concepts/privacy.md#outside-content) (web pages, mail, files) ask for approval, unless
[your own message asked for that send](../concepts/privacy.md#a-send-you-asked-for). See [Privacy](../concepts/privacy.md#between-chats).

If you enable `ephemeral_replies`, Dom can send a group reply only you can see when the bot is a group
administrator. Without that permission, a private reply goes to your DM with a note explaining why.

For the limited status lines you can share with selected chats, see [Activity sharing](activity-sharing.md).
