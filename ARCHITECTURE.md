# How the translator works

This page explains `realtime.py`, the main app, and the files it uses. (`translator.py` is the
older, simpler version: one sentence at a time, speech-to-text → translate → text-to-speech.)

## 1. Where the sound goes

The key trick: Discord doesn't play into your headphones directly. It plays into **BlackHole**,
a virtual audio cable, so the app can hear only Discord. The app then plays Discord (and the
English) into your headphones itself. Games and everything else play to your headphones as usual,
so they're never translated.

```mermaid
flowchart LR
    friends(["Friends in the<br/>voice channel"]) --> discord["Discord app<br/>Output Device = BlackHole<br/>(set by the app)"]
    discord --> bh[["BlackHole 2ch<br/>(virtual cable)"]]
    bh --> app["realtime.py"]
    app <-->|"audio out,<br/>text / English audio back"| openai[("OpenAI API")]
    app -->|"Spanish + English voice"| phones(["🎧 Your headphones"])
    app -->|"English text"| window["Subtitle window<br/>(on top of the game)"]
    app -->|"text"| term["Terminal +<br/>transcript.txt"]
    app -->|"audio clips + results"| sessions[("sessions/<br/>for review")]
    game["WoW, browser, ...<br/>(System Default output)"] --> phones
    discord -.->|"who is speaking<br/>(local RPC socket)"| app
    app -.->|"set output to BlackHole,<br/>back to Default on quit"| discord
```

## Start to stop

What happens over one run, including when Discord's output is switched and set back:

```mermaid
flowchart TB
    start(["uv run realtime.py --mode ..."]) --> limit{"Today's $ limit<br/>already used?"}
    limit -->|"yes"| refuse["Refuse to start"]
    limit -->|"no"| devices["Open BlackHole + headphones<br/>check the OpenAI key"]
    devices -->|"fails"| fail["Exit with the reason<br/>(Discord untouched)"]
    devices -->|"ok"| link["Connect to Discord (~20 s)<br/>output → BlackHole<br/>learn channel names"]
    link --> loop["Run: listen, translate,<br/>show subtitles, save session"]
    loop -->|"Discord jumps to new headphones"| fix["Move output back to BlackHole"] --> loop
    loop -->|"Ctrl+C"| stop
    loop -->|"20 min no keyboard/mouse<br/>or $2/day reached"| stop
    stop["Stop: save usage.json<br/>Discord output → Default<br/>(macOS notification for safety stops)"] --> done(["Exit"])
```

## 2. The three modes

`--mode` picks which pipeline runs. Both pipelines share the same audio input and output, the
terminal header, and the safety stops; they differ in how the English is made.

```mermaid
flowchart TB
    mic[["BlackHole audio<br/>cut into 200 ms chunks"]] --> gate{"Someone<br/>talking?"}
    gate -->|"no"| skip["Send nothing<br/>(costs nothing)"]

    gate -->|"yes, --mode speech / both"| rt["Stream audio live to<br/>gpt-realtime-translate"]
    rt --> rtout["English audio + English text<br/>stream back while they talk"]
    rtout --> play["Play English,<br/>Spanish quieter"]
    rtout -->|"both only"| sub1["Subtitle, word by word"]

    gate -->|"yes, --mode subtitles"| cut["Collect a sentence<br/>(ends after 0.6 s pause<br/>or when the speaker changes)"]
    cut --> quiet{"Loud enough<br/>to be speech? [1]"}
    quiet -->|"no"| drop
    quiet -->|"yes"| stt["gpt-4o-transcribe + hint list [3]<br/>(names, game words, slang [4])<br/>→ Spanish text"]
    stt --> filt{"Spanish, not English, not a hint copy [2],<br/>not just sí / no / okay / jaja?"}
    filt -->|"no"| drop["Drop it"]
    filt -->|"yes"| tr["gpt-5.4-mini<br/>→ English text"]
    tr --> name["Add speaker name<br/>(from Discord)"]
    name --> sub2["Subtitle + terminal line"]
```

| | speech / both | subtitles |
|---|---|---|
| Model | `gpt-realtime-translate` (speech in, speech + text out) | `gpt-4o-transcribe` + `gpt-5.4-mini` |
| When text appears | while they're talking, word by word | ~3–4 s after each sentence |
| Cost per minute of talking | ~$0.04 | ~$0.01 |
| Speaker names | no | yes |
| Spanish volume | 25%, lower while English plays | 100% |

## 3. Speech / both mode in detail

The app keeps a websocket open to OpenAI only while people are talking. After talking stops it
keeps sending a little silence until the English finishes, then pauses; after a minute of
silence it closes the connection and reopens it when someone talks again.

```mermaid
sequenceDiagram
    participant BH as BlackHole
    participant In as on_input (audio callback)
    participant Send as send_loop
    participant OAI as OpenAI realtime-translate
    participant Recv as receive_loop
    participant Out as on_output (audio callback)

    BH->>In: Discord audio (every 20 ms)
    In->>Send: 200 ms chunks at 24 kHz
    Note over Send: talking? → send<br/>quiet + English done → pause<br/>quiet 60 s → disconnect
    Send->>OAI: audio chunks (websocket)
    OAI-->>Recv: English audio deltas
    OAI-->>Recv: English / Spanish text deltas
    Recv->>Out: English audio (queue)
    Out->>Out: mix Spanish (quieter) + English
    Recv->>Recv: text → Transcript → terminal & subtitle window
```

## 4. Subtitles mode and speaker names

`SubtitleInterpreter` replaces the live stream with one request per sentence. Separately,
`DiscordSpeakers` listens to the Discord app for "X started / stopped speaking" events. When a
sentence is finished, the app asks "who talked most between its start and end time?".

```mermaid
sequenceDiagram
    participant Send as send_loop
    participant Work as work_loop
    participant STT as gpt-4o-transcribe
    participant LLM as gpt-5.4-mini
    participant DS as DiscordSpeakers
    participant D as Discord app (RPC socket)
    participant UI as Terminal + subtitle window
    participant Log as sessions/ (SessionLog)

    D-->>DS: SPEAKING_START / STOP (user id, time)
    Note over DS: keeps who talked when<br/>(last 2 minutes)
    DS-->>Send: who is talking now (cut when the speaker changes)
    Send->>Work: sentence audio + start/end time
    Work->>STT: sentence WAV + hint (channel names, game words, slang)
    STT-->>Work: Spanish text
    Note over Work: before sending: drop if too quiet [1]<br/>after: drop if not Spanish-looking, already English,<br/>a copy of the hint [2], or only "sí / no / okay / jaja"
    Work->>DS: who(start, end)?
    DS-->>Work: "Makarov"
    Work->>LLM: Spanish + speaker + last 8 lines ("Nini: ... => ...")
    LLM-->>Work: English (or [skip]; dropped if unchanged)
    Work->>UI: Makarov / ES / EN
    Work->>Log: clip WAV + heard / English / speaker / skip reason
```

The `[1]`–`[4]` steps are switches you flip with number keys while it runs (`key_loop` reads
single key presses; the terminal is put back to normal on exit). The hint helps on clear
speech, but on quiet or unclear clips speech-to-text may echo hint words instead of hearing
anything, so the quiet-clip and hint-copy filters catch those.

Every sentence, shown or skipped, is saved by `SessionLog` in `sessions/<date_time>/`:
`clips/0001.wav`… plus one line per sentence in `log.jsonl`, and the models and hint in
`meta.json`. That's what a later accuracy review works from: re-run the same clips through
other models or hints and compare.

The subtitle window doesn't show each line the instant it arrives: finished lines go into a
queue, and each one stays up for its reading time (length ÷ 15 characters per second, at least
1.5 s). Lines over 160 characters are split into pages. If 2 or more lines are waiting, the
reading time is divided by how many are waiting, so the subtitles catch up instead of falling
further behind. (In `--mode both` the text streams word by word, so it's shown live instead.)

How the Discord connection works (`discord_speakers.py`):

1. Connect to the Discord app's local socket (`$TMPDIR/discord-ipc-0`) with your app's Client ID.
2. Log in: the first time, Discord shows an **Authorize** popup; the app swaps the code for a
   token (using the Client Secret) and saves it in `discord_token.json`. Later runs reuse or
   refresh it.
3. Ask for your current voice channel (names of everyone in it) and subscribe to speaking
   events there. If you switch channels or someone new talks, it asks again.
4. **Output switching** (every mode): read Discord's voice settings and set its output to
   BlackHole; subscribe to `VOICE_SETTINGS_UPDATE` and set it back if Discord changes it (for
   example when new headphones connect). When the translator quits (Ctrl+C or a safety stop),
   set the output to Discord's `default` device, which follows your Mac's output.
5. If Discord closes or restarts, it retries every 10 s; the translator keeps working without
   names or switching.

## 5. What runs at the same time

Everything runs in one Python process. The Tk subtitle window must own the main thread (a
macOS rule), so the rest runs in background threads:

```mermaid
flowchart LR
    subgraph main["Main thread"]
        tk["Tk subtitle window<br/>(or just waits for Ctrl+C)"]
    end
    subgraph audio["Audio threads (PortAudio)"]
        oi["on_input"]
        oo["on_output"]
    end
    subgraph bg["Background threads"]
        send["send_loop"]
        recv["receive_loop<br/>(speech/both)"]
        work["work_loop<br/>(subtitles)"]
        flush["Transcript.flush_loop"]
        head["UsageHeader (redraw, save usage)"]
        watch["audio_watchdog"]
        safe["safety_loop"]
        ds["DiscordSpeakers"]
    end
    oi -->|"chunks queue"| send
    send --> recv
    send -->|"sentences queue"| work
    recv -->|"English audio Fifo"| oo
    work -->|"show()"| tk
    recv -->|"show()"| tk
    ds -.->|"who()"| work
```

| Thread | Job |
|---|---|
| `on_input` / `on_output` | Audio callbacks: read BlackHole, play the mix to your headphones. Kept tiny so audio never stutters. |
| `send_loop` | Decides when someone is talking; sends audio (speech/both) or cuts sentences (subtitles). |
| `receive_loop` | Reads English audio and text from the OpenAI websocket. |
| `work_loop` | Subtitles mode: speech-to-text, translate, label, show. |
| `flush_loop` | Speech/both: prints a line once the streamed text goes quiet for 1.2 s. |
| `UsageHeader` | Redraws the cost header twice a second; saves `usage.json`. |
| `audio_watchdog` | Reopens audio if you switch headphones or a stream stalls. |
| `safety_loop` | Stops the app after 20 min with no keyboard/mouse, or at the $2/day limit. |
| `DiscordSpeakers` | Tracks who is speaking in your Discord voice channel. |

## 6. Files

| File | What's in it |
|---|---|
| `realtime.py` | The app: audio, modes, OpenAI calls, terminal header, safety stops |
| `subtitles.py` | The draggable, always-on-top subtitle window (Tk + a little macOS AppKit so it shows over full-screen games) |
| `discord_speakers.py` | Discord local RPC client: names, who is speaking, and switching Discord's output to/from BlackHole |
| `translator.py` | Older one-sentence-at-a-time voice interpreter; `realtime.py` reuses its helpers (`Fifo`, `resample`, `to_wav`, the translation prompt) |
| `.env` | Your OpenAI key and Discord app keys (not in git) |
| `usage.json` | Cost so far, per day and all time (for the header and the daily limit) |
| `transcript.txt` | Every translated line, appended |
| `discord_token.json` | Saved Discord login (not in git) |
| `sessions/<date_time>/` | Subtitles mode: each sentence's audio (`clips/`), results and skip reasons (`log.jsonl`), and settings (`meta.json`), for reviewing accuracy (not in git) |
| `subtitles.json` | Where you last dragged the subtitle window (not in git) |
