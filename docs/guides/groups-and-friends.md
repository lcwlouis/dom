# Groups and friends

Use this guide to choose which groups and friends can talk to Dom, and to send a message across chats from your DM.

When you need a time from your own mail, [ask from the group](google.md#ask-from-a-group). Dom checks
in private. You can tell him to share a specific deadline here or decide from the preview in your DM.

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
approved chats. See [Presence and openers in the configuration reference](../reference/configuration.md#presence), and
[When Dom texts first](between-chats.md#when-dom-texts-first) for when he picks his moment and how to tell him to stop.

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
he should, and otherwise reacts or stays out. When someone speaks to him directly, his share of the talk doesn't hold him back, so he nearly always answers. See
[How a reply is shaped](../reference/configuration.md#how-a-reply-is-shaped).

## One point, then he leaves it to you

Once Dom has spoken or reacted in a group, he yields for the next 10 minutes or the next 6 messages from people,
whichever ends first. He comes back for:

- a tag, a reply to one of his messages, or his name used to call him ("Dom, what time?" or "Dominic can you check",
  not "Dom would approve");
- a question from the person he just answered, or the first answer to something he asked;
- a correction or new request the decisions model is sure about.

Your own direct ask is always put to his chat model, even if the decisions model read it as needing no answer. It
does not carry over to anyone else's next message, and quiet hours, pauses, budgets, approvals and permissions still
apply.

A tag carries on through the same person's next messages; it lapses once someone else has taken over. The rest of a
split burst, sent while he was writing, does not get a second reply.

When nobody asked him, what he sends is one message: no reaction, sticker or GIF on top, and no second look after it
([think more](../reference/configuration.md#how-a-reply-is-shaped)).

Tell him to stop ("Dom, calm down", a tag with "stop", or a bare "enough" after he speaks) and he says nothing and
reacts to nothing for 30 minutes, until someone asks him for something. It also takes back what has not gone out yet:
the rest of his bubbles, a sticker, GIF or reaction, and voice notes or pictures still being made. A stop in one topic
does not touch another. Only a whole message counts, from a short list of phrases in a few languages, so another
wording is left to the models to read.

These limits and **keep quiet here** work even when the decisions model is down or not set up. Without it he cannot
tell a correction from chatter, so while he is yielding only a direct ask or an answer to his own question reaches him.
DMs are not affected.

## When someone asks for you

When someone in a group mentions you by your handle or replies to one of your messages, Dom sends you a short alert in
your DM, and in a group or a friend's DM he can send you a note in his own words. With **Pings** on, he also remembers
each ask, notices one that doesn't name you, writes the ping like a friend would, and passes your answer back to that
chat. With **Follow-ups** on, he checks back on something someone told him, in the chat where they said it (a job interview
or exam said in a group only in that person's own DM, after your preview). With
**Passing news on**, he notices news said in one group that someone who missed it would want to hear (in shadow only
for now; nothing from a DM is ever passed on). All three start in **Shadow**, where Dom only logs what he would have
done on **Today → Between chats**. See [Between chats](between-chats.md) to switch them on, answer a ping, and tell Dom
what not to pass on.

## Ask a friend one question

In your DM, ask Dom to check something with one approved friend and say when you need it by: "ask Sora if dinner on
Friday at 7 works, I need to know by 6pm". He drafts the message with **Yes**, **No**, **Maybe**, any other times you
gave him, and **Don't pass anything on** as buttons. It follows the same preview or card as any message to them.

Only the answer your friend taps comes back, or their reply to that message with exactly one of the answers. Anything
else they type is never passed on. A reply such as "yes, but don't mention my interview" sends nothing and adds a
**Send only “Yes”** button under the question, for them to tap if they want. Ask in your DM yourself: Dom can't start a
question on his own. Editing that request, or the friend blocking the bot, ends the wait; deleting the request
doesn't, because Telegram doesn't tell Dom. At the deadline you get one "No confirmed answer" note, worded the same
whether they didn't reply or chose not to say. If Telegram doesn't confirm the question went out, Dom tells you and
does not wait or try again. Stop a wait by telling Dom ("stop waiting on Sora"), with **Cancel** or **Unsend** on the
preview, or by refusing the card. The deadline is at most 14 days away.

## Relays

In your DM, put the name first, as in “Message Juniper: the rota is ready for Friday.” Dom checks the
destination against the approved chats you named before saving a draft. If two people go by Juniper, use
a unique handle. Mentioning a group in the text alone doesn't make it a recipient. This extra check needs
an explicit address like the example. Check the name on the preview, especially when using “him” or “them”.

Send `/relay <chat> <text>` in your DM using the approved group's exact title. With `cross_chat_auto_send` on and
the privacy check passed, Dom queues your exact text to send without an approval card. A draft Dom writes while answering you can go to
an approved group or friend's DM after an undo window. Cancel it from your DM or **Waiting for you**. Drafts
outside a reply, drafts that fail the check and drafts from a reply that read
[outside content](../concepts/privacy.md#outside-content) (web pages, mail, files) ask for approval, unless
[your own message asked for that send](../concepts/privacy.md#a-send-you-asked-for). See [Privacy](../concepts/privacy.md#between-chats).

With `ephemeral_replies` on, Dom can answer you privately in a group. Try “Dom, reply to me privately” or
“Dom, help me draft a text for my doctor.” Only you see the reply. If Dom is not a group administrator,
he sends it to your DM and explains why. When the setting is off, an explicit request like “DM me”
holds the reply back. You can still ask in your DM. Your original group message remains visible to the group.

For the limited status lines you can share with selected chats, see [Activity sharing](activity-sharing.md).
