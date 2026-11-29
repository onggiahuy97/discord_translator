"""Floating subtitle window: always on top, borderless, drag it anywhere with the mouse."""

import json
import math
import queue
import signal
import time
import tkinter as tk

MAX_CHARS = 160      # live text: show only the end of a long line, so the box stays small
PAGE_CHARS = 160     # queued lines longer than this are split into pages
READ_CHARS_PER_SEC = 15  # keep each queued line up long enough to read at this speed...
MIN_SHOW_SEC = 1.5       # ...and never shorter than this, even when catching up
PLACEHOLDER = "Subtitles · drag to move"  # shown until the first line arrives
POSITION_FILE = "subtitles.json"          # where you last dragged the window


class Subtitles:
    def __init__(self, font_size=26):
        self.updates = queue.Queue()  # live text from other threads; Tk itself is main-thread only
        self.lines = queue.Queue()    # finished lines waiting their turn
        self.next_at = 0.0            # when the current queued line may be replaced

        self.root = tk.Tk()
        self.root.overrideredirect(True)           # no title bar
        self.root.attributes("-topmost", True)     # stay above other windows
        self.root.attributes("-alpha", 0.85)
        self.root.configure(bg="black")

        width = int(self.root.winfo_screenwidth() * 0.6)
        self.label = tk.Label(self.root, text=PLACEHOLDER, fg="gray60", bg="black",
                              font=("Helvetica", font_size, "bold"), wraplength=width - 40,
                              justify="center", padx=20, pady=12)
        self.label.pack(fill="both", expand=True)

        # Start near the bottom center of the screen...
        x = (self.root.winfo_screenwidth() - width) // 2
        y = int(self.root.winfo_screenheight() * 0.78)
        self.root.geometry(f"{width}x{font_size * 3}+{x}+{y}")
        self.root.update_idletasks()
        self.root.geometry("")  # then let the height follow the text
        self._float_over_fullscreen()
        # ...or where you left it last time. Moved once the window is up: macOS keeps a
        # window that is still being created on the main display.
        saved = load_position()
        if saved:
            self.root.after(100, lambda: self.root.geometry(f"+{saved[0]}+{saved[1]}"))

        for widget in (self.root, self.label):
            widget.bind("<Button-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._drag)
            widget.bind("<ButtonRelease-1>", self._save_position)

    @staticmethod
    def _float_over_fullscreen():
        """Let the window show on every Space, including full-screen games, above them."""
        import AppKit
        app = AppKit.NSApplication.sharedApplication()
        # A background ("accessory") app is allowed over other apps' full-screen Spaces;
        # this also hides the Python icon from the Dock.
        app.setActivationPolicy_(AppKit.NSApplicationActivationPolicyAccessory)
        for window in app.windows():
            window.setCollectionBehavior_(AppKit.NSWindowCollectionBehaviorCanJoinAllSpaces
                                          | AppKit.NSWindowCollectionBehaviorFullScreenAuxiliary
                                          | AppKit.NSWindowCollectionBehaviorStationary)
            window.setLevel_(AppKit.NSStatusWindowLevel)
            window.setHidesOnDeactivate_(False)

    def _start_drag(self, event):
        self.drag_from = (event.x_root - self.root.winfo_x(), event.y_root - self.root.winfo_y())

    def _drag(self, event):
        dx, dy = self.drag_from
        self.root.geometry(f"+{event.x_root - dx}+{event.y_root - dy}")

    def _save_position(self, event=None):
        with open(POSITION_FILE, "w") as f:
            json.dump({"x": self.root.winfo_x(), "y": self.root.winfo_y()}, f)

    def show(self, text):
        """Replace the text right away (for live, word-by-word text). Safe from any thread."""
        self.updates.put(text)

    def show_line(self, text, speaker=None):
        """Queue a finished line; each one stays up long enough to read. Safe from any thread."""
        for page in pages(text):
            self.lines.put(f"{speaker}: {page}" if speaker else page)

    def _poll(self):
        text = None
        while not self.updates.empty():
            text = self.updates.get_nowait()
        if text:
            if len(text) > MAX_CHARS:
                text = "…" + text[-MAX_CHARS:].split(" ", 1)[-1]
            self.label.config(text=text, fg="white")  # stays up until the next line
        elif time.time() >= self.next_at and not self.lines.empty():
            line = self.lines.get_nowait()
            self.label.config(text=line, fg="white")  # stays up until the next line
            read_sec = len(line) / READ_CHARS_PER_SEC
            waiting = self.lines.qsize()
            if waiting >= 2:
                read_sec /= waiting  # falling behind: go faster so the delay doesn't grow
            self.next_at = time.time() + max(MIN_SHOW_SEC, read_sec)
        self.root.after(50, self._poll)

    def run(self):
        """Run the window on the main thread until Ctrl+C."""
        signal.signal(signal.SIGINT, lambda *_: self.root.quit())
        self.root.after(50, self._poll)  # polling also lets Python notice Ctrl+C
        self.root.mainloop()


def pages(text, size=PAGE_CHARS):
    """Split text at spaces into about equal pages of at most `size` characters."""
    words = text.split()
    target = len(text) / max(1, math.ceil(len(text) / size))
    out, current = [], ""
    for word in words:
        if current and len(current) + 1 + len(word) > target:
            out.append(current)
            current = word
        else:
            current = f"{current} {word}".strip()
    return out + [current] if current else out


def load_position():
    """The saved window position, or None if there isn't one or its monitor is gone."""
    try:
        with open(POSITION_FILE) as f:
            saved = json.load(f)
        x, y = int(saved["x"]), int(saved["y"])
    except (FileNotFoundError, KeyError, ValueError, TypeError):
        return None
    return (x, y) if on_a_screen(x, y) else None


def on_a_screen(x, y):
    """Whether a window at x, y (Tk coordinates: top-left of the main display) is visible."""
    import AppKit
    screens = AppKit.NSScreen.screens()
    main_height = screens[0].frame().size.height
    for screen in screens:
        f = screen.frame()  # macOS measures from the bottom-left; convert to top-left
        left, top = f.origin.x, main_height - f.origin.y - f.size.height
        if left <= x + 20 < left + f.size.width and top <= y + 20 < top + f.size.height:
            return True
    return False
