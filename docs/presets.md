# Presets and Dom's daily vibe

Presets are files in the instance's `presets/` folder (`name.md`, with optional `title`, `description`, `moods` and `traits` front matter and a short overlay). A chat uses, in order: its own preset, then the "Everywhere" setting, then the soul alone. Set them with `/preset` in the owner DM or on the dashboard Chats panel.

"Everywhere" can be a fixed preset, `None`, or **Auto (Dom picks daily)**:

- Each night, after he writes his journal, the preset for tomorrow is picked **in code from the mood he just wrote**, with no extra model call. A preset lists the journal moods it suits in its front matter, as `moods: [tired, bored]`; the pick is one of the presets that list tonight's mood, and one not worn in the last two days is preferred when several do. The reason is "you're feeling <mood> today". It takes effect from his wake-up time. The `assistant` preset is never picked: assistant mode is for tasks, not a vibe.
- If no preset lists the mood (or there was no mood), he wears `classic`. A preset **without** `moods` (one of your own, such as a joke preset) stays in the pick as a rare wildcard beside the matches: weight 0.5 against 6 for a match, so it turns up now and then and never takes over. Give it `moods` to put it in the table.
- Once per pick (so once a day) Dom may switch with the `switch_vibe` tool when a conversation clearly calls for it. The tool is offered only under Auto, does nothing in a chat that has its own preset, and each switch is logged as an owner event with its reason.
- A chat's own preset always wins over Auto. Choosing a fixed preset Everywhere locks it and Dom stops picking.
- The Chats panel shows the current vibe, Dom's reason, and whether Everywhere is Auto or locked. `self_inspect` and the prompt tell Dom which preset is his own pick.

## What the mood comes from

The mood is the one in the public journal entry Dom writes that night. The entry sees the group chats of the day, and a `<day>` block of counts and public facts only: how many chats were active, how many messages he read (the ones he had read by then, not those waiting unread), whether you wrote in one of those groups (never your DM), today's public holiday, the weather and the overnight headlines. An entry that repeats more than half of yesterday's words of five letters or more is asked for once more.

## Task mode (owner DM only)

For an important task in the owner's DM (planning, research, admin, or anything that uses reminders, web search or desktop tasks at length) Dom can put himself into the `assistant` preset with the `task_mode` tool. He says so in his own voice, and the preset applies from his next reply.

- It ends when Dom calls `task_mode` with `action=end`, or after 30 minutes without the owner writing (each owner message starts the 30 minutes again).
- It exists only in the owner's DM: the tool is not offered in any other chat, refuses a call that is not the owner's DM, and the stored state is ignored everywhere else. A preset pinned on the DM wins: task mode is refused there and, if the pin comes later, stops having any effect.
- It is separate from the daily vibe. It does not use up the once-a-day `switch_vibe`, does not change the day's pick, and when it ends the chat is back on the pick in force (or the locked preset). The state is one `kv` entry, `preset:task`.
- The Chats panel shows "Task mode: <reason>" on the owner's DM, `self_inspect` reports it, and starting and ending it are logged as owner events.
- The preset text sits in the prompt after the chat window, so entering and leaving task mode leave the cached window intact.

## Turning Auto on

Send `/preset`, tap **Everywhere**, then **Auto (Dom picks daily)**. Or choose **Auto (Dom picks daily)** in the Everywhere selector on the dashboard Chats panel. Turning it on picks a first preset from today's mood (or `classic`) if there is none from the last day.

To stop pinning a chat to a preset, choose "Same as everywhere" for it on the dashboard, or **None** in its `/preset` list.

Dom's picks are kept in the `kv` table under `preset:auto`: the last 30, each with its mood and who picked it. Home's vibe card lists the earlier picks of the last 7 days as a strip (today's is the card's headline), each with the mood it was picked for, or "switched" when Dom switched mid-day.

## The starter presets

A new home starts with `classic`, `assistant` and four mood presets, each a few lines of overlay you can edit:

| Preset | Suits moods | Voice |
| --- | --- | --- |
| `classic` | calm, content, relaxed, thoughtful | Dom's usual voice (no overlay) |
| `low-battery` | tired, bored, sad, lonely, wistful | fewer words, slower to joke, happy to listen |
| `hyped` | excited, cheerful, playful | more energy and quicker replies |
| `dry` | irritated, grumpy, quietly amused | deadpan, a little contrary, kind underneath |
| `heads-down` | restless, anxious, curious | distracted and brief |

At start Dom adds any starter preset that is missing from an existing home, once: the names he has added are kept in the `kv` entry `presets:seeded`, so **a preset you delete is never put back**. To remove one of the four new presets, delete its file in `presets/`. `classic` gains its `moods` only while it is still the unedited starter file; Dom never changes a file of yours by himself, so an edited `classic` (one with an `outfits:` line counts) is left alone. When Classic lists no moods, Home → Today's vibe shows **Add the moods** with an info icon that explains the change. The button inserts `moods: [calm, content, relaxed, thoughtful]` into `classic`'s front matter and leaves every other line exactly as it was. It refuses, and writes nothing, when `classic` already has a `moods:` line or its front matter can't be read; you can also add the line by hand.
