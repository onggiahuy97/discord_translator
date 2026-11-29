"""Floating subtitle window: always on top, borderless, drag it anywhere with the mouse."""

import queue
import signal
import time
import tkinter as tk

MAX_CHARS = 160      # show only the end of a long line, so the box stays small
IDLE_SEC = 8.0       # after this long with no new text, show the placeholder again
PLACEHOLDER = "Subtitles · drag to move"


class Subtitles:
    def __init__(self, font_size=26):
        self.updates = queue.Queue()  # text from other threads; Tk itself is main-thread only
        self.last_text = 0.0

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

        # Start near the bottom center of the screen.
        x = (self.root.winfo_screenwidth() - width) // 2
        y = int(self.root.winfo_screenheight() * 0.78)
        self.root.geometry(f"{width}x{font_size * 3}+{x}+{y}")
        self.root.update_idletasks()
        self.root.geometry("")  # then let the height follow the text
        self._float_over_fullscreen()

        for widget in (self.root, self.label):
            widget.bind("<Button-1>", self._start_drag)
            widget.bind("<B1-Motion>", self._drag)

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

    def show(self, text):
        """Set the subtitle text. Safe to call from any thread."""
        self.updates.put(text)

    def _poll(self):
        text = None
        while not self.updates.empty():
            text = self.updates.get_nowait()
        if text:
            if len(text) > MAX_CHARS:
                text = "…" + text[-MAX_CHARS:].split(" ", 1)[-1]
            self.label.config(text=text, fg="white")
            self.last_text = time.time()
        elif self.last_text and time.time() - self.last_text > IDLE_SEC:
            self.label.config(text=PLACEHOLDER, fg="gray60")
            self.last_text = 0.0
        self.root.after(50, self._poll)

    def run(self):
        """Run the window on the main thread until Ctrl+C."""
        signal.signal(signal.SIGINT, lambda *_: self.root.quit())
        self.root.after(50, self._poll)  # polling also lets Python notice Ctrl+C
        self.root.mainloop()
