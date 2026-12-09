"""Playing a picture and sound into an AV Mac's stream inputs with ffmpeg.

The emulator listens on two TCP ports (command.av_input_args): YUV4MPEG2
for the video input, WAV for the sound input. A StreamPlayer runs ffmpeg
into them for one machine: it waits until the machine listens, sends only
what the source has (a radio station has no picture), starts ffmpeg again
when a stream drops or a repeated file ends, and stops when the machine
is gone.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import paths

# source kinds
NONE, TEST, FILE, URL, DEVICE = "none", "test", "file", "url", "device"

SOURCE_KINDS = {
    NONE: "Nothing",
    TEST: "Test picture and tone",
    FILE: "File",
    URL: "Web address",
    DEVICE: "Capture device",
}

WAIT_FOR_MACHINE = 180      # seconds: a machine starting up
RETRY = 2                   # seconds between ffmpeg runs
PROBE_TIMEOUT = 20


@dataclass
class StreamSource:
    kind: str = NONE
    path: str = ""              # FILE: a file; URL: the address
    repeat: bool = True         # FILE: start again at the end
    video_device: str = ""      # DEVICE: names as ffmpeg lists them
    audio_device: str = ""
    name: str = ""              # a station's name, from a stations file

    def to_dict(self) -> dict:
        d = {"kind": self.kind, "path": self.path, "repeat": self.repeat,
             "video_device": self.video_device, "audio_device": self.audio_device}
        if self.name:
            d["name"] = self.name
        return d

    @classmethod
    def from_dict(cls, d) -> "StreamSource":
        if not isinstance(d, dict):
            return cls()
        kind = d.get("kind")
        return cls(kind=kind if kind in SOURCE_KINDS else NONE,
                   path=str(d.get("path", "") or ""),
                   repeat=bool(d.get("repeat", True)),
                   video_device=str(d.get("video_device", "") or ""),
                   audio_device=str(d.get("audio_device", "") or ""),
                   name=str(d.get("name", "") or ""))

    def describe(self) -> str:
        if self.name:
            return self.name
        if self.kind == FILE:
            return os.path.basename(self.path) or "a file"
        if self.kind == URL:
            return self.path or "a web address"
        if self.kind == DEVICE:
            return " + ".join(x for x in (self.video_device, self.audio_device) if x) \
                or "a capture device"
        return SOURCE_KINDS.get(self.kind, "")


# ---------------- finding ffmpeg

def find_tool(name: str, qemu_dir: str | None = None) -> str | None:
    """ffmpeg or ffprobe: next to the emulator (a release can bring its
    own), on PATH, where Homebrew puts it (a Mac app does not get the
    shell's PATH) or where winget links it (a program started before
    winget changed PATH does not see it)."""
    exe = name + (".exe" if paths.is_windows(paths.HOST_PLATFORM) else "")
    if qemu_dir:
        p = Path(qemu_dir) / exe
        if p.is_file():
            return str(p)
    found = shutil.which(name)
    if found:
        return found
    places = ["/opt/homebrew/bin", "/usr/local/bin"]
    if os.environ.get("LOCALAPPDATA"):
        places.append(os.path.join(os.environ["LOCALAPPDATA"], "Microsoft", "WinGet", "Links"))
    for d in places:
        p = Path(d) / exe
        if p.exists():
            return str(p)
    return None


def _no_window() -> dict:
    if paths.is_windows(paths.HOST_PLATFORM):
        return {"creationflags": subprocess.CREATE_NO_WINDOW}
    return {}


# ---------------- capture devices

def device_format() -> str:
    return "dshow" if paths.is_windows(paths.HOST_PLATFORM) else "avfoundation"


def list_devices(ffmpeg: str) -> tuple[list[str], list[str]]:
    """The host's cameras and sound inputs, as ffmpeg names them."""
    if paths.is_windows(paths.HOST_PLATFORM):
        args = [ffmpeg, "-hide_banner", "-list_devices", "true", "-f", "dshow", "-i", "dummy"]
    else:
        args = [ffmpeg, "-hide_banner", "-f", "avfoundation", "-list_devices", "true",
                "-i", ""]
    try:
        out = subprocess.run(args, capture_output=True, text=True, timeout=15,
                             **_no_window()).stderr
    except (OSError, subprocess.SubprocessError):
        return [], []
    return parse_devices(out)


def parse_devices(text: str) -> tuple[list[str], list[str]]:
    video: list[str] = []
    audio: list[str] = []
    section = None
    for line in text.splitlines():
        low = line.lower()
        if "video devices" in low:
            section = video
            continue
        if "audio devices" in low:
            section = audio
            continue
        # avfoundation: [AVFoundation indev @ 0x..] [0] FaceTime HD Camera
        m = re.search(r"\]\s*\[(\d+)\]\s*(.+?)\s*$", line)
        if m and section is not None:
            # newer ffmpeg adds "[uid:...] [serial:...]"
            section.append(re.sub(r"\s*\[(uid|serial):[^\]]*\]", "", m.group(2)).strip())
            continue
        # dshow: [dshow @ 0x..] "Name" (video) / (audio)
        m = re.search(r'"([^"]+)"\s*\((video|audio)\)', line)
        if m:
            (video if m.group(2) == "video" else audio).append(m.group(1))
    return video, audio


# ---------------- what a source has

def probe(ffprobe: str | None, target: str) -> tuple[bool, bool]:
    """Whether a file or address has a picture and sound. Without ffprobe,
    or if it cannot tell, both are assumed."""
    if not ffprobe:
        return True, True
    try:
        out = subprocess.run(
            [ffprobe, "-v", "error", "-show_entries", "stream=codec_type",
             "-of", "json", target],
            capture_output=True, text=True, timeout=PROBE_TIMEOUT, **_no_window()).stdout
        types = {s.get("codec_type") for s in json.loads(out or "{}").get("streams", [])}
    except (OSError, subprocess.SubprocessError, ValueError):
        return True, True
    if not types:
        return True, True
    # a still picture in a music file (cover art) counts as no picture
    return "video" in types, "audio" in types


def device_numbers(ffmpeg: str, src: StreamSource) -> tuple[str, str]:
    """On a Mac, ffmpeg takes a device by its number: a name can contain
    the ":" that separates camera and sound. The numbers are looked up
    when the stream starts, as they change when devices come and go."""
    video, audio = list_devices(ffmpeg)

    def number(names, name):
        if not name:
            return "none"
        for i, n in enumerate(names):
            if n == name:
                return str(i)
        return name
    return number(video, src.video_device), number(audio, src.audio_device)


def ffmpeg_argv(ffmpeg: str, src: StreamSource, video_port: int | None,
                sound_port: int | None, has_video: bool = True,
                has_audio: bool = True,
                devices: tuple[str, str] | None = None) -> list[str] | None:
    """The ffmpeg command for @src into the ports that are given; None if
    the source has nothing for them. @devices: the Mac's device numbers
    (device_numbers)."""
    argv = [ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin"]
    vin = ain = "0"
    if src.kind == TEST:
        argv += ["-re", "-f", "lavfi", "-i", "testsrc2=size=640x480:rate=30000/1001",
                 "-re", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000"]
        ain = "1"
    elif src.kind in (FILE, URL):
        if src.kind == FILE and src.repeat:
            argv += ["-stream_loop", "-1"]
        argv += ["-re", "-i", src.path]
    elif src.kind == DEVICE:
        has_video = bool(src.video_device)
        has_audio = bool(src.audio_device)
        if paths.is_windows(paths.HOST_PLATFORM):
            parts = []
            if has_video:
                parts.append(f"video={src.video_device}")
            if has_audio:
                parts.append(f"audio={src.audio_device}")
            argv += ["-f", "dshow", "-i", ":".join(parts)]
        else:
            v, a = devices or (src.video_device or "none", src.audio_device or "none")
            if has_video:
                argv += ["-framerate", "30"]
            argv += ["-f", "avfoundation", "-i", f"{v}:{a}"]
    else:
        return None
    outputs = 0
    if video_port and has_video:
        argv += ["-map", f"{vin}:v:0", "-vf", "scale=-2:480", "-r", "30000/1001",
                 "-pix_fmt", "yuv420p", "-f", "yuv4mpegpipe",
                 f"tcp://127.0.0.1:{video_port}"]
        outputs += 1
    if sound_port and has_audio:
        argv += ["-map", f"{ain}:a:0", "-c:a", "pcm_s16le", "-ac", "2", "-ar", "48000",
                 "-flush_packets", "1", "-f", "wav", f"tcp://127.0.0.1:{sound_port}"]
        outputs += 1
    return argv if outputs else None


def _listening(port: int) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1):
            return True
    except OSError:
        return False


# ---------------- the player

@dataclass
class StreamPlayer:
    """ffmpeg playing @source into one machine's stream inputs, on a thread."""
    source: StreamSource
    video_port: int | None
    sound_port: int | None
    qemu_dir: str | None = None
    log_path: Path | None = None
    status: str = "Starting…"
    _stop: threading.Event = field(default_factory=threading.Event)
    _proc: subprocess.Popen | None = None
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        p = self._proc
        if p and p.poll() is None:
            p.terminate()
            try:
                p.wait(timeout=3)
            except subprocess.TimeoutExpired:
                p.kill()

    @property
    def running(self) -> bool:
        return bool(self._thread and self._thread.is_alive())

    def _port(self) -> int:
        return self.video_port or self.sound_port

    def _run(self) -> None:
        ffmpeg = find_tool("ffmpeg", self.qemu_dir)
        if not ffmpeg:
            self.status = ("ffmpeg was not found. On a Mac: brew install ffmpeg; "
                           "or put ffmpeg next to the emulator.")
            return
        # the machine starting up
        self.status = "Waiting for the machine…"
        deadline = time.time() + WAIT_FOR_MACHINE
        while not _listening(self._port()):
            if self._stop.wait(1) or time.time() > deadline:
                self.status = "Stopped: the machine does not listen for a stream."
                return
        has_v = has_a = True
        if self.source.kind in (FILE, URL):
            self.status = f"Looking at {self.source.describe()}…"
            has_v, has_a = probe(find_tool("ffprobe", self.qemu_dir), self.source.path)
        devices = None
        if self.source.kind == DEVICE and not paths.is_windows(paths.HOST_PLATFORM):
            devices = device_numbers(ffmpeg, self.source)
        argv = ffmpeg_argv(ffmpeg, self.source, self.video_port, self.sound_port,
                           has_v, has_a, devices)
        if not argv:
            self.status = "Stopped: the source has no picture or sound for the inputs."
            return
        while not self._stop.is_set():
            self.status = f"Playing {self.source.describe()}"
            started = time.time()
            try:
                log = open(self.log_path, "a", encoding="utf-8") if self.log_path else None
                try:
                    self._proc = subprocess.Popen(
                        argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                        stderr=log or subprocess.DEVNULL, **_no_window())
                    code = self._proc.wait()
                finally:
                    if log:
                        log.close()
            except OSError as e:
                self.status = f"Stopped: ffmpeg could not be started ({e})."
                return
            if self._stop.is_set():
                break
            if not _listening(self._port()):
                self.status = "Stopped: the machine has quit."
                return
            if self.source.kind == FILE and not self.source.repeat and code == 0:
                self.status = f"Finished {self.source.describe()}"
                return
            if time.time() - started < RETRY and code != 0:
                self.status = f"ffmpeg stopped (exit {code}), trying again…"
            if self._stop.wait(RETRY):
                break
        self.status = "Stopped"
