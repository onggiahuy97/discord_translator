"""Live Spanish -> English speech-to-speech interpreter using gpt-realtime-translate.

Same audio setup as translator.py (Discord output -> BlackHole), but instead of
transcribe -> translate -> speak per sentence, audio streams continuously to one
model that streams English speech back while people are still talking.
"""

import argparse
import base64
import queue
import threading
import time
from datetime import datetime

import numpy as np
import openai
import sounddevice as sd
from dotenv import load_dotenv

from translator import Fifo, find_device, resample

MODEL = "gpt-realtime-translate"
TRANSCRIBE_MODEL = "gpt-4o-transcribe"  # only for showing the Spanish text
API_RATE = 24000      # the API takes and returns 24 kHz PCM16 mono
CHUNK_SEC = 0.2       # the API processes audio in 200 ms frames
LINE_PAUSE_SEC = 1.2  # print a finished line after this long without new text


def to_pcm16(x):
    return (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()


class Transcript:
    """Collects streamed text fragments and prints a line once it goes quiet."""

    def __init__(self):
        self.es, self.en = "", ""
        self.last = 0.0
        self.lock = threading.Lock()
        self.log = open("transcript.txt", "a", encoding="utf-8")

    def add(self, lang, delta):
        with self.lock:
            text = self.es if lang == "es" else self.en
            # Fragments after a pause can arrive without a leading space.
            if text and not text[-1].isspace() and delta[:1].isalnum() and time.time() - self.last > 0.4:
                delta = " " + delta
            if lang == "es":
                self.es += delta
            else:
                self.en += delta
            self.last = time.time()

    def flush_loop(self):
        while True:
            time.sleep(0.2)
            with self.lock:
                # Wait for the Spanish text too, so a line isn't split in two.
                if not self.es or time.time() - self.last < LINE_PAUSE_SEC:
                    continue
                es, en = self.es.strip(), self.en.strip()
                self.es, self.en = "", ""
            stamp = datetime.now().strftime("%H:%M:%S")
            print(f"\n[{stamp}] ES  {es}\n           EN  {en}", flush=True)
            self.log.write(f"[{stamp}] ES: {es}\n[{stamp}] EN: {en}\n")
            self.log.flush()


class RealtimeInterpreter:
    def __init__(self, args):
        self.client = openai.OpenAI()
        self.original_volume = args.original_volume

        self.in_dev = find_device(args.input, "input")
        self.out_dev = find_device(args.output, "output") if args.output else sd.default.device[1]
        out_name = sd.query_devices(self.out_dev)["name"]
        if "blackhole" in out_name.lower():
            raise SystemExit("Your Mac's output is BlackHole. Set it to your headphones "
                             "(only Discord's output should be BlackHole), or pass --output.")

        self.rate = int(sd.query_devices(self.in_dev)["default_samplerate"])
        self.original = Fifo(max_samples=int(self.rate * 0.25))
        self.english = Fifo()
        self.chunks = queue.Queue()  # 200 ms chunks of 24 kHz PCM16 to send
        self.pending = np.zeros(0, dtype=np.float32)
        self.transcript = Transcript()

        print(f"Listening on: {sd.query_devices(self.in_dev)['name']}")
        print(f"Playing to:   {out_name}")

    # --- audio callbacks (keep these fast) ---

    def on_input(self, indata, frames, t, status):
        mono = indata.mean(axis=1)
        self.original.push(mono)
        self.pending = np.concatenate([self.pending, resample(mono, self.rate, API_RATE)])
        size = int(API_RATE * CHUNK_SEC)
        while len(self.pending) >= size:
            self.chunks.put(to_pcm16(self.pending[:size]))
            self.pending = self.pending[size:]

    def on_output(self, outdata, frames, t, status):
        mix = self.original.pull(frames) * self.original_volume + self.english.pull(frames)
        outdata[:] = np.clip(mix, -1, 1)[:, None]

    # --- connection ---

    def send_loop(self, conn):
        # Audio is sent continuously, silence included, as the API expects.
        while True:
            chunk = self.chunks.get()
            conn.session.input_audio_buffer.append(audio=base64.b64encode(chunk).decode())

    def receive_loop(self, conn):
        for event in conn:
            if event.type == "session.output_audio.delta":
                pcm = np.frombuffer(base64.b64decode(event.delta), dtype=np.int16)
                rate = event.sample_rate or API_RATE
                self.english.push(resample(pcm.astype(np.float32) / 32768, rate, self.rate))
            elif event.type == "session.output_transcript.delta":
                self.transcript.add("en", event.delta)
            elif event.type == "session.input_transcript.delta":
                self.transcript.add("es", event.delta)
            elif event.type == "error":
                print(f"  [error] {event.error.message}", flush=True)
            elif event.type == "session.closed":
                print("Session closed by server.", flush=True)
                return

    def run(self):
        with self.client.realtime.translations.connect(model=MODEL) as conn:
            conn.session.update(session={
                "audio": {
                    "input": {"transcription": {"model": TRANSCRIBE_MODEL}},
                    "output": {"language": "en"},
                },
            })
            threading.Thread(target=self.send_loop, args=(conn,), daemon=True).start()
            threading.Thread(target=self.transcript.flush_loop, daemon=True).start()
            with sd.InputStream(device=self.in_dev, samplerate=self.rate, channels=2,
                                blocksize=int(self.rate * 0.02), callback=self.on_input), \
                 sd.OutputStream(device=self.out_dev, samplerate=self.rate, channels=2,
                                 callback=self.on_output):
                print("Running (speech-to-speech). Press Ctrl+C to stop.", flush=True)
                self.receive_loop(conn)


def main():
    load_dotenv()
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--input", default="BlackHole", help="device to record (default: BlackHole)")
    p.add_argument("--output", help="device to play to (default: your Mac's current output)")
    p.add_argument("--original-volume", type=float, default=0.25,
                   help="volume of the original Spanish, 0 to 1 (default: 0.25)")
    args = p.parse_args()
    try:
        RealtimeInterpreter(args).run()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    main()
