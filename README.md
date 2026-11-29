# Discord Spanish → English live interpreter (macOS)

Listens to Discord on your Mac and speaks an English translation in your headphones,
with the original Spanish playing quietly underneath. Text also prints in the terminal
and is appended to `transcript.txt`.

Pipeline: Discord → BlackHole (virtual audio cable) → OpenAI speech-to-text →
OpenAI translation (gpt-5.5) → OpenAI text-to-speech → your headphones.

## One-time setup

1. **Install BlackHole** (asks for your Mac password; it may need a restart):
   ```
   brew install blackhole-2ch
   ```
2. **API key:** `cp .env.example .env` and add your OpenAI key
   (https://platform.openai.com/api-keys).
3. **Discord:** User Settings → Voice & Video → **Output Device = BlackHole 2ch**.
   Leave your Mac's normal sound output on your headphones.

Use headphones: if the English plays through speakers, your mic picks it up and others in the call hear it.

## Run

```
uv run translator.py
```

### Speech-to-speech mode (lower delay)

```
uv run realtime.py
```

Streams audio to `gpt-realtime-translate`, which speaks English while the person is
still talking (about 1–2 s behind instead of 2–4 s after they pause). Same BlackHole setup.

- **Cost:** audio is only sent while someone is talking (plus a moment for the English to
  finish), and the connection closes after 60 s of silence and reopens when talking resumes.
  Estimated ~$0.04 per minute of talking; `--no-spanish-text` brings it to ~$0.034.
  A header at the top of the terminal shows this session's and all-time usage.
- **Reliability:** reconnects automatically if the network drops or OpenAI ends the session,
  and reopens audio if you switch or reconnect headphones.
- The Spanish gets quieter while the English plays.
- **Safety stops:** the app quits by itself (with a macOS notification saying why) if your Mac
  has no keyboard/mouse activity for 20 minutes (`--away-minutes`; it beeps and warns 2 minutes
  before), or once today's estimated cost reaches $2.00 (`--max-cost`). The daily limit counts
  every run that day and resets at midnight; once it's used up, the app won't start until
  tomorrow. It never starts on its own; it only runs while you have it open.
- For a hard limit even if something goes wrong, also set a monthly budget for your API key in
  the OpenAI dashboard (Settings → Limits).

**Speech, subtitles, or both:** `--mode` picks how you get the English:
- `--mode speech` (default): the English is spoken in your headphones.
- `--mode subtitles`: the English shows in a floating window that stays on top of other
  windows, with no English audio; the Spanish plays at full volume. This mode skips the
  speech-to-speech model: each sentence goes to speech-to-text (`gpt-4o-transcribe`) and is
  translated by `gpt-5.4-mini`, about ~$0.01 per minute of talking (~4x cheaper). A subtitle
  appears about 3–4 seconds after each sentence ends, instead of word by word.
- `--mode both`: spoken and shown.

**Speaker names (subtitles mode):** to label each line with who said it, create a Discord app
once: go to https://discord.com/developers/applications → New Application → OAuth2, and copy
the Client ID and Client Secret into `.env` as `DISCORD_CLIENT_ID` / `DISCORD_CLIENT_SECRET`.
On the next run, Discord shows an Authorize popup; after that it remembers you
(`discord_token.json`). Lines are labeled with whoever Discord says was talking during them;
if two people talk at once, the one who talked most wins.

Drag the subtitle window anywhere with the mouse; `--subtitle-size 32` makes the text bigger.
It stays visible over full-screen games and on every desktop/Space.

Options: `--original-volume 0.25` (0 to mute the Spanish), `--voice coral`,
`--output "AirPods"`, `--list-devices`.

Expect roughly 2–4 seconds between someone finishing a sentence and the English starting.
