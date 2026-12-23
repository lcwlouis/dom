- **Voice notes when your speech-to-text server is busy.** Dom now converts a voice note or a clip's sound to MP3
  before asking the media model. Telegram sends voice notes as Ogg, which some models refuse, so the fallback could
  fail on every real one. This needs `ffmpeg` on the machine Dom runs on.
- **A clearer self-test for voice notes.** When speech-to-text fails, the nightly check now tries the media model too.
  It warns when that works and fails only when nothing can hear a voice note.
