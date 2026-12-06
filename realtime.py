"""Live Spanish -> English speech-to-speech interpreter using gpt-realtime-translate.

Same audio setup as translator.py (Discord output -> BlackHole), but instead of
transcribe -> translate -> speak per sentence, audio streams to one model that
streams English speech back while people are still talking.

Audio is only sent while someone is talking, the connection closes after a
minute of silence and reopens when talking resumes, dropped connections are
retried, and the audio devices are reopened if your output device changes.
"""

import argparse
import base64
import collections
import ctypes
import ctypes.util
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import termios
import threading
import time
import unicodedata
from datetime import datetime

import numpy as np
import openai
import sounddevice as sd
from dotenv import load_dotenv

from translator import CONTEXT_LINES, SYSTEM_PROMPT, Fifo, find_device, resample, to_wav

MODEL = "gpt-realtime-translate"
TRANSCRIBE_MODEL = "gpt-4o-transcribe"  # only for showing the Spanish text
API_RATE = 24000      # the API takes and returns 24 kHz PCM16 mono
CHUNK_SEC = 0.2       # the API processes audio in 200 ms frames
LINE_PAUSE_SEC = 1.2  # print a finished line after this long without new text

SPEECH_RMS = 0.005        # a chunk louder than this (~ -46 dBFS) counts as talking
PRE_ROLL_SEC = 0.6        # also send this much audio from just before talking starts
TAIL_SEC = 1.5            # keep sending at least this long after talking stops...
OUTPUT_SETTLE_SEC = 1.5   # ...and until the English has been quiet this long (last words finish)
MAX_TAIL_SEC = 8.0        # but never more than this after talking stops
IDLE_DISCONNECT_SEC = 60  # close the connection after this much silence
STALE_BACKLOG_SEC = 5.0   # after an outage longer than this, drop the audio that piled up
DUCK_GAIN = 0.4           # Spanish volume multiplier while English is playing

# Estimated prices per minute of audio sent, from OpenAI's pricing page (Nov 2026).
TRANSLATE_PRICE = 0.034    # gpt-realtime-translate
TRANSCRIBE_PRICE = 0.006   # gpt-4o-transcribe, for the Spanish text
# --mode subtitles: per sentence, speech-to-text then text translation; no audio is made.
SUB_STT_MODEL = "gpt-4o-transcribe"
SUB_TRANSLATE_MODEL = "gpt-5.4-mini"
SUB_STT_PRICE = 0.006                             # per minute of audio sent
SUB_TOKEN_PRICES = (0.75 / 1e6, 4.50 / 1e6)       # gpt-5.4-mini, per input / output token
SENTENCE_END_SEC = 0.6   # this much quiet ends a sentence
# Tells speech-to-text what to expect; names in your voice channel are added to it.
# On quiet clips speech-to-text may "hear" these words instead, so the two filters below exist.
STT_CONTEXT = "Amigos mexicanos platicando en Discord mientras juegan World of Warcraft."
GAME_WORDS = ["tanque", "healer", "dps", "raid", "mazmorra", "boss", "pull", "wipe", "loot",
              "mítica", "nivel"]
SLANG_WORDS = ["güey", "wey", "no mames", "chido", "pinche", "cabrón", "órale", "neta", "chale",
               "ahorita"]
QUIET_PEAK_DB = -35  # quiet-clip filter: skip clips whose loudest 0.2 s is quieter than this
# Switches you can flip with number keys while subtitles mode runs: key -> (setting, label).
SWITCHES = {"1": ("quiet_filter", "quiet-clip filter"), "2": ("hint_copy_filter", "hint-copy filter"),
            "3": ("hint", "hint"), "4": ("slang_in_hint", "slang in hint")}
# The hint starts off: on quiet clips it makes speech-to-text invent lines nobody said.
DEFAULT_SETTINGS = {"quiet_filter": True, "hint_copy_filter": True, "hint": False,
                    "slang_in_hint": False}
MAX_SENTENCE_SEC = 12.0  # cut long monologues so subtitles keep up
MIN_SPEECH_SEC = 0.4     # ignore blips shorter than this
SPANISH_LETTERS = set("abcdefghijklmnopqrstuvwxyzáéíóúüñ")
MAX_FOREIGN_SHARE = 1 / 3  # skip a line if more of its words than this aren't Spanish-looking
# Lines made only of these words are clear without a subtitle (accents are ignored).
OBVIOUS_WORDS = {"si", "no", "ok", "okay", "oki", "oke", "vale", "hola", "gracias", "adios",
                 "bye", "yes", "yeah", "sure", "ah", "eh", "oh", "uh", "um", "aja", "mhm"}
# Common words that tell English from Spanish (words both languages use, like "no", are left out).
ENGLISH_WORDS = {"the", "you", "i", "i'm", "it", "it's", "is", "are", "was", "were", "and", "to",
                 "of", "that", "that's", "this", "what", "did", "do", "don't", "my", "we", "they",
                 "be", "have", "going", "gonna", "just", "right", "can", "get", "with", "for",
                 "on", "in", "at", "not", "but", "your", "how", "why", "like", "guys", "dude",
                 "there", "here", "will", "would", "about", "know", "think", "really"}
SPANISH_WORDS = {"el", "la", "los", "las", "que", "de", "del", "y", "es", "un", "una", "por",
                 "con", "para", "lo", "le", "se", "te", "mi", "tu", "pero", "como", "mas", "muy",
                 "ya", "esta", "estoy", "eso", "esto", "ese", "aqui", "porque", "cuando", "donde",
                 "nada", "todo", "bien", "vamos", "voy", "va", "wey", "guey", "pues", "oye",
                 "mira", "hay", "son", "soy", "tengo", "tienes", "quiero", "puedo", "se", "al"}
OBVIOUS_SOUNDS = re.compile(r"(ja|je|ji|ha|he)+|m+|h+m+|a+h+|o+h+|e+h+")  # laughs, hmm, ahh
SESSIONS_DIR = "sessions"  # subtitles mode keeps each sentence's audio and results here for review
USAGE_FILE = "usage.json"  # all-time total, kept between runs
HEADER_ROWS = 3
AWAY_WARNING_SEC = 120     # warn this long before stopping for inactivity

screen_lock = threading.Lock()  # header and transcript both write to the terminal
saved_terminal = None  # terminal settings to put back on exit, when reading single key presses


def restore_terminal():
    if saved_terminal is not None:
        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, saved_terminal)


def say(text):
    with screen_lock:
        print(text, flush=True)


def to_pcm16(x):
    return (np.clip(x, -1, 1) * 32767).astype(np.int16).tobytes()


# --- macOS default output device (to notice when you switch headphones) ---

class _PropertyAddress(ctypes.Structure):
    _fields_ = [("selector", ctypes.c_uint32), ("scope", ctypes.c_uint32),
                ("element", ctypes.c_uint32)]


_coreaudio = ctypes.CDLL(ctypes.util.find_library("CoreAudio"))


def default_output_id():
    """CoreAudio ID of the Mac's current default output device."""
    four = lambda s: int.from_bytes(s.encode(), "big")
    addr = _PropertyAddress(four("dOut"), four("glob"), 0)
    dev, size = ctypes.c_uint32(0), ctypes.c_uint32(4)
    _coreaudio.AudioObjectGetPropertyData(1, ctypes.byref(addr), 0, None,
                                          ctypes.byref(size), ctypes.byref(dev))
    return dev.value


_coregraphics = ctypes.CDLL(ctypes.util.find_library("CoreGraphics"))
_coregraphics.CGEventSourceSecondsSinceLastEventType.restype = ctypes.c_double
_coregraphics.CGEventSourceSecondsSinceLastEventType.argtypes = [ctypes.c_int32, ctypes.c_uint32]


def seconds_since_input():
    """Seconds since the last keyboard or mouse activity anywhere on the Mac."""
    return _coregraphics.CGEventSourceSecondsSinceLastEventType(1, 0xFFFFFFFF)  # HID state, any event


def notify(message):
    """Show a macOS notification, so you see why the app stopped when you come back."""
    subprocess.run(["osascript", "-e", f'display notification "{message}" with title '
                    '"Discord translator" sound name "Funk"'], check=False)


# --- terminal header ---

class UsageHeader:
    """Sticky header pinned to the top of the terminal: usage, devices, and status."""

    def __init__(self, price_per_min, daily_limit):
        self.price = price_per_min
        self.daily_limit = daily_limit
        self.session_sec = 0.0
        self.session_cost = 0.0
        self.devices = ""
        self.status = "Starting…"
        self.warning = ""  # shown instead of the status when set
        self.extra = None  # optional function giving one more header line (subtitles-mode keys)
        try:
            with open(USAGE_FILE) as f:
                saved = json.load(f)
            self.saved_sec = float(saved["seconds"])
            self.saved_cost = float(saved.get("dollars", self.saved_sec / 60 * 0.04))
            self.days = {d: float(c) for d, c in saved.get("days", {}).items()}
        except (FileNotFoundError, KeyError, ValueError, AttributeError):
            self.saved_sec, self.saved_cost, self.days = 0.0, 0.0, {}
        self.tty = sys.stdout.isatty()

    def add(self, sec):
        self.session_sec += sec
        self.add_cost(sec / 60 * self.price)

    def add_cost(self, cost):
        self.session_cost += cost
        day = datetime.now().strftime("%Y-%m-%d")  # resets at local midnight
        self.days[day] = self.days.get(day, 0.0) + cost

    def today_cost(self):
        return self.days.get(datetime.now().strftime("%Y-%m-%d"), 0.0)

    def save(self):
        recent = dict(sorted(self.days.items())[-31:])  # keep about a month of daily totals
        with open(USAGE_FILE, "w") as f:
            json.dump({"seconds": self.saved_sec + self.session_sec,
                       "dollars": self.saved_cost + self.session_cost,
                       "days": recent}, f)

    @staticmethod
    def fmt(sec, cost):
        length = f"{sec / 60:.1f} min" if sec < 3600 else f"{sec / 3600:.2f} h"
        return f"{length} sent · ~${cost:.2f}"

    def summary(self):
        return (f"Today: ~${self.today_cost():.2f} of ${self.daily_limit:.2f} limit   |   "
                f"This session: {self.fmt(self.session_sec, self.session_cost)}   |   "
                f"All time: {self.fmt(self.saved_sec + self.session_sec, self.saved_cost + self.session_cost)}")

    def start(self):
        if self.tty:
            rows = shutil.get_terminal_size().lines
            # Clear the screen and let only the rows below the header scroll.
            top = HEADER_ROWS + (1 if self.extra else 0)
            sys.stdout.write(f"\x1b[2J\x1b[{top + 1};{rows}r\x1b[{top + 1};1H")
        threading.Thread(target=self._loop, daemon=True).start()

    def _loop(self):
        ticks = 0
        while True:
            self.draw()
            time.sleep(0.5)
            ticks += 1
            if ticks % 20 == 0:
                self.save()

    def draw(self):
        if not self.tty:
            return
        cols = shutil.get_terminal_size().columns
        top = f" {self.summary()}   (estimated)"
        lines = [
            "\x1b[7m" + top[:cols].ljust(cols) + "\x1b[0m",  # inverted colors
            f" {self.warning or self.status}   ·   {self.devices}   ·   Ctrl+C to stop"[:cols],
        ] + ([f" {self.extra()}"[:cols]] if self.extra else []) + [
            "─" * cols,
        ]
        out = "\x1b7"  # save cursor position
        for row, line in enumerate(lines, 1):
            out += f"\x1b[{row};1H\x1b[2K{line}"
        out += "\x1b8"  # restore cursor position
        with screen_lock:
            sys.stdout.write(out)
            sys.stdout.flush()

    def set_status(self, status):
        if status != self.status:
            self.status = status
            if not self.tty:
                say(f"  ({status})")

    def stop(self):
        self.save()
        if self.tty:
            rows = shutil.get_terminal_size().lines
            sys.stdout.write(f"\x1b[r\x1b[{rows};1H")  # restore normal scrolling
        say(f"\n{self.summary()} (estimated).")


# --- transcript ---

class Transcript:
    """Collects streamed text fragments and prints a line once it goes quiet."""

    def __init__(self, show_spanish, subtitles=None):
        self.show_spanish = show_spanish
        self.subtitles = subtitles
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
                if self.subtitles:
                    self.subtitles.show(self.en.strip())
            self.last = time.time()

    def flush_loop(self):
        while True:
            time.sleep(0.2)
            with self.lock:
                # With Spanish text on, wait for it too so a line isn't split in two.
                ready = self.es if self.show_spanish else self.en
                if not ready or time.time() - self.last < LINE_PAUSE_SEC:
                    continue
                es, en = self.es.strip(), self.en.strip()
                self.es, self.en = "", ""
            self.print_line(es, en)

    def print_line(self, es, en, speaker=None):
        """Print and log one finished line, labeled with the speaker's name when known."""
        stamp = datetime.now().strftime("%H:%M:%S")
        lines = ([f"ES  {es}"] if self.show_spanish else []) + [f"EN  {en}"]
        # The name gets its own line so ES/EN always line up, however long the name is.
        head = [f"[{stamp}] {speaker}"] if speaker else [f"[{stamp}] {lines.pop(0)}"]
        say(("\n" if self.show_spanish else "") + "\n".join(head + [" " * 11 + l for l in lines]))
        who = f"{speaker} " if speaker else ""
        if self.show_spanish:
            self.log.write(f"[{stamp}] {who}ES: {es}\n")
        self.log.write(f"[{stamp}] {who}EN: {en}\n")
        self.log.flush()


# --- the interpreter ---

class RealtimeInterpreter:
    def __init__(self, args):
        self.client = openai.OpenAI()
        self.args = args
        self.show_spanish = not args.no_spanish_text
        price = TRANSLATE_PRICE + (TRANSCRIBE_PRICE if self.show_spanish else 0)
        self.header = UsageHeader(price, args.max_cost)
        self.subtitles = None
        if args.mode in ("both", "subtitles"):
            from subtitles import Subtitles
            self.subtitles = Subtitles(args.subtitle_size)
        self.transcript = Transcript(self.show_spanish, self.subtitles)
        # Optional Discord link: keeps Discord's output on BlackHole while running, and
        # gives speaker names in subtitles mode.
        self.speakers = None
        if os.environ.get("DISCORD_CLIENT_ID") and os.environ.get("DISCORD_CLIENT_SECRET"):
            from discord_speakers import DiscordSpeakers
            self.speakers = DiscordSpeakers(os.environ["DISCORD_CLIENT_ID"],
                                            os.environ["DISCORD_CLIENT_SECRET"], log=say,
                                            route_audio=True)

        self.chunks = queue.Queue()  # 200 ms chunks of 24 kHz PCM16, from the input callback
        self.english = Fifo()
        self.duck = 1.0              # current Spanish volume multiplier (smoothed)

        self.conn = None             # current translation connection, or None
        self.last_english = 0.0      # when English audio last arrived
        self.conn_lock = threading.Lock()
        self.audio_lock = threading.Lock()
        self.in_stream = self.out_stream = None

    # --- audio devices ---

    def open_audio(self):
        """Find the devices and start the audio streams. Raises SystemExit with a reason."""
        in_dev = find_device(self.args.input, "input")
        out_dev = find_device(self.args.output, "output") if self.args.output else sd.default.device[1]
        out_name = sd.query_devices(out_dev)["name"]
        if "blackhole" in out_name.lower():
            raise SystemExit("Your Mac's output is BlackHole. Set it to your headphones "
                             "(only Discord's output should be BlackHole), or pass --output.")
        self.rate = int(sd.query_devices(in_dev)["default_samplerate"])
        self.original = Fifo(max_samples=int(self.rate * 0.25))
        self.pending = np.zeros(0, dtype=np.float32)
        self.default_out = default_output_id()
        self.last_in = self.last_out = time.time()

        self.in_stream = sd.InputStream(device=in_dev, samplerate=self.rate, channels=2,
                                        blocksize=int(self.rate * 0.02), latency="low",
                                        callback=self.on_input)
        # Bluetooth headphones in headset (call) mode have only one output channel.
        out_channels = min(2, sd.query_devices(out_dev)["max_output_channels"])
        self.out_stream = sd.OutputStream(device=out_dev, samplerate=self.rate, channels=out_channels,
                                          latency="low", callback=self.on_output)
        self.in_stream.start()
        self.out_stream.start()
        self.header.devices = f"{sd.query_devices(in_dev)['name']} → {out_name}"

    def close_audio(self):
        for stream in (self.in_stream, self.out_stream):
            if stream is not None:
                try:
                    stream.abort()
                    stream.close()
                except sd.PortAudioError:
                    pass
        self.in_stream = self.out_stream = None

    def restart_audio(self, reason):
        say(f"  ({reason} — reopening audio devices)")
        with self.audio_lock:
            self.close_audio()
            # Re-scan devices so newly connected headphones are found.
            sd._terminate()
            sd._initialize()
            try:
                self.open_audio()
                say(f"  (audio: {self.header.devices})")
            except (SystemExit, sd.PortAudioError) as e:
                say(f"  (couldn't open audio yet: {e} — retrying)")
                self.close_audio()

    def audio_watchdog(self):
        """Reopen audio if the output device changed or a stream stopped delivering."""
        while True:
            time.sleep(1)
            now = time.time()
            if self.in_stream is None:
                self.restart_audio("audio not running")
            elif self.args.output is None and default_output_id() != self.default_out:
                self.restart_audio("output device changed")
            elif now - self.last_out > 2 or now - self.last_in > 2:
                self.restart_audio("audio stream stalled")

    # --- audio callbacks (keep these fast) ---

    def on_input(self, indata, frames, t, status):
        self.last_in = time.time()
        mono = indata.mean(axis=1)
        self.original.push(mono)
        self.pending = np.concatenate([self.pending, resample(mono, self.rate, API_RATE)])
        size = int(API_RATE * CHUNK_SEC)
        while len(self.pending) >= size:
            self.chunks.put(self.pending[:size].copy())
            self.pending = self.pending[size:]

    def on_output(self, outdata, frames, t, status):
        self.last_out = time.time()
        english = self.english.pull(frames)
        # Smoothly lower the Spanish while English plays, so the English is clearer.
        target = DUCK_GAIN if english.any() else 1.0
        self.duck += (target - self.duck) * 0.2
        mix = self.original.pull(frames) * self.args.original_volume * self.duck + english
        outdata[:] = np.clip(mix, -1, 1)[:, None]

    # --- connection ---

    def connect(self):
        conn = self.client.realtime.translations.connect(model=MODEL).__enter__()
        audio_input = {"transcription": {"model": TRANSCRIBE_MODEL}} if self.show_spanish else {}
        conn.session.update(session={"audio": {"input": audio_input, "output": {"language": "en"}}})
        threading.Thread(target=self.receive_loop, args=(conn,), daemon=True).start()
        return conn

    def ensure_connected(self):
        """Return a live connection, retrying with backoff until one opens."""
        with self.conn_lock:
            if self.conn is not None:
                return self.conn
        started, delay, attempt = time.time(), 1, 1
        while True:
            self.header.set_status("◌ Connecting…" if attempt == 1 else
                                   f"⚠ Reconnecting (attempt {attempt})…")
            try:
                conn = self.connect()
                break
            except (openai.OpenAIError, OSError) as e:
                say(f"  (couldn't connect: {e} — retrying in {delay}s)")
                time.sleep(delay)
                delay, attempt = min(delay * 2, 15), attempt + 1
        with self.conn_lock:
            self.conn = conn
        if time.time() - started > STALE_BACKLOG_SEC:
            # Long outage: skip the audio that piled up rather than translate it late.
            while not self.chunks.empty():
                self.chunks.get_nowait()
        return conn

    def drop_connection(self, conn, reason=None):
        with self.conn_lock:
            if self.conn is not conn:
                return  # already replaced
            self.conn = None
        if reason:
            say(f"  ({reason})")
        # Close in the background: closing cleanly can hang on a dead connection.
        threading.Thread(target=self._close_quietly, args=(conn,), daemon=True).start()

    @staticmethod
    def _close_quietly(conn):
        try:
            conn.close()
        except Exception:
            pass

    def send_loop(self):
        """Send audio only while someone is talking; disconnect after a long silence."""
        pre_roll = collections.deque(maxlen=int(PRE_ROLL_SEC / CHUNK_SEC))
        last_talk = time.time() - TAIL_SEC  # start paused, but not "idle for ages"
        while True:
            chunk = self.chunks.get()
            now = time.time()
            if np.sqrt(np.mean(chunk ** 2)) > SPEECH_RMS:
                last_talk = now
            quiet = now - last_talk
            # The model only moves forward while it gets audio, so keep sending
            # silence until it has finished speaking the English.
            english_done = now - self.last_english > OUTPUT_SETTLE_SEC
            if quiet > MAX_TAIL_SEC or (quiet > TAIL_SEC and english_done):
                pre_roll.append(chunk)
                if self.conn is not None and now - last_talk > IDLE_DISCONNECT_SEC:
                    self.drop_connection(self.conn, "no one talking for a minute — disconnected to save money")
                self.header.set_status("○ Paused: no one talking (nothing sent)"
                                       if self.conn is not None else
                                       "○ Idle: disconnected until someone talks")
                continue
            conn = self.ensure_connected()
            to_send = list(pre_roll) + [chunk]
            pre_roll.clear()
            try:
                for c in to_send:
                    conn.session.input_audio_buffer.append(audio=base64.b64encode(to_pcm16(c)).decode())
                    self.header.add(CHUNK_SEC)
                self.header.set_status("● Translating")
            except Exception as e:
                self.drop_connection(conn, f"connection lost while sending: {e} — reconnecting")

    def receive_loop(self, conn):
        try:
            for event in conn:
                if event.type == "session.output_audio.delta":
                    pcm = np.frombuffer(base64.b64decode(event.delta), dtype=np.int16)
                    if np.abs(pcm).max(initial=0) > 300:  # real speech, not silent padding
                        self.last_english = time.time()
                    rate = event.sample_rate or API_RATE
                    if self.args.mode != "subtitles":  # subtitles only: don't play the English
                        self.english.push(resample(pcm.astype(np.float32) / 32768, rate, self.rate))
                elif event.type == "session.output_transcript.delta":
                    self.transcript.add("en", event.delta)
                elif event.type == "session.input_transcript.delta":
                    self.transcript.add("es", event.delta)
                elif event.type == "error":
                    say(f"  [error] {event.error.message}")
                elif event.type == "session.closed":
                    self.drop_connection(conn, "session ended by OpenAI — will reconnect when someone talks")
                    return
        except Exception as e:
            self.drop_connection(conn, f"connection lost: {e} — will reconnect")

    # --- safety: never keep paying when nobody is there ---

    def safety_loop(self):
        away_limit = self.args.away_minutes * 60
        warned = False
        while True:
            time.sleep(2)
            idle = seconds_since_input()
            if idle >= away_limit:
                self.shutdown(f"No keyboard or mouse activity for {self.args.away_minutes} min, "
                              "so the translator stopped to avoid charges.")
            elif idle >= away_limit - AWAY_WARNING_SEC:
                left = int(away_limit - idle)
                self.header.warning = f"⚠ Away? Move the mouse or press a key within {left}s or the app stops"
                if not warned:
                    warned = True
                    say(f"  (no activity for a while — stopping in {left}s unless you move the mouse)\a")
            else:
                self.header.warning, warned = "", False
            if self.header.today_cost() >= self.args.max_cost:
                self.shutdown(f"Reached today's ${self.args.max_cost:.2f} spending limit, so the "
                              "translator stopped. It resets at midnight.")

    def shutdown(self, reason):
        restore_terminal()
        self.header.stop()
        say(f"Stopped: {reason}")
        if self.speakers:
            self.speakers.restore_output()
        notify(reason)
        os._exit(0)  # exit now: closing the websocket cleanly can hang

    def run(self):
        if self.header.today_cost() >= self.args.max_cost:
            raise SystemExit(f"Today's ${self.args.max_cost:.2f} spending limit is already used "
                             f"(~${self.header.today_cost():.2f}). It resets at midnight, or start with "
                             "a higher limit, e.g. --max-cost 3")
        self.open_audio()          # fail fast at startup if devices are wrong
        self.conn = self.connect()  # ...or if the API key or network is wrong
        self.header.start()
        if self.speakers:
            self.speakers.start()  # only now, so a failed start never leaves Discord on BlackHole
        for target in (self.send_loop, self.transcript.flush_loop, self.audio_watchdog,
                       self.safety_loop):
            threading.Thread(target=target, daemon=True).start()
        try:
            if self.subtitles:
                self.subtitles.run()  # the window needs the main thread; returns on Ctrl+C
            else:
                while True:
                    time.sleep(1)
        except KeyboardInterrupt:
            pass
        restore_terminal()
        self.header.stop()
        say("Stopped.")
        if self.speakers:
            self.speakers.restore_output()
        os._exit(0)  # exit now: closing the websocket cleanly can hang


def plain_words(text):
    """Lowercase words without accents (sí -> si), keeping apostrophes (I'm)."""
    plain = unicodedata.normalize("NFD", text.lower().replace("’", "'"))
    plain = "".join(c for c in plain if not unicodedata.combining(c))
    return re.findall(r"[a-z]+(?:'[a-z]+)?", plain)


def is_obvious(text):
    """True for lines like "Okay, sí", "No, no" or "jajaja" that need no subtitle."""
    words = plain_words(text)
    return bool(words) and all(w in OBVIOUS_WORDS or OBVIOUS_SOUNDS.fullmatch(w) for w in words)


def is_english(text):
    """True when the line is clearly English already (mixed Spanglish still gets translated)."""
    words = plain_words(text)
    english = sum(w in ENGLISH_WORDS for w in words)
    spanish = sum(w in SPANISH_WORDS for w in words)
    return english >= 2 and english > 2 * spanish


class SessionLog:
    """Keeps every sentence of a run for later review: sessions/<start time>/clips/0001.wav
    plus one JSON line per sentence in log.jsonl (what was heard, shown, or skipped and why)."""

    def __init__(self, meta):
        self.dir = os.path.join(SESSIONS_DIR, datetime.now().strftime("%Y-%m-%d_%H%M%S"))
        os.makedirs(os.path.join(self.dir, "clips"))
        with open(os.path.join(self.dir, "meta.json"), "w") as f:
            json.dump(meta, f, ensure_ascii=False, indent=1)
        self.log = open(os.path.join(self.dir, "log.jsonl"), "a", encoding="utf-8")
        self.count = 0
        self.lock = threading.Lock()

    def add(self, audio, record):
        with self.lock:
            self.count += 1
            clip = f"clips/{self.count:04d}.wav"
            with open(os.path.join(self.dir, clip), "wb") as f:
                f.write(to_wav(audio, API_RATE))
            self.log.write(json.dumps({"clip": clip, **record}, ensure_ascii=False) + "\n")
            self.log.flush()


def copies_hint(text, hint_words):
    """True when speech-to-text seems to have echoed the hint instead of hearing speech: every
    word is a hint word (a lone "güey" or name), or 3+ hint words in a row (the list itself)."""
    words = plain_words(text)
    if " ".join(plain_words(STT_CONTEXT)[:3]) in " ".join(words):
        return True  # "Amigos mexicanos platicando...": the hint's opening sentence
    hits = [w in hint_words for w in words]
    return bool(hits) and (all(hits) or any(all(hits[i:i + 3]) for i in range(len(hits) - 2)))


def spanish_only(text):
    """Drop words written with letters Spanish doesn't use (speech-to-text sometimes turns
    noise into Hindi, Yoruba, Japanese, ...). Returns "" if the line is mostly such words."""
    words = re.findall(r"[^\W\d_]+", text)
    foreign = [w for w in words if not set(w.lower()) <= SPANISH_LETTERS]
    if not words or len(foreign) > len(words) * MAX_FOREIGN_SHARE:
        return ""
    if foreign:
        text = re.sub(r"[^\W\d_]+", lambda m: "" if m.group() in foreign else m.group(), text)
        text = re.sub(r"\s+", " ", text).strip()
    return text


class SubtitleInterpreter(RealtimeInterpreter):
    """Subtitles only, without paying for English audio: each sentence goes to
    speech-to-text, then the Spanish text is translated by a small text model."""

    def __init__(self, args):
        super().__init__(args)
        self.header.price = SUB_STT_PRICE
        self.sentences = queue.Queue()
        self.history = collections.deque(maxlen=CONTEXT_LINES)
        self.settings = dict(DEFAULT_SETTINGS)  # flipped with number keys while running
        self.header.extra = self.switches_line
        self.session = None
        if not args.no_save:
            self.session = SessionLog({"stt_model": SUB_STT_MODEL, "translate_model": SUB_TRANSLATE_MODEL,
                                       "stt_context": STT_CONTEXT, "game_words": GAME_WORDS,
                                       "slang_words": SLANG_WORDS, "quiet_peak_db": QUIET_PEAK_DB,
                                       "args": vars(args)})
            say(f"  (saving each sentence for review in {self.session.dir}/)")

    def connect(self):
        # No live connection in this mode; just fail fast if the API key or model is wrong.
        self.client.models.retrieve(SUB_TRANSLATE_MODEL)
        return None

    def switches_line(self):
        return "Keys: " + "   ".join(f"[{key}] {label} {'ON' if self.settings[name] else 'OFF'}"
                                     for key, (name, label) in SWITCHES.items())

    def key_loop(self):
        """Flip a switch when its number key is pressed (no Enter needed)."""
        global saved_terminal
        if not sys.stdin.isatty():
            return
        saved_terminal = termios.tcgetattr(sys.stdin)
        keys = termios.tcgetattr(sys.stdin)
        keys[3] &= ~(termios.ICANON | termios.ECHO)  # one key at a time, not shown; Ctrl+C still works
        termios.tcsetattr(sys.stdin, termios.TCSADRAIN, keys)
        while True:
            key = sys.stdin.read(1)
            if key in SWITCHES:
                name, label = SWITCHES[key]
                self.settings[name] = not self.settings[name]
                say(f"  ({label} {'ON' if self.settings[name] else 'OFF'})")

    def send_loop(self):
        """Cut the audio into sentences at pauses; nothing is sent while no one talks."""
        threading.Thread(target=self.work_loop, daemon=True).start()
        threading.Thread(target=self.key_loop, daemon=True).start()
        pre_roll = collections.deque(maxlen=int(PRE_ROLL_SEC / CHUNK_SEC))
        current, loud_sec, quiet_sec = [], 0.0, 0.0
        while True:
            chunk = self.chunks.get()
            loud = np.sqrt(np.mean(chunk ** 2)) > SPEECH_RMS
            talking = self.speakers.talking_now() if self.speakers else set()
            if not current:
                if not loud:
                    pre_roll.append(chunk)
                    self.header.set_status("○ Paused: no one talking (nothing sent)")
                    continue
                current, loud_sec, quiet_sec, owner = list(pre_roll), 0.0, 0.0, None
                started = time.time() - len(pre_roll) * CHUNK_SEC
                self.header.set_status("● Listening")
            elif owner and talking and owner not in talking:
                # Whoever started this sentence stopped and someone else is talking: cut here,
                # so two people's words don't end up in one line.
                if loud_sec >= MIN_SPEECH_SEC:
                    self.sentences.put((np.concatenate(current), started, time.time() - CHUNK_SEC))
                    current, loud_sec, quiet_sec = [], 0.0, 0.0
                    started = time.time() - CHUNK_SEC
                owner = None
            if owner is None and len(talking) == 1:
                owner = next(iter(talking))
            current.append(chunk)
            if loud:
                loud_sec, quiet_sec = loud_sec + CHUNK_SEC, 0.0
            else:
                quiet_sec += CHUNK_SEC
            if quiet_sec >= SENTENCE_END_SEC or len(current) * CHUNK_SEC >= MAX_SENTENCE_SEC:
                if loud_sec >= MIN_SPEECH_SEC:
                    self.sentences.put((np.concatenate(current), started, time.time() - quiet_sec))
                current = []
                pre_roll.clear()

    def work_loop(self):
        while True:
            audio, started, ended = self.sentences.get()
            try:
                self.handle(audio, started, ended)
            except openai.OpenAIError as e:
                say(f"  [error] {type(e).__name__}: {e}")

    def handle(self, audio, started, ended):
        record = {"time": datetime.fromtimestamp(started).strftime("%H:%M:%S"),
                  "seconds": round(len(audio) / API_RATE, 1)}
        begun = time.time()
        try:
            self.translate_sentence(audio, started, ended, record)
        except openai.OpenAIError as e:
            record["error"] = f"{type(e).__name__}: {e}"
            raise
        finally:
            record["process_sec"] = round(time.time() - begun, 1)
            if self.session:
                self.session.add(audio, record)

    def translate_sentence(self, audio, started, ended, record):
        settings = dict(self.settings)
        chunks = audio[: len(audio) // 4800 * 4800].reshape(-1, 4800)  # 0.2 s pieces
        peak_db = 20 * np.log10(max(np.sqrt((chunks ** 2).mean(axis=1)).max(initial=0), 1e-7))
        # Who said what helps the translator follow replies like "yo tampoco" (me neither).
        speaker = self.speakers.who(started, ended) if self.speakers else None
        record.update(settings=settings, peak_db=round(peak_db, 1), speaker=speaker)
        if settings["quiet_filter"] and peak_db < QUIET_PEAK_DB:
            record["skipped"] = "quiet"
            return  # too quiet to be real speech: don't even send it
        self.header.add(len(audio) / API_RATE)

        names = self.speakers.channel_names() if self.speakers else []
        hint_words, extra = set(), {}
        if settings["hint"]:
            words = GAME_WORDS + (SLANG_WORDS if settings["slang_in_hint"] else [])
            hint = f"{STT_CONTEXT} Palabras: {', '.join(words)}."
            if names:
                hint += f" Nombres: {', '.join(names)}."
            hint_words = {w for w in plain_words(" ".join(words + names))
                          if len(w) >= 3 and w not in SPANISH_WORDS}  # not "de" from a name
            extra = {"prompt": hint}
            record["hint_names"] = names
        heard = self.client.audio.transcriptions.create(
            model=SUB_STT_MODEL, language="es",
            file=("sentence.wav", to_wav(audio, API_RATE), "audio/wav"), **extra,
        ).text.strip()
        spanish = spanish_only(heard)
        record.update(heard=heard, spanish=spanish)
        skip = ("noise" if not spanish
                else "hint-copy" if settings["hint_copy_filter"] and copies_hint(spanish, hint_words)
                else "obvious" if is_obvious(spanish)
                else "english" if is_english(spanish) else None)
        if skip:
            record["skipped"] = skip
            return  # noise, or clear without a subtitle: don't show it or pay to translate it
        context = "\n".join(f"- {who or 'Someone'}: {es} => {en}"
                            for who, es, en in self.history) or "(none)"
        by = f" (said by {speaker})" if speaker else ""
        response = self.client.chat.completions.create(
            model=SUB_TRANSLATE_MODEL,
            reasoning_effort="none",
            messages=[{"role": "system", "content": SYSTEM_PROMPT},
                      {"role": "user", "content": f"Recent conversation:\n{context}\n\n"
                                                  f"New line to translate{by}:\n{spanish}"}],
        )
        price_in, price_out = SUB_TOKEN_PRICES
        self.header.add_cost(response.usage.prompt_tokens * price_in
                             + response.usage.completion_tokens * price_out)
        english = (response.choices[0].message.content or "").strip()
        record["english"] = english
        if not english or english == "[skip]" or plain_words(english) == plain_words(spanish):
            record["skipped"] = "translator" if english == "[skip]" else "unchanged"
            return  # nothing to translate, or it was already English (or just a name)
        self.history.append((speaker, spanish, english))
        self.transcript.print_line(spanish, english, speaker)
        if self.subtitles:
            self.subtitles.show_line(english, speaker)


def main():
    load_dotenv()
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--input", default="BlackHole", help="device to record (default: BlackHole)")
    p.add_argument("--output", help="device to play to (default: your Mac's current output, "
                                    "and follow it when it changes)")
    p.add_argument("--original-volume", type=float,
                   help="volume of the original Spanish, 0 to 1 "
                        "(default: 0.25, or 1 with --mode subtitles)")
    p.add_argument("--no-spanish-text", action="store_true",
                   help="don't show the Spanish text (saves ~15%%)")
    p.add_argument("--away-minutes", type=float, default=20,
                   help="stop after this long with no keyboard/mouse activity (default: 20)")
    p.add_argument("--max-cost", type=float, default=2.00,
                   help="daily spending limit in dollars, across all runs; resets at midnight (default: 2.00)")
    p.add_argument("--mode", choices=["speech", "subtitles", "both"], default="speech",
                   help="speech: speak the English (default); subtitles: show the English in a "
                        "floating window you can drag anywhere, no English audio, ~4x cheaper "
                        "but appears after each sentence; both: speak and show")
    p.add_argument("--no-save", action="store_true",
                   help=f"subtitles mode: don't keep each sentence's audio and results in {SESSIONS_DIR}/")
    p.add_argument("--subtitle-size", type=int, default=26, help="subtitle font size (default: 26)")
    args = p.parse_args()
    if args.original_volume is None:
        args.original_volume = 1.0 if args.mode == "subtitles" else 0.25
    try:
        interpreter = SubtitleInterpreter if args.mode == "subtitles" else RealtimeInterpreter
        interpreter(args).run()
    except KeyboardInterrupt:
        print("Stopped.")


if __name__ == "__main__":
    main()
