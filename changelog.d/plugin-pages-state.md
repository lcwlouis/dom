- **Shared pages keep state per chat and can post into their chat.** An offline storage plugin may now offer its tools
  and page in friends' DMs and groups: each chat gets its own 64 KB of storage, starting empty, and a call only ever
  gets the storage of the chat it came from (your DM and panels keep the plugin's existing blob; commands stay yours).
  Deleting the plugin deletes every chat's storage. A page with `send = true` can post a PNG, JPEG, PDF or CSV it made
  (up to 2 MB, with a caption of up to 200 characters) into its own chat, marked "From the … page", never naming the
  viewer and never anywhere else, and only after the viewer taps **Post** in Dom's own bar. Dom checks the file by its
  content and rebuilds it: images keep only their pixels (upright, no EXIF or other metadata), a PDF only its pages
  (no metadata, attachments, forms, links or scripts), and CSV formula cells become plain text. It's held back, and
  you're told, when the caption or any of the file's text matches a private note, or the chat's leak check flags it or
  can't answer. The caption makes no links or mentions, and your activity log says who posted. At most 3 posts per
  viewer in 10 minutes and 10 per chat an hour. Forgetting a chat forgets its plugin storage and shares. A PDF is read in a child process that is killed after 20 seconds, since a few KB
  can keep pypdf busy for hours, and its annotations are stripped before the rebuild, so nothing they pointed to
  (attachments, scripts) is carried into the new file.
