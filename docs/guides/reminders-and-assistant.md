# Reminders and assistant mode

Set reminders from your DM with Dom and use assistant mode for a morning plan and an evening wrap-up.

## Assistant mode

Off by default. Turn it on with `/assistant on` in the owner DM or in Settings → What Dom may do → Assistant; it
applies at once, with no restart. On, Dom keeps your day in view, in your DM only:

- A **morning plan** (`[assistant] morning`, default `08:00`) with today's calendar, the reminders due today, your
  active goals, the weather and any holiday, and an **evening wrap-up** (`evening`, default `21:30`) with how the day
  went, what was missed, what is due tomorrow and a short check-in on anything left open. Each time is in your
  `timezone`; an empty time turns that message off. The calendar is included only while Google is connected and
  Calendar read is on ([Google](../guides/google.md)).
- Each message is one text-only chat-model call in Dom's voice (no tools, media, stickers or GIFs), sent as a normal DM
  message. It goes out once a day, restarts included, and late only within three hours of its time. A restart while it
  is being written means it is written again inside that window; once sending has begun it is never sent again. It is composed and
  sent in your DM's turn, so it never overlaps one of your own turns, and it holds back if you write meanwhile. A
  message waits while Dom is asleep (and is sent when Dom wakes, inside that window) but not while Dom is offline: like an opener, it brings Dom online. It covers the day it was
  scheduled for, even when it goes out just after midnight. With nothing worth saying Dom sends nothing and no model
  is called. The call counts as background work (the monthly cap and the area limits apply,
  not the daily cap) and shows as **Assistant** in Usage. A message held back by a cap is not retried that day.
- **Follow-through:** in your DM Dom is also shown reminders due within a day or overdue and goals with no update for
  a week, and may check in on them when it fits. An item counts as raised only once a delivered reply mentions it, and
  is then left out for the rest of the day.

Settings shows both times and, for each message, when it was last sent or why not. When assistant mode is off, the morning plan and evening wrap-up stop.
Nothing from assistant mode reaches groups or friends' DMs. Booking is separate: see [Booking within your windows](../guides/google.md#booking-within-your-windows).

## Promises about later

A line such as "I'll let you know when they reply", "I'll keep an eye on the price" or "I'll tell Rowan" only goes out
when something will really do it:

| Said | What has to be behind it |
|---|---|
| He'll remind or ping you | A reminder that matches what was said, its time and any weekday. It can't wait for something to happen |
| He'll bring you news | A desktop task, for how that task ends and nothing it wasn't asked to do. A reminder you asked about, at its time |
| He'll tell you a friend's answer | A question with answer buttons to that friend, filed this turn. While it waits on a card, only as something that follows your yes |
| He'll watch or chase something | A scheduled job that is running, or one on a card for your yes if he says it starts then |
| He'll tell someone | A message this turn queued, or a note to you from another chat |

A goal, a plan in a chat, a failed call or a receipt for something else does not count. Dom is asked to say it again
once. If the promise is still there, that sentence is replaced with what is true, such as "i can't watch for that or
come back to you on my own", with the offer of a reminder in your DM. Lines of support ("I'm here", "I'll be rooting
for you") and offers ("want me to remind you?") are left alone. This reads English only.

When a one-off reminder is refused because its text or time is missing, Dom gets one correction that can only create
a reminder, and otherwise asks you. A reminder he has just set is not cancelled and set again unless you ask him to
call something off.

## When a reminder arrives

Dom sets a timer for the next reminder or retry. Creating, approving or moving a reminder updates the timer.
If two reminders are close together and the first takes longer to phrase or Telegram delays it, the second
can arrive first. Quiet hours still apply. Dom checks again within a minute when quiet hours end.

## Changing a time or a goal date

Reply to Dom's message about one reminder, such as a repeating reminder when it goes off or his "moved it to 6pm", and
give the new time: "make it 6pm tomorrow". Its words, repeat, importance and goal stay as they are, and a repeating one
goes on from the new time. Reply to his message about a change to one goal to give that goal a new target date; its
one-off reminders move with it once. You can also name one without a reply, by its whole wording beside a word such as
"move", or by its id.

Dom's code picks the reminder or goal from your message, so the model only fills in the time. This needs exactly one
match. If your message fits two, ask for the list and use the ID. A question about when a named reminder or goal
is due keeps the change tools off for that request. Before Dom saves, he checks for edits, deletions and follow-up
messages and checks that nothing about the reminder or goal has changed.
If something has, he changes nothing and tells you. One message makes one change, so send another to move it again. A
one-off reminder that has already gone off can't be moved: ask for a new one.

## Reminders that read like instructions

A reminder is sent word for word, so text that reads like an instruction for Dom, such as "every morning send me a
brief of the news", is not sent. When it comes due Dom takes it out of the active reminders and asks you in
**Waiting for you** and your DM: **Send as written** brings the same reminder back and keeps sending those words,
**Make it a job** (with scheduled jobs on) opens a job card to review, and **Dismiss** drops it. This covers reminders
saved before the check existed. An imported card that reads this way shows the same warning before you approve it, and
Dom is refused if he tries to save such text himself. The check is a fixed rule with no model, so it can miss unusual
wording or hold a note you meant literally.

## Scheduled jobs

A scheduled job is a small piece of work Dom does on a schedule and sends to your DM, such as the weekday headlines at
08:00. Jobs are off until you turn them on, each job needs your approval after a preview, and Today → Jobs lists them.
[Configuration](../reference/configuration.md#scheduled-jobs) has the keys.

### Set it up

To pause or resume a job in your DM, use its exact title or ID, such as “Pause the Morning digest job” or
“Resume #j0123456789abcde”. If two jobs share a title, use the ID. Dom checks your request and the matching jobs
again when he saves the change. Asking about a job or listing jobs never changes its schedule.

After downtime, Dom considers the latest scheduled time for each active job. He can catch it up once within three hours.
After that, Jobs records it as missed. Earlier times from the outage are skipped. Jobs also shows whether an interrupted
run continued, Telegram confirmed delivery, or the outcome is uncertain. A run with an uncertain outcome stays in
history without repeating the work or sending its result again.

**Settings → Setup → Scheduled jobs**, or `dom setup <home> jobs`, does two things. It checks what jobs need, which is
Jev answering and a web search route that returns results; set up Models and Search first if one is missing. Then it
turns jobs on with their budgets: the daily budget (previews count toward it) and the per-run budget, each an amount in
USD or `unlimited`. The terminal never writes a job into your database. In the dashboard, three starting points
(weekday headlines, a currency rate that only speaks when it moves more than 1%, and a stretch nudge) can be added as
cards in **Waiting for you**, where you preview and approve them. Dom waits until he's awake for a job set in his sleep
hours. Nothing is needed outside Dom. If a job pauses or its budget is 0, `dom doctor` says so:
[jobs.prereq](troubleshooting.md#jobs.prereq) and [jobs.budget](troubleshooting.md#jobs.budget).

## Skills, reminders and history cleanup

Approved skills live under `<home>/skills/<name>/SKILL.md`. On the dashboard's
Today → Own work page or with `/skills`, the owner can retire a skill (its files stay on
disk, Dom stops listing or using it, and it stays retired across approved edits
until explicitly restored) or delete it. To schedule a reminder, ask Dom in your DM, for example
"remind me to stretch at 9pm". A task such as "to stretch" or timing such as "at 9pm" marks it
as a scheduling request. If the tool hasn't succeeded, Dom gets one more chance to schedule the
reminder or ask for missing details. Check, cancel or delete reminders on the dashboard's Reminders page or via
`/reminders`. The page groups them as upcoming, repeating, done and cancelled; you can select several to cancel,
reinstate or delete them at once, and reinstate a done or cancelled one. A reinstated reminder keeps its time when that
is still ahead, a repeating one picks up at its next time, and a one-off whose time has passed asks you for a new one.
A repeating reminder whose time falls in the hour skipped when clocks go forward fires at the first valid time that
day and is back at its own time the next day.
A reminder Dom held for your review stays with its card under Waiting for you. Finished desktop tasks,
finished self-directed tasks (with their saved screenshots) and settled
approval cards can be deleted from their dashboard pages and via `/tasks`,
`/ownwork` and `/proposals`. Every delete moves the item's files and writes its
database rows into `<backups>/deleted/<UTC time>-<kind>-<name or id>/` (pruned
after 30 days or 50 entries), refuses if the item is active or changed since
confirmation, and records an owner event in the owner DM history.
