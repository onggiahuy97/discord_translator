"""Live Spanish -> English voice interpreter for Discord audio on macOS.

Discord's output goes to the BlackHole virtual device. This app records it,
plays the Spanish quietly to your headphones, and speaks an English
translation on top:

    audio -> OpenAI speech-to-text -> OpenAI translation -> OpenAI text-to-speech
"""

import argparse
import collections
import io
import queue
import threading
import time
import wave
from datetime import datetime

import numpy as np
import openai
import sounddevice as sd
from dotenv import load_dotenv

STT_MODEL = "gpt-4o-transcribe"
TTS_MODEL = "gpt-4o-mini-tts"
TTS_RATE = 24000  # OpenAI "pcm" output: 24 kHz, 16-bit, mono
TRANSLATE_MODEL = "gpt-5.5"  # "gpt-5.4-mini" is ~1s faster

BLOCK_SEC = 0.02           # analyze audio in 20 ms blocks
SPEECH_RMS = 0.01          # louder than this counts as speech (~ -40 dBFS)
END_SILENCE_SEC = 0.7      # this much silence ends an utterance
PRE_ROLL_SEC = 0.3         # keep a little audio from before speech starts
MIN_SPEECH_SEC = 0.4       # ignore blips shorter than this
MAX_UTTERANCE_SEC = 15.0   # cut long monologues so translation keeps up
CONTEXT_LINES = 8          # recent lines the translator sees for context

SYSTEM_PROMPT = """You are a live interpreter for a Discord voice chat. You receive \
Spanish speech-to-text transcripts and reply with ONLY the English translation, \
written the way a person would say it out loud. No notes, quotes, labels, or explanations.

- The transcript comes from speech recognition and may contain errors; translate the \
most likely intended meaning.
- Keep the speaker's tone, slang, and informality. Keep names unchanged.
- The recent conversation is given only for context; translate only the new line.
- If the new line is empty, just noise, filler with no meaning, or a speech-recognition \
artifact (e.g. "Subtítulos realizados por la comunidad de Amara.org"), reply exactly: [skip]
- If the new line is already in English, repeat it unchanged."""


class Fifo:
    """Thread-safe sample buffer that the output callback pulls from."""

    def __init__(self, max_samples=None):
        self.buf = np.zeros(0, dtype=np.float32)
        self.max = max_samples
        self.lock = threading.Lock()

    def push(self, x):
        with self.lock:
            self.buf = np.concatenate([self.buf, x.astype(np.float32)])
            if self.max and len(self.buf) > self.max:
                self.buf = self.buf[-self.max:]  # drop oldest to bound delay

    def pull(self, n):
        with self.lock:
            out = np.zeros(n, dtype=np.float32)
            k = min(n, len(self.buf))
            out[:k] = self.buf[:k]
            self.buf = self.buf[k:]
            return out


def resample(x, src, dst):
    if src == dst or len(x) == 0:
        return x
    n = int(round(len(x) * dst / src))
    return np.interp(np.linspace(0, len(x), n, endpoint=False), np.arange(len(x)), x)


def to_wav(samples, rate):
    pcm = (np.clip(samples, -1, 1) * 32767).astype(np.int16)
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm.tobytes())
    return out.getvalue()


def find_device(name, kind):
    for i, d in enumerate(sd.query_devices()):
        if name.lower() in d["name"].lower() and d[f"max_{kind}_channels"] > 0:
            return i
    raise SystemExit(f'No {kind} device matching "{name}". Run with --list-devices.')


class Interpreter:
    def __init__(self, args):
        self.openai = openai.OpenAI()
        self.voice = args.voice
        self.original_volume = args.original_volume

        self.in_dev = find_device(args.input, "input")
        if args.output:
            self.out_dev = find_device(args.output, "output")
        else:
            self.out_dev = sd.default.device[1]
        out_name = sd.query_devices(self.out_dev)["name"]
        if "blackhole" in out_name.lower():
            raise SystemExit("Your Mac's output is BlackHole. Set it to your headphones "
                             "(only Discord's output should be BlackHole), or pass --output.")

        self.rate = int(sd.query_devices(self.in_dev)["default_samplerate"])
        self.block = int(self.rate * BLOCK_SEC)
        self.original = Fifo(max_samples=int(self.rate * 0.25))
        self.english = Fifo()
        self.blocks = queue.Queue()
        self.utterances = queue.Queue()
        self.history = collections.deque(maxlen=CONTEXT_LINES)
        self.log = open("transcript.txt", "a", encoding="utf-8")

        print(f"Listening on: {sd.query_devices(self.in_dev)['name']}")
        print(f"Playing to:   {out_name}")

    # --- audio callbacks (keep these fast) ---

    def on_input(self, indata, frames, t, status):
        mono = indata.mean(axis=1)
        self.original.push(mono)
        self.blocks.put(mono.copy())

    def on_output(self, outdata, frames, t, status):
        mix = self.original.pull(frames) * self.original_volume + self.english.pull(frames)
        outdata[:] = np.clip(mix, -1, 1)[:, None]

    # --- threads ---

    def segment_loop(self):
        """Group audio blocks into utterances separated by pauses."""
        pre_roll = collections.deque(maxlen=int(PRE_ROLL_SEC / BLOCK_SEC))
        current, speech_blocks, silent_blocks = [], 0, 0
        end_after = int(END_SILENCE_SEC / BLOCK_SEC)
        max_blocks = int(MAX_UTTERANCE_SEC / BLOCK_SEC)
        min_speech = int(MIN_SPEECH_SEC / BLOCK_SEC)

        while True:
            b = self.blocks.get()
            loud = np.sqrt(np.mean(b ** 2)) > SPEECH_RMS
            if not current:
                if loud:
                    current = list(pre_roll) + [b]
                    speech_blocks, silent_blocks = 1, 0
                else:
                    pre_roll.append(b)
                continue
            current.append(b)
            if loud:
                speech_blocks += 1
                silent_blocks = 0
            else:
                silent_blocks += 1
            if silent_blocks >= end_after or len(current) >= max_blocks:
                if speech_blocks >= min_speech:
                    self.utterances.put(np.concatenate(current))
                current = []
                pre_roll.clear()

    def work_loop(self):
        while True:
            audio = self.utterances.get()
            backlog = self.utterances.qsize()
            if backlog >= 3:
                print(f"  (falling behind: {backlog} utterances waiting)")
            try:
                self.handle(audio)
            except openai.APIError as e:
                print(f"  [error] {type(e).__name__}: {e}")

    # --- pipeline steps ---

    def handle(self, audio):
        spanish = self.openai.audio.transcriptions.create(
            model=STT_MODEL,
            file=("utterance.wav", to_wav(audio, self.rate), "audio/wav"),
            language="es",
        ).text.strip()
        if not spanish:
            return

        english = self.translate(spanish)
        if not english or english == "[skip]":
            return

        stamp = datetime.now().strftime("%H:%M:%S")
        print(f"\n[{stamp}] ES  {spanish}\n           EN  {english}")
        self.log.write(f"[{stamp}] ES: {spanish}\n[{stamp}] EN: {english}\n")
        self.log.flush()
        self.history.append((spanish, english))
        self.speak(english)

    def translate(self, spanish):
        context = "\n".join(f"- {es} => {en}" for es, en in self.history) or "(none)"
        response = self.openai.chat.completions.create(
            model=TRANSLATE_MODEL,
            reasoning_effort="none",
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user",
                 "content": f"Recent conversation:\n{context}\n\nNew line to translate:\n{spanish}"},
            ],
        )
        return (response.choices[0].message.content or "").strip()

    def speak(self, text):
        """Stream speech so playback starts before the whole clip is generated."""
        leftover = b""
        with self.openai.audio.speech.with_streaming_response.create(
            model=TTS_MODEL,
            voice=self.voice,
            input=text,
            instructions="You are a live interpreter. Speak quickly, clearly, and naturally, "
                         "matching the casual tone of a voice chat.",
            response_format="pcm",
        ) as resp:
            for chunk in resp.iter_bytes(4800):
                data = leftover + chunk
                cut = len(data) - len(data) % 2  # keep whole 16-bit samples
                leftover = data[cut:]
                samples = np.frombuffer(data[:cut], dtype=np.int16).astype(np.float32) / 32768
                self.english.push(resample(samples, TTS_RATE, self.rate))

    def run(self):
        threading.Thread(target=self.segment_loop, daemon=True).start()
        threading.Thread(target=self.work_loop, daemon=True).start()
        with sd.InputStream(device=self.in_dev, samplerate=self.rate, channels=2,
                            blocksize=self.block, callback=self.on_input), \
             sd.OutputStream(device=self.out_dev, samplerate=self.rate, channels=2,
                             callback=self.on_output):
            print("Running. Press Ctrl+C to stop.")
            while True:
                time.sleep(1)


def main():
    load_dotenv()
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--list-devices", action="store_true", help="show audio devices and exit")
    p.add_argument("--input", default="BlackHole", help="device to record (default: BlackHole)")
    p.add_argument("--output", help="device to play to (default: your Mac's current output)")
    p.add_argument("--original-volume", type=float, default=0.25,
                   help="volume of the original Spanish, 0 to 1 (default: 0.25)")
    p.add_argument("--voice", default="coral", help="OpenAI voice for English (default: coral)")
    args = p.parse_args()

    if args.list_devices:
        print(sd.query_devices())
        return
    try:
        Interpreter(args).run()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
