- **Plugin pages take friends' photos and PDFs (with `uploads = true`, off unless pages are on).** Dom's own picker
  above the page lets viewers add a JPEG, PNG or WebP photo or a PDF of up to 5 MB. Dom checks it by content and
  rebuilds it: images are re-encoded without EXIF, GPS or other metadata and scaled to 4096 px, and PDFs are rebuilt
  from their pages alone. A chat holds 10 MB per plugin, each viewer may add 5 an hour, and files go after 30 days.
  Uploads are seen only by that plugin's page in that chat, never by Dom, his model, memory, search, the plugin's code
  or backups. The page shows images as `data:` URLs and offers a PDF as a single-use download. Only the uploader can
  delete their own; the Plugins page has **Wipe uploads**; deleting the plugin or forgetting the chat deletes them too.
