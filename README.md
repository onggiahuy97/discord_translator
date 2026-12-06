# Discord Spanish → English live interpreter (macOS)

Listens to Discord on your Mac and speaks an English translation in your headphones,
with the original Spanish playing quietly underneath. Text also prints in the terminal
and is appended to `transcript.txt`.

How it all fits together, with diagrams: [ARCHITECTURE.md](ARCHITECTURE.md).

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
   Leave your Mac's normal sound output on your headphones. (If you set up the Discord app
   keys below, the translator does this for you: it switches Discord to BlackHole when it
   starts and back to Default when it stops.) Keep Discord's **Input Device** on a mic, never
   BlackHole.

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

### Speech, subtitles, or both

`--mode` picks how you get the English:

| Mode | You get | Cost per minute of talking |
|---|---|---|
| `--mode speech` (default) | English spoken in your headphones, Spanish quieter underneath | ~$0.04 |
| `--mode subtitles` | English in a floating subtitle window, Spanish at full volume | ~$0.01 |
| `--mode both` | spoken and shown | ~$0.04 |

```
uv run realtime.py --mode subtitles
```

- **Subtitles mode is cheaper** because it skips the speech-to-speech model: each sentence goes
  to speech-to-text (`gpt-4o-transcribe`) and is translated by `gpt-5.4-mini`. A subtitle
  appears about 3–4 seconds after each sentence ends, rather than word by word.
- **The subtitle window** stays on top of other windows, including full-screen games, and on
  every desktop/Space. Drag it anywhere with the mouse; it opens there again next time
  (saved in `subtitles.json`). `--subtitle-size 32` makes the text bigger. Lines wait their turn in a queue: each stays up long enough to read (about 15
  characters per second, at least 1.5 s), very long ones are split into pages, and if lines
  pile up the wait gets shorter so it doesn't fall behind. The last line stays up until the
  next one replaces it.
- **Noise filter:** short noises that speech-to-text turns into other languages (Hindi, Yoruba,
  Japanese…) are dropped, so they never show up or cost a translation. So are lines that are
  clear without a subtitle, made only of words like sí, no, okay, vale, hola, gracias, hmm, or
  laughter ("Okay, sí", "No, no, no", "jajaja"); edit `OBVIOUS_WORDS` in `realtime.py` to
  change the list. Lines already in English are skipped too: clear English is caught before
  translating (no cost), and if the translation comes back unchanged it isn't shown. Spanglish
  ("Oye bro, that was crazy") is still translated.
- **Saved for review:** each run keeps every sentence's audio and what happened to it in
  `sessions/<date_time>/` (`clips/0001.wav`… and `log.jsonl`: speaker, what speech-to-text
  heard, the English, or why it was skipped). About 170 MB per hour of talking; delete old
  folders whenever you like, or run with `--no-save`. These are recordings of your friends,
  so keep them to yourself.
- **Accuracy helpers:** speech-to-text can get a hint list (off by default, key `3`) of the
  names in your voice channel and game words (edit `GAME_WORDS` / `SLANG_WORDS` in `realtime.py` for your group), and the
  translator sees who said each recent line, so replies like "yo tampoco" come out right.
- **Switches while it runs:** press a number key in the terminal (no Enter) to turn these on
  or off; the header shows their state, and each saved sentence records it:

  | Key | Switch | Default | What it does |
  |---|---|---|---|
  | `1` | quiet-clip filter | ON | skips clips too quiet to be speech (loudest part under −35 dB), before paying for them |
  | `2` | hint-copy filter | ON | drops text that just repeats the hint: a lone name or game word, or the hint list itself |
  | `3` | hint | OFF | sends the hint list to speech-to-text at all |
  | `4` | slang in hint | OFF | adds güey, no mames, cabrón… to the hint |

  Why: on quiet or unclear clips, speech-to-text sometimes "hears" the hint words instead and
  invents believable lines ("Ahorita en el raid necesitamos un tanque…") that nobody said.
- Keep Discord's **Output Volume at 100%** (User Settings → Voice & Video), so soft speakers
  are loud enough to be picked up. Turn your Mac's volume down instead if it's too loud.

### Discord link: automatic output switching and speaker names

With a Discord app's keys in `.env`, the translator talks to the Discord app's local API to:

- **Switch Discord's output for you** (every mode): BlackHole when the translator starts, and
  back to Default (your headphones) when it stops, including the away/cost safety stops. If
  Discord jumps to newly connected headphones while it runs, it's moved back to BlackHole. It
  takes about 20 seconds after starting to connect to Discord. If the app is killed without a
  chance to clean up, set Discord's output back by hand.
- **Label each line with who said it** (subtitles mode):

```
[14:57:28] Makarov
           ES  Casi, bro. Hubiéramos ganado otras cinco seguidas.
           EN  Almost, bro. We would've won another five straight.
```

The subtitle window shows `Makarov: Almost, bro…`. One-time setup:

1. Go to https://discord.com/developers/applications → **New Application** → **OAuth2**.
2. Under **Redirects**, add exactly one: `http://localhost`, then **Save Changes**.
3. Copy the **Client ID**, click **Reset Secret** and copy the **Client Secret** (it's the
   ~32-character value from OAuth2, not the Public Key). Put both in `.env`:
   ```
   DISCORD_CLIENT_ID=...
   DISCORD_CLIENT_SECRET=...
   ```
4. Run `uv run realtime.py --mode subtitles` and click **Authorize** in the Discord popup.
   The login is saved in `discord_token.json`, so it's only asked again if the app needs a new
   permission.

Each sentence is labeled with whoever Discord says was talking during it; if two people talk
at once, the one who talked most wins. When one person stops and another starts without a
pause, the sentence is cut right there, so two people's words don't end up in one line. It follows you when you switch voice channels. Without
the keys, or if Discord isn't open, everything works as usual, just without names or
automatic switching.

Options: `--original-volume 0.25` (0 to mute the Spanish), `--voice coral`,
`--output "AirPods"`, `--list-devices`.

Expect roughly 2–4 seconds between someone finishing a sentence and the English starting.
