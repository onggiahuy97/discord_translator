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

Streams audio continuously to `gpt-realtime-translate`, which speaks English while
the person is still talking (about 1–2 s behind instead of 2–4 s after they pause).
Same BlackHole setup. Check OpenAI pricing for `gpt-realtime-translate`: the app streams audio the whole time it runs, silence included.

Options: `--original-volume 0.25` (0 to mute the Spanish), `--voice coral`,
`--output "AirPods"`, `--list-devices`.

Expect roughly 2–4 seconds between someone finishing a sentence and the English starting.
