- **No decisions model is treated like one that is down.** With the leak check on but no decisions model set up, a
  network plugin call is held and the plugin is told to try again later, a post from a plugin page is held, and media,
  decided follow-ups and news are held, just as when the model doesn't answer. Ordinary replies still get the local
  backup check.
- **Reworded news must mean the same.** When a gist of news quoted the message and Dom reworded it, a rewording that
  only reused the same words was accepted, so "Bob beat Alice" could stand for "Alice beat Bob". The decisions model
  now has to be confident the rewording says exactly the same thing; with no answer, the news is not passed on.
