# Between chats

Dom lives in several chats at once. Three things connect them, the way a friend in several group chats would:

- **Pings.** When someone in a group or a friend's DM asks for you, Dom tells you in your DM, remembers that he did,
  and can pass your answer back.
- **Follow-ups.** Dom checks back on something a person told him ("how did the half-marathon go?"), in the chat
  where they said it.
- **Passing news on.** Dom notices news said in one group that someone in another chat would want to hear.

All three start in **Shadow**: Dom keeps doing what he did before and only logs what he would have done, so you can watch
him on **Today → Between chats** before you switch anything on. What leaves which chat, and what each check reads, is
in [Privacy: Between chats](../concepts/privacy.md#between-chats).

## Turn them on

Open **Settings → What Dom may do → When someone asks for you**. **Pings**, **Follow-ups** and **Passing news on**
each take Off, Shadow or On (`[between_chats] pings`, `follow_ups` and `pass_on` in
`config.toml`; see the [configuration reference](../reference/configuration.md#between-chats)).

- **Off.** Pings: only the short alert when someone mentions you by your handle or replies to one of your messages.
  Follow-ups: never.
- **Shadow** (the default). The same alert, and **Today → Between chats** lists each ask and each follow-up Dom
  would have made, marked as would-have. He sends nothing new.
- **On.** Dom does it, as below.

Each of these leans on Jev, the decisions model, to judge what someone asked, what is worth checking on and what is
news. When Jev can't be reached, Dom does nothing new and only the short alert goes out. While follow-ups are On or in
Shadow, a daily check also makes about 40 small Jev calls to see that his judgement still holds, so Shadow costs a
little too ([Privacy](../concepts/privacy.md#between-chats)).

## Pings

With pings on, Dom remembers each ask for a day. Asked again in the same chat, he says he already told you instead of
pinging you twice, and the ask closes when you write in that group yourself. He also notices an ask that doesn't name
you ("anyone know if he's coming?"), in a group or a friend's DM, and lets a reply to you that only chats with you go
by. Talking about you is not asking for you. While Dom is asleep in a chat (or offline in a friend's DM) he checks
only messages that name you, so an ask that doesn't name you is not noticed then. Anything Jev calls urgent reaches
you however unsure it is, since a ping goes only to you, except where you told Dom not to ping you: there only a
confident answer gets past your words.

The ping reads like a text from a friend ("Sam's asking in Trivia Night if you're still coming tonight"). Asks within
two minutes arrive as one message. Asks that come while your activity line says you are away wait for the time you
gave, and an urgent one comes at once.

**To answer**, reply to the ping, or just say the answer when it is clear which ask it is for. Dom passes it back to
that chat with the usual 30-second preview, and the ask closes. After it is sent the preview offers **Unsend** for 48
hours (Telegram's limit); people may already have read it.

## When a friend asks to keep something back

A friend or a group member can write "keep that between us" or "don't tell him about the interview". Dom then does
not carry it to you himself. You can still read that chat on the dashboard, including its search, and pings still
reach you.

- **Mixed messages.** "Tell Rowan yes for 7. Keep the interview between us" reaches you as the words asking to be
  passed on, quoted as written: `Sora in a DM with me asked me to pass this on: "tell Rowan yes for 7"`. If nothing
  says clearly what to pass on, no note is filed and Dom can ask them. Words meant for someone else ("tell Priya...")
  are not quoted to you.
- **Elsewhere.** For that chat, pings go as the fixed line. A note that repeats what was held is refused, no news is
  taken from those messages, and the day's public diary leaves a group out. This lasts 72 hours from the request, or
  until they ask for it to be passed on.
- **What Dom remembers.** What that person said between Dom's replies around the request, apart from what they asked
  to have passed on, is not read into memory notes, follow-ups, night noticings, memory check-ups or Dom's own search
  from your DM. Dom's reply to it is left out too, and so are later messages that use its words. Dom still sees it
  when answering in that chat.
- **Honest replies.** A note that is only queued is never called sent. Dom is also stopped from saying you cannot
  see the chat.

Code reads these requests from common English phrasings only. A request worded another way, or in another language, is
left to the model's judgement, and a later note about an older aside is matched by its words, so a rewording can slip
through. A request that comes after Dom has already noted or remembered something does not remove it from memory.

## Tell Dom what not to pass on

Say it in your DM: "stop pinging me from the book club", "never ping me about Sam", "don't ping me about polls".

- A plain rule (a chat or a person, never or ask me first) is kept exactly.
- A rule with reasons ("polls are never for me") is weighed when Jev judges whether someone is asking for you: a
  mention it may cover pings you only when Jev is sure someone still wants you.
- A rule about a chat or a person also holds for anything Dom drafts to them. He shows you a card first, and a
  "never" rule about everything there stops it. A rule you save while a message waits to go stops that message too.

The preview of an answer Dom is passing on also has **Don't do that**. It stops that message (or says it is too
late) and asks what to stop: **This chat** and **This person** make their next answers wait for your card, **Things
like this** makes every answer wait for it until you remove the rule, and **Never mind** saves nothing.

**Today → Between chats** lists your rules under **What you told Dom**, each with **Remove**. Under **What may be
passed on** every approved chat except your own DM has a switch, **Things said in "<chat>" may be passed on**, whether
or not the log shows a row for it: off, that chat's pings always come as the fixed line and are never put in Dom's
words, and no news from it is passed on. The log shows the newest 100 rows; **Show older** loads the next 100.

Rules come only from you. A turn that read outside content (a forward, a link's page) cannot add or remove one.

## Follow-ups

With follow-ups on, Dom asks in his own words: in his reply when he is already answering that very person there, or
otherwise as a reply to their message at a quiet moment. Before he asks, Jev looks again at anything said since he
decided.

- He checks back in the chat where it was said, with two exceptions for groups:
  - Something one-to-one said in a group (a job interview, a job change or application, an exam, waiting on exam,
    interview or application results) he checks back on only in that person's own DM with him, if you have approved
    it, never in the group and never woven into a reply there. With no approved DM he lets it go. There he says only
    the gist, never the group's name or who else was in it, and like anything he carries between chats you see it
    first in your DM: "Sending this to Sam in 30 s" with **Cancel** and **Don't do that** (a card when the leak check
    does not clear it), then **Unsend** once it has gone. **Don't do that** asks what to stop: checking back in that
    DM, with that person, or on things like it. If your queue for other chats is full, it is dropped, not kept. If the
    moment closes during the 30 seconds (quiet hours begin, or they write in the DM), nothing is sent and the follow-up
    waits for its next moment like any other, then Dom writes it again and shows it to you again.
  - Something sensitive said in a group (health, including any test or lab result, money trouble, a relationship or
    breakup, a death, religion, politics, legal matters, identity) he never checks back on, not even in their DM. A
    single sensitive word is enough: "how the interview went after the funeral" is about the funeral.
- At most once per person every 3 days, and never beyond the day's budget of messages he starts outside your DM
  (`between_chats.daily_budget`, 4 by default), which openers to groups and friends share. Nothing in quiet hours
  (`between_chats.quiet_hours`, 22:00 to 08:00 by default) or while he sleeps.
- One that falls more than 6 hours behind while Dom was down or Jev could not answer is skipped. One only waiting for
  a quiet moment (quiet hours, a busy chat, the day's budget) waits until it expires, 48 hours after it was due.
- On applies in every approved chat, whatever the openers' **Groups** and **Friends** switches say. To keep him from
  checking back in one chat, turn off **Dom may check back here** in that chat's info on Talk. For a job interview
  said in a group, that switch counts in both the group and the person's DM, and so does the group's **Things said in
  "<chat>" may be passed on**. "Stop checking in on
  Sam" in your DM makes a rule, like the ones for pings; for checking back only "never" is kept.
- How careful to be is Jev's own pick (plain, personal, delicate or sensitive), never less careful than the words
  say: a single sensitive word in the follow-up or the message it rests on still wins. When Jev is really unsure something
  said in a group is plain, it is treated as one-to-one: checked on only in their own DM, through your preview.
- Something forwarded, sent through an inline bot or quoted from another chat isn't the sender's own news, so Dom never
  checks back on it with them, and never passes it on.

Switching follow-ups back to **Shadow** or **Off**, or two failed daily checks of the classifier in a row, settles
anything he was about to ask as not sent. The daily check judges what Dom would actually do with Jev's answers: where
the follow-up would go (the same chat, their DM, or nowhere), and for plain things said in a group, that Jev did not
call them more careful than they are. After an upgrade, a run of failed checks left by the older version clears on its
own after the next passing check.

## When Dom texts first

[Openers](../reference/configuration.md#openers) are off until you switch them on. With them on, Dom looks for a reason
to write after a chat has been quiet for a while (45 minutes in a DM, 3 hours in a group), and only for something
coming up or something new, never to reopen talk that has ended.

**In a group he also waits for a natural moment**: the group usually talks around this hour (at least 5% of what people
there wrote in the past 14 days falls within an hour either side of it, out of at least 20 messages) and it has been
alive today (3 or more messages from people in the past 24 hours). At any other time he writes only about a dated plan
for today or tomorrow, or something someone asked to be reminded of, and Jev has to agree that it is one. Without Jev
set up he does not open a group then at all.

**Jev reads each opener before it goes**, with the last 20 messages there, who wrote each and how long ago. In a group it
goes only when Jev finds it clearly more likely than not to be about a plan or something new; an answer to old talk, a
remark that the chat is quiet, an empty check-in, or no answer from Jev means not now. In a DM it is dropped only when
Jev is sure of one of those. Goal check-ins and the cards for Dom's ideas are not screened.
`scripts/turn_report.py` counts the openers dropped, by reason.

**Told to be quiet, he stops.** For a week after Dom starts something in a chat, a message there that clearly tells him
to shut up or stop texting pauses openers in that chat for 3 days; said again, the 3 days start over. A forwarded
message doesn't count, nor does banter that carries on with him, nor in a group a remark made as a reply to someone else
or to a message Dom never saw. The pause covers openers only: he still answers, and reminders, goal check-ins,
follow-ups and idea cards go as before. **Today → Between chats** lists it under **Asked to be quiet** with **Let him
text first again**. This needs Jev.

## Tell Dom what you thought of a message he started

When Dom texts you first, checks back with you or checks in on a goal, two small buttons sit under his message:

- **Good**: he sees his last few openers you liked in that chat as examples when he next thinks of texting first there.
- **Not this**: he doesn't start on that topic in that chat again. He keeps to the last 30 you turned down there. He
  still talks about it when you or someone there brings it up. It changes no limit and no switch, and it stops nothing
  else. (Telling him to be quiet altogether is different: see [When Dom texts first](#when-dom-texts-first).) On a goal
  check-in, it turns that goal's check-ins off, which you can undo on the Goals page.

What he started in a group or a friend's DM is listed with the same two buttons on **Today → Between chats**, under
**Messages Dom started**. Only you see them. The list holds every message you rated, and the newest 12 you didn't. Tap a
chosen button there again to take it back. Topics you turned down stay on the list until you do, or until the message is
deleted or the chat forgotten; the others go after 30 days.

You can also just say it. For a week after Dom starts something, Jev checks each new message in that chat for someone
telling him to drop it, such as "enough with the weather". A clear yes counts as **Not this** for that chat, whoever said
it. The list shows their words, and you can take it back there. This needs Jev.

Jev checks each opener and follow-up as written, and what its photo or video shows, against the topics you turned down in
the chat it goes to. When he can't be reached, or isn't sure, Dom doesn't send it. A message already waiting to go is checked
again if you turn a topic down there meanwhile, unless you approve it after that. Without Jev set up, Dom filters out matching chat lines before drafting an opener and checks the wording of openers and
follow-ups against the topics you declined. This local word check can miss a paraphrase.

When Dom texts first, he can look things up but can't use an old message to schedule work or change a goal. A goal
check-in runs without tools. In a group or a friend's chat, the existing **Allow** option still lets him share an
approved plugin page when there are no topics to check.

## Passing news on

When Dom reads a group after it goes quiet, he may note at most two things said there that someone not following it
would want to hear: a plan, a change of plan, an invitation. Then he works out who may hear it:

- Only news said in an approved group. Never anything said in a DM, yours or a friend's, nothing sensitive, nothing
  with a link, handle or contact detail, and nothing someone there asked to keep quiet.
- A friend's DM only if that friend was in the group when it was said and has not spoken there since. Another group
  only on a card you approve. Never back to the group it came from, and never to your DM.
- Jev decides whether it is worth passing on, and to which of those chats, and only a confident yes counts.

In **Shadow** (the default) nothing is sent and no card is made: **Today → Between chats** shows "would have asked
you on a card to tell <chat>", at most two a day, with why. **On**, he drafts it in his own words and shows you a card
("Heard in <group>, from <person>"), at most two a day. It goes only when you approve it, and only if that person still
has not heard it there, nobody has asked since to keep it quiet, and passing on is still on. "Never pass on
what the book club says" in your DM makes a rule; for news only "never" is kept, and a chat's **Things said in
"<chat>" may be passed on** switch turned off keeps everything said there in that chat.

## What else crosses chats

- **Messages you ask Dom to send** to another chat go with a preview and an undo window, or on a card. See
  [Relays](groups-and-friends.md#relays).
- **What he was up to.** When a reply in a group or a friend's DM gives a line about what he did there, Dom keeps it
  as a note for 12 hours, which only your DM sees, so "what have you been up to?" gets a real answer.
- **Activity sharing** lets chats you choose hear one approved sentence about what you are doing. See
  [Activity sharing](activity-sharing.md).
