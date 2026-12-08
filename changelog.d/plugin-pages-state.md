- **Shared pages keep state per chat and can post into their chat.** An offline storage plugin may now offer its tools
  and page in friends' DMs and groups: each chat gets its own 64 KB of storage, starting empty, and a call only ever
  gets the storage of the chat it came from (your DM and panels keep the plugin's existing blob; commands stay yours).
  Deleting the plugin deletes every chat's storage. A page with `send = true` can post a PNG, JPEG, PDF or CSV it made
  (up to 2 MB, with a caption of up to 200 characters) into its own chat, marked "From the … page", never naming the
  viewer and never anywhere else. Dom checks the file by its content, re-encodes images (no EXIF or other metadata),
  and holds it back, telling you, when the caption or the file's text matches a private note or the chat's leak check
  flags it or can't answer. At most 3 posts per viewer in 10 minutes and 10 per chat an hour.
