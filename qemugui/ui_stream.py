"""What an AV Mac's stream inputs are playing: shown in the main window
while the selected machine runs with a stream input. The machine's own
source starts with it (see MainWindow.start_stream); here another one can
be played, or the stream stopped.
"""

from __future__ import annotations

import os
import tkinter as tk
from tkinter import ttk, filedialog, simpledialog
from typing import Callable

from . import stream
from .ui_machine import GREY, MEDIA_TYPES


class StreamPanel(ttk.LabelFrame):
    def __init__(self, master, play: Callable[[stream.StreamSource | None], None],
                 status_of: Callable[[], str]):
        """@play starts a source for the selected machine (None: its own
        source), or stops with a source of kind NONE."""
        super().__init__(master, text="Video & sound in", padding=6)
        self.play = play
        self.status_of = status_of
        self.last_dir: str | None = None
        self.status = tk.StringVar(value="")
        ttk.Label(self, textvariable=self.status, width=52).grid(
            row=0, column=0, columnspan=5, sticky="w", pady=(0, 4))
        buttons = [("Play file…", self.play_file), ("Web address…", self.play_url),
                   ("Test picture", lambda: self.play(stream.StreamSource(kind=stream.TEST))),
                   ("Its own source", lambda: self.play(None)),
                   ("Stop", lambda: self.play(stream.StreamSource(kind=stream.NONE)))]
        for i, (text, cmd) in enumerate(buttons):
            ttk.Button(self, text=text, command=cmd).grid(row=1, column=i, padx=2, sticky="w")
        ttk.Label(self, foreground=GREY, text=(
            "Watch it in Apple Video Player; the sound goes to the Mac's sound input.")).grid(
            row=2, column=0, columnspan=5, sticky="w", pady=(4, 0))

    def refresh(self):
        self.status.set(self.status_of())

    def play_file(self):
        path = filedialog.askopenfilename(parent=self, title="The movie or sound to play",
                                          filetypes=MEDIA_TYPES,
                                          initialdir=self.last_dir or None)
        if not path:
            return
        self.last_dir = os.path.dirname(path)
        self.play(stream.StreamSource(kind=stream.FILE, path=path, repeat=True))

    def play_url(self):
        url = simpledialog.askstring("Web address", "The address of a video or radio "
                                     "stream:", parent=self)
        if url and url.strip():
            self.play(stream.StreamSource(kind=stream.URL, path=url.strip()))
