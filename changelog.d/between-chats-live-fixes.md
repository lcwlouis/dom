- **Follow-ups from a group reach the friend's DM.** Dom now asks the classifier whether a check-in fits in the
  friend's own DM when that is where it would go. Before, it asked about the group, so the classifier was unsure and
  most of these were dropped.
- **A check-in that may just be early waits.** When the classifier can't tell whether now or later is right (say, an
  hour after a class started), Dom looks again about 6 hours later instead of dropping it, once only and never past
  the day it would have expired anyway. It still needs the same confident yes to go ahead.
- **Whether something is news counts at 0.65.** News is passed on when the classifier is fairly sure it is news (0.65,
  as for pings and follow-ups). Whether it was meant to stay in the group, who it goes to and how sensitive it is still
  need 0.8, and every piece of news still goes on a card for you to approve.
- **News that repeats someone's words gets one rewrite.** Six words in a row copied from a message still always count
  as a quote. When news is dropped for that, Dom restates the one line once, using only its own words, and checks it
  again in full; a restatement with any new word or number, or one that still quotes, stays dropped.
- **Fewer false "sensitive" words.** A date ("5 March", "March 5th", "March 2027"), "phone charging",
  "charging my phone", "fast food" and "did you hear" no longer count as sensitive. "In March" and "March 5" still
  do, since they could be a march ("we march 5 miles"). Any other use of those words still does ("the march on Saturday", "charging me",
  "a breast screen", "going to fast tomorrow"). As you decided, "ill" (usually "I'll") and "wake" alone no longer
  count; "I'm ill", "feeling ill", "been ill", "seriously ill", "the wake", "a wake for" and the like still do, while
  "ill clear my desk" and "wake me up" don't.
- **More asks reach you.** A friend asking Dom to check with you ("can u check if he saw my text"), or asking what you
  want, now pings you.
- **Your answer to a friend's DM gets back to them.** When you answer an ask from a friend's DM, Dom is now told that
  chat's ID and the friend's name. Before, he could pick the wrong chat and your answer never arrived.
