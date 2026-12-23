- **A stuck speech server holds up one voice note, not each one.** When your speech-to-text server takes a voice note and
  never answers, Dom waits a minute for it, then hears the voice notes of the next minute with your media model straight
  away. A server that is simply off is still tried first each time, since that costs a few seconds. Without a media model,
  nothing changes.
