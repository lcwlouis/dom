- **No decisions model is treated like one that is down.** With the leak check on but no decisions model set up, a
  network plugin call is held and the plugin is told to try again later, a post from a plugin page is held, and media,
  decided follow-ups and news are held, just as when the model doesn't answer. Ordinary replies still get the local
  backup check.
- **Reworded news must mean the same.** When a gist of news quoted the message and Dom reworded it, a rewording that
  only reused the same words was accepted, so "Bob beat Alice" could stand for "Alice beat Bob". The decisions model
  now has to be confident the rewording says exactly the same thing; with no answer, the news is not passed on.
- **A date with another year is another day.** After a reminder for a day that had passed was refused ("12 Dec
  2025"), Dom could still set it for 12 Dec 2026 as if you had named that day. The year you write now counts.
- **Idea cards count what the source counts.** A card's number must sit next to the same thing in what Dom read: "4
  of your ideas" isn't backed by "4 books and 7 ideas", and "one" and "two" count as numbers when they count
  something.
- **Editing a goal's text no longer undoes a date move.** A text-only edit made while the goal's date was being moved
  could put the old date back and move its reminders back with it.
- **The calendar says "tomorrow" the way Dom does.** Before 6 am, the agenda calls the day you wake up to "tomorrow"
  (and an event still in the night "tonight"), as the rest of Dom's day words do.
- **For you shows every waiting card.** Home counted at most 20 waiting cards and "Show more" stopped there; it now
  counts and opens all of them.
- **Dom never answers you with nothing.** A reply in your DM that was only a sticker no longer loses it to the sticker
  cooldown, and in a chat set to no stickers a reply that was only one says its emoji instead. When Dom is asked again
  to set a reminder and the second answer is empty or broken, his first answer goes out instead of only 👀.
- **A corrected date moves the plan's end too.** Dom's own note on a correction ("corrected 11 Dec 2026 from Thu 7
  Jan") no longer keeps a moved plan on its old end date, and a plan that also names another day moves by the day it
  was filed under.
- **A goal's check-in moves with it, and Dom says so only when it did.** Dom now links a check-in reminder to the goal
  it belongs to, moving a goal's date says exactly which reminders moved (or that none did), and a reply that says a
  reminder "slid along" with nothing behind it is cut.
- **A new goal can carry a note.** A note sent with a new goal becomes its first progress note instead of the goal
  being refused.
- **"No reminder on it" is no longer read as "you have no reminders".** Dom's confirmation of a new or moved goal that
  says it has no reminder now goes out as written, and a reply that has to be cut keeps what was done to the goal
  instead of turning into a reminder list you didn't ask for.
