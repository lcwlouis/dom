# GIFs

The `gif` action can send a reaction GIF. Dom writes a short search query (at most 50
characters). Dom's code searches [KLIPY](https://klipy.com/developers), picks one result at random from
the first ten and sends it as a Telegram animation, after the bubbles and any sticker, in the same place
a sticker goes. The action is optional per turn, like stickers, and is not offered in a bot's final turn.

## Turning it on

1. Create a KLIPY account and an API key in the [partner panel](https://partner.klipy.com/api-keys).
   A new key is in testing mode, limited to 100 requests an hour. That is enough for one friend group.
   Unlimited use needs a production-access request in the same panel.
2. Put the key in the instance `.env` as `KLIPY_API_KEY=...`, then restart Dom.
3. Ask Dom about GIFs in your DM. `self_inspect` reports `gifs: on`.
4. Read the note about approval below before you rely on it.

With no key nothing changes: the action is not offered to the model and `self_inspect` says GIFs are off.

## Why KLIPY

Checked on 2026-11-20 against the providers' own documentation.

- **Tenor is gone.** Google closed new Tenor API keys on 2026-01-13 and shut the API down on
  2026-06-30 (reported by GIGAZINE, July 2026).
- **GIPHY** has a free beta key (100 calls an hour) and a `rating` filter, but its
  [endpoint docs](https://developers.giphy.com/docs/api/endpoint) say the search call must be made from
  the client side and the query must be the user's own words. Both rule out a bot that writes the query.
- **KLIPY** has a free test key (100 calls an hour, production access on request, per its
  [overview](https://klipy.com/api-overview)), a `content_filter` parameter (`off`, `low`, `medium`,
  `high`), a `format_filter` that returns only mp4, and a per-file `size` field. Its
  [GIF search](https://docs.klipy.com/gifs-api) answers with `data.data[].file.{md,sm}.mp4.{url,size}`.
- Imgur has no curated GIF search, so it was not considered further.

## Limits of this integration

- Dom asks for `content_filter=high`, the strictest level, so some searches return nothing and Dom sends
  no GIF (falling back to `*<query>*` on a GIF-only turn).
- Requests time out after 5 seconds. Only `https` mp4 files on `klipy.com` hosts and at most 5 MB are
  used. Dom sends the URL; Telegram downloads the file itself, so Dom keeps no copy.
- Any failure (timeout, HTTP error, empty or odd answer, Telegram refusing the file) means no GIF. If
  the turn also has text bubbles (or a sticker that sent), the rest of the turn is sent as usual; on a
  GIF-only turn, Dom sends a text fallback (`*<query>*`) instead of staying silent.
- Dom sends the fixed `customer_id=dom`, never a chat, user or owner identifier. The API key is part of
  KLIPY's request URL, so Dom lowers the `httpx` log level to keep it out of the logs.
- KLIPY's [integration requirements](https://docs.klipy.com/integration-requirements) say that server-side
  requests, proxying and caching need prior approval from KLIPY (contact address in those requirements), and that results
  should not be re-ordered or filtered by the integrator. Dom searches from the server and picks one
  result, so **the owner should ask KLIPY for approval before relying on this beyond testing**. Dom does
  not show KLIPY branding in Telegram; ask KLIPY whether that is acceptable for a private bot.

## Sticker sets

Each turn lists every sticker emoji Dom can send (up to 40) and spells out six described stickers: those that share
words with the message he is answering, then others that change every ten minutes. He can send any sticker he has an
emoji for, or one of the six by its number. A number he has no sticker for is not swapped for another sticker of
that emoji: he is told it isn't one of his and says so himself.

The dashboard's **Chat → All chats → Sticker sets** card accepts the same short names and share links as `/stickers`. Select a tile
to browse up to 120 stickers, with their emoji and Dom's descriptions. Descriptions appear as Dom writes them in the
background under the configured spend cap, at most 40 model requests a pass, retries included.

### What Dom knows about a sticker

Dom describes each sticker once, in one short line: on his own chat model when it takes images, else (or when that
fails) on the media model. After the chat model answers "too many requests" (429), pictures go straight to the media
model for at least ten minutes, or as long as its `Retry-After` asks (up to an hour). Text printed on a sticker is
quoted in its description, and a key or password in it is masked as a pasted one is. Beside the picture it is told:

- the set's title (or its short name), and its emoji
- your name for the set, and your names for up to five of its other stickers
- up to five lines of `memory/MEMORY.md`, 480 characters in all, that share words with the set's title, short name
  or your names. `MEMORY.md` is the one note every chat reads, and a description shows in every chat's turn note, so
  no other note comes in: not people notes (a person's note reaches only chats that person is in), not your
  `private/` notes, and not place, project or goal notes. With layered memory on, no notes come in at all.

A description is written again when that context changes: when you name or rename the set, when the set's title
changes, or after an update that changes what the describer is told. Until the new one lands Dom keeps using the old
one. A change in Dom's notes alone never starts one; **Refresh descriptions** writes them again.

### Naming sets and stickers

In a set's detail view, the pencil beside the title names the whole set ("Biscuit, my black lab"), and the pencil on a
sticker names that sticker ("Biscuit yawning"). Save an empty name to clear one. Control and invisible formatting
characters are dropped from a name. A sticker's name always wins over
Dom's description: it is what he reads in the turn note and what lets him pick that exact sticker, and the model is
no longer asked to describe it. Your names are saved in `DOM_HOME/sticker_names.json` and stay when you refresh
descriptions or remove and add the set again. `POST /api/stickers/name` takes `{"set": "<short name>", "name": "..."}`
for a set, plus `"index"` (the sticker's place in the set's detail list, from 0) for one sticker. A name is at most
80 characters.

### Stickers other people send

A sticker someone sends shows in Dom's chat window with its emoji and the short name of its set
(`<media kind="sticker" emoji="🦊" set="ExampleFoxes_by_examplebot">`), so he can tell which pack it came from.

### Preview images

The detail view links to Telegram and lets you remove the set after confirming
its name. Opening Chats fetches missing preview strips from Telegram in the background. Opening a set also fetches its
missing still thumbnails. The dashboard caches strips and thumbnails as small WebP images in
`DOM_HOME/sticker_previews/` and `DOM_HOME/sticker_thumbnails/`. Animated and video stickers without a still thumbnail
show a placeholder.
