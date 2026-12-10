- **Follow-ups from a group reach the friend's DM.** Dom now asks the classifier whether a check-in fits in the
  friend's own DM when that is where it would go. Before, it asked about the group, so the classifier was unsure and
  most of these were dropped.
- **News gets passed on.** News is no longer refused as "quoting the message" just because it keeps a place or event
  name ("pit 12 at East Coast Park"); copying how someone put it is still refused. News also goes ahead at the same
  confidence as pings and follow-ups (0.65, not 0.8). How sensitive it is still needs 0.8, and every piece of news
  still goes on a card for you to approve.
- **Fewer false "sensitive" words.** "March" no longer counts as politics, and "hear", "fast", "screen", "charging" and
  "eating" no longer count as sensitive. An eating disorder still does, and so do the real sensitive words.
- **More asks reach you.** A friend asking Dom to check with you ("can u check if he saw my text"), or asking what you
  want, now pings you.
- **Your answer to a friend's DM gets back to them.** When you answer an ask from a friend's DM, Dom is now told that
  chat's ID and the friend's name. Before, he could pick the wrong chat and your answer never arrived.
