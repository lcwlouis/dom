- **When the leak check can't run, plugins wait and replies get a backup check.** If the decisions model behind the
  leak check doesn't answer, or the spend rules keep the check from it, a network plugin call is no longer made
  unchecked: it is held, and the plugin is told to try again later. An ordinary reply in a group or a friend's DM still
  goes, but first a local check holds it, and tells you, if it copies six or more words in a row from one of your
  private notes or facts (lookalike letters, invisible characters and markdown marks don't hide a copy), contains
  something shaped like a password or key or one of this instance's secrets, or the secrets can't be read. With the
  leak check on but no decisions model set up, replies get the same local check.
