"""Who is talking in your Discord voice channel, from the Discord app's local RPC API.

Needs a Discord application of your own (discord.com/developers): put its Client ID and
Client Secret in .env as DISCORD_CLIENT_ID / DISCORD_CLIENT_SECRET. The first run shows an
"Authorize" popup in Discord; the token is then kept in discord_token.json.
"""

import json
import os
import socket
import struct
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

TOKEN_FILE = "discord_token.json"
SCOPES = ["rpc", "rpc.voice.read"]
REDIRECT_URI = "http://localhost"  # must also be listed under OAuth2 → Redirects in your app
HANDSHAKE, FRAME = 0, 1
KEEP_SEC = 120  # forget who spoke longer ago than this


class DiscordSpeakers:
    def __init__(self, client_id, client_secret, log=print):
        self.client_id, self.client_secret, self.log = client_id, client_secret, log
        self.names = {}       # user id -> name shown in the call
        self.talking = {}     # user id -> when they started talking
        self.spoke = []       # (user id, start, end) of finished stretches of talking
        self.me = None        # your own user id (you don't hear yourself)
        self.channel = None
        self.lock = threading.Lock()
        self.sock = None

    # --- public ---

    def start(self):
        threading.Thread(target=self._run, daemon=True).start()

    def who(self, start, end):
        """Name of whoever talked most between these two times, or None."""
        with self.lock:
            now = time.time()
            stretches = self.spoke + [(u, t, now) for u, t in self.talking.items()]
            overlap = {}
            for user, s, e in stretches:
                o = min(e, end) - max(s, start)
                if o > 0 and user != self.me:
                    overlap[user] = overlap.get(user, 0) + o
        if not overlap:
            return None
        user = max(overlap, key=overlap.get)
        return self.names.get(user, "?")

    # --- connection ---

    def _run(self):
        warned = False
        while True:
            try:
                self._connect()
                self._session()
            except (OSError, RuntimeError) as e:  # URLError and ConnectionError are OSErrors
                if not warned:
                    self.log(f"  (speaker names unavailable: {e} — retrying every 10s)")
                    warned = True
            else:
                warned = False
            with self.lock:
                self.talking.clear()
            time.sleep(10)

    def _connect(self):
        base = os.environ.get("TMPDIR", "/tmp/")
        for i in range(10):
            path = os.path.join(base, f"discord-ipc-{i}")
            if os.path.exists(path):
                self.sock = socket.socket(socket.AF_UNIX)
                self.sock.connect(path)
                break
        else:
            raise ConnectionError("Discord isn't running")
        self._send(HANDSHAKE, {"v": 1, "client_id": self.client_id})
        ready = self._recv()
        if ready.get("evt") != "READY":
            raise RuntimeError(ready.get("message") or ready.get("data", {}).get("message", "handshake failed"))

    def _session(self):
        auth = self._command("AUTHENTICATE", {"access_token": self._token()})
        self.me = auth["user"]["id"]
        self.log("  (speaker names: connected to Discord)")
        self._subscribe("VOICE_CHANNEL_SELECT")
        self._watch(self._command("GET_SELECTED_VOICE_CHANNEL", {}))
        while True:
            msg = self._recv()
            evt, data = msg.get("evt"), msg.get("data") or {}
            if msg.get("cmd") != "DISPATCH":
                if evt == "ERROR":
                    self.log(f"  (speaker names: {msg['cmd']} failed: {data.get('message')})")
                elif msg.get("cmd") == "GET_SELECTED_VOICE_CHANNEL":
                    self._watch(data)
                continue
            now = time.time()
            if evt == "SPEAKING_START":
                with self.lock:
                    self.talking.setdefault(data["user_id"], now)
                if data["user_id"] not in self.names:
                    self._send_command("GET_SELECTED_VOICE_CHANNEL", {})  # someone new joined
            elif evt == "SPEAKING_STOP":
                with self.lock:
                    started = self.talking.pop(data["user_id"], None)
                    if started is not None:
                        self.spoke.append((data["user_id"], started, now))
                    self.spoke = [s for s in self.spoke if s[2] > now - KEEP_SEC]
            elif evt == "VOICE_CHANNEL_SELECT":
                self._send_command("GET_SELECTED_VOICE_CHANNEL", {})  # you switched channels

    def _watch(self, channel):
        """Learn everyone's names in your voice channel and listen for who's talking."""
        if not channel:
            return
        for state in channel.get("voice_states", []):
            user = state["user"]
            self.names[user["id"]] = state.get("nick") or user.get("global_name") or user["username"]
        if channel["id"] != self.channel:
            self.channel = channel["id"]
            for evt in ("SPEAKING_START", "SPEAKING_STOP"):
                self._subscribe(evt, {"channel_id": channel["id"]})

    # --- OAuth: authorize once in Discord, then reuse/refresh the saved token ---

    def _token(self):
        try:
            with open(TOKEN_FILE) as f:
                saved = json.load(f)
            if saved["expires_at"] > time.time() + 60:
                return saved["access_token"]
            return self._exchange(grant_type="refresh_token", refresh_token=saved["refresh_token"])
        except (FileNotFoundError, KeyError, ValueError, RuntimeError):
            pass
        self.log("  (speaker names: click Authorize in the Discord popup)")
        code = self._command("AUTHORIZE", {"client_id": self.client_id, "scopes": SCOPES})["code"]
        return self._exchange(grant_type="authorization_code", code=code, redirect_uri=REDIRECT_URI)

    def _exchange(self, **grant):
        body = urllib.parse.urlencode({"client_id": self.client_id,
                                       "client_secret": self.client_secret, **grant}).encode()
        # Discord rejects urllib's default User-Agent.
        request = urllib.request.Request("https://discord.com/api/oauth2/token", data=body,
                                         headers={"User-Agent": "discord-translator (local)"})
        try:
            with urllib.request.urlopen(request, timeout=15) as r:
                token = json.load(r)
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"token request failed: {e.code} {e.read().decode()[:200]}")
        with open(TOKEN_FILE, "w") as f:
            json.dump({"access_token": token["access_token"], "refresh_token": token["refresh_token"],
                       "expires_at": time.time() + token["expires_in"]}, f)
        return token["access_token"]

    # --- IPC framing: 4-byte opcode, 4-byte length, JSON ---

    def _send(self, op, payload):
        body = json.dumps(payload).encode()
        self.sock.sendall(struct.pack("<II", op, len(body)) + body)

    def _recv(self):
        op, length = struct.unpack("<II", self._read(8))
        msg = json.loads(self._read(length))
        if op != FRAME and op != HANDSHAKE:
            raise ConnectionError(f"Discord closed the connection: {msg.get('message', msg)}")
        return msg

    def _read(self, n):
        data = b""
        while len(data) < n:
            part = self.sock.recv(n - len(data))
            if not part:
                raise ConnectionError("Discord closed the connection")
            data += part
        return data

    def _send_command(self, cmd, args, evt=None):
        msg = {"cmd": cmd, "args": args, "nonce": str(uuid.uuid4())}
        if evt:
            msg["evt"] = evt
        self._send(FRAME, msg)
        return msg["nonce"]

    def _command(self, cmd, args):
        """Send a command and wait for its reply (used before events start flowing)."""
        nonce = self._send_command(cmd, args)
        while True:
            msg = self._recv()
            if msg.get("nonce") == nonce:
                if msg.get("evt") == "ERROR":
                    raise RuntimeError(f"{cmd}: {msg['data'].get('message')}")
                return msg.get("data")

    def _subscribe(self, evt, args=None):
        self._send_command("SUBSCRIBE", args or {}, evt=evt)
