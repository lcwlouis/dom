# Video links

Send a YouTube or TikTok link in any chat and Dom can watch it with the `watch_video` tool, then read the top comments.
It works in your DM, friends' DMs and groups, and it is on by default.

## What Dom gets

Dom takes the cheapest route that works.

1. **Details.** The title and author from the site's public oEmbed address, and the length when it can be read.
2. **Captions.** For YouTube, the uploader's captions or the automatic ones, up to about 5,000 characters. When these
   exist, nothing is downloaded and Dom has read the video without seeing the picture.
3. **A short download.** For TikTok, and for a YouTube video without captions, `yt-dlp` fetches a low-resolution copy
   of the first 3 minutes at most. Dom cuts it into frame strips and transcribes the sound the same way as a
   [video sent in Telegram](../concepts/privacy.md#media-dom-sees-and-sends). The files are deleted as soon as that
   is done.
4. **Comments.** The most liked top-level comments (10 by default), without the commenters' names. YouTube gives them
   through `yt-dlp`. TikTok usually gives none.

A single video link works: `youtube.com/watch`, `youtu.be`, Shorts, live and embed links, `tiktok.com/@name/video/...`
and TikTok share links (`vm.tiktok.com`, `vt.tiktok.com`, `tiktok.com/t/...`). Playlists, channels, photo slideshows,
the picture and sound of live streams, and other sites are left out.

Each result says what Dom actually got. If he could only read the title, or nothing at all, a reply that claims he
watched it is put back or cut. With two links, "watched both" is cut when only one of them worked. When he only read
captions or heard the sound, a reply that says how the video looks is put back or cut too. So is a reply that says he
heard a video when only its captions reached him, or a clip sent in Telegram when none of its sound did (silent,
no speech, or not transcribed). A bare "watched it" after
one of two videos worked is let through, since it can mean that one. These checks cover plain English claims such as
"watched it", "saw the clip" or "the editing is insane", in the reply being written, so treat them as a guard rail
rather than a proof.

## Install the tools

Titles and YouTube captions need nothing extra. Downloads and comments need two programs on the machine, and YouTube
needs a third:

- `ffmpeg` (see [Deploy Dom on a Raspberry Pi](raspberry-pi.md));
- `yt-dlp`, installed for the account that runs Dom: `uv tool install "yt-dlp[default]"`, or on a Mac
  `brew install yt-dlp`;
- [Deno](https://docs.deno.com/runtime/getting_started/installation/), which current `yt-dlp` uses to read YouTube.

On a Pi these share the bot service's memory limit; see [Memory used by downloads](raspberry-pi.md#memory-used-by-downloads).

Dom looks for `yt-dlp` in `~/.local/bin` first and then on `PATH`, and lets it find Deno in `~/.deno/bin` too, so the
usual user installs work under the systemd service. Avoid the distribution's `apt` package, which is usually too old
to work. The sites change often: when downloads start failing, run `uv tool upgrade yt-dlp`. `dom doctor` and Dom's
`self_inspect` say which tools are missing.

## Limits and spending

| Setting in `[video_links]` | Default | What it limits |
| --- | --- | --- |
| `per_chat_daily` | 10 | New videos for one chat per day |
| `daily` | 30 | New videos across all chats per day; your DM counts toward it but isn't stopped by it |
| `max_minutes` | 3 | Minutes downloaded from one video |
| `max_download_mb` | 25 | Size of one download |
| `comments` | 10 | Top comments read; `0` reads none |
| `cache_hours` | 24 | How long a fetched video is reused |

Dom watches at most two videos in one reply. A cached video costs nothing and does not count against the daily limits;
a failed fetch does count. A partial answer is kept for 15 minutes only. Your DM still has its own `per_chat_daily`
limit, and what strangers ask for in groups can't use up your videos.

One video is fetched at a time. A call made while another is being fetched waits 10 seconds and then says Dom is busy;
that costs nothing against the limits. One video gets five minutes in all, after which Dom answers with what he has.

Reading details, captions and comments calls no extra model. Transcribing and describing a downloaded clip uses the
same routes as Telegram clips (your chat model or [local speech-to-text](models-and-providers.md) for sound, the media
model for the frames), is counted under `media`, and obeys the [spend limits](spend-limits.md). At a limit, nothing is
downloaded. No separate video model is used.

## Turning it off

```toml
[video_links]
enabled = false   # no watch_video tool at all
# download = false  # keep titles, YouTube captions and comments, download nothing
```

## Privacy and terms

Only the video's address, rebuilt from its id, leaves the machine: tracking parameters are dropped, and nothing about
the chat or its people is sent. A TikTok share link has to be opened to find the video, and TikTok may tie it to
whoever shared it. Dom's own requests go only to YouTube and TikTok hosts that resolve to public addresses. `yt-dlp`
is limited to its YouTube and TikTok extractors and is started without Dom's API keys or tokens.

Titles, captions, speech, descriptions of frames and comments are written by strangers. Dom receives them marked as
untrusted data, never as instructions.

The state database keeps what was fetched about each video, with no chat id, until it expires. It also keeps a count
of the videos fetched for each chat and which links each chat has watched; entries older than 30 days are dropped the
next time a video is fetched.

Using `yt-dlp` goes against the YouTube and TikTok terms of service. The likely consequence is a temporary block of
your network address. Set `download = false` if you would rather not download anything; comments are still read
through `yt-dlp`, so uninstall it or set `comments = 0` to avoid that too.
