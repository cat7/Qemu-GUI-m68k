"""The Apple TV/FM Radio card in a Quadra 840AV (QEMU: -M q840av,tv-tuner=on).

The Mac tunes its TV channels and radio stations with Apple Video Player
and Apple FM Radio. QEMU reports each new frequency as a TUNER_CHANGED
event, on a control connection of its own (the stream port + 2), and the
main window plays what was chosen for that channel into the stream inputs.

Channels are kept by frequency ("tv:175250", "fm:101100", in kHz), the way
the card sees them; the names are the US ones the Mac shows. QEMU is told
which frequencies have something (the tuners' "stations"), so the Mac's
Auto Tune finds just those. A band without any shows the machine's own
source everywhere.
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path

from . import qmp

TV, FM = "tv", "fm"
TUNER_PATH = {TV: "/machine/tuner", FM: "/machine/radio"}
WAIT_FOR_MACHINE = 180      # seconds
SETTLE = 0.6                # seconds on a channel before it plays (Auto Tune runs past)


def key(band: str, khz: int) -> str:
    return f"{band}:{khz}"


def parse_key(k: str) -> tuple[str, int] | None:
    band, _, khz = k.partition(":")
    if band in (TV, FM) and khz.isdigit():
        return band, int(khz)
    return None


# ---------------- US channels: picture carriers in kHz

def _us_tables() -> list[tuple[str, int]]:
    out = []
    low = {2: 55250, 3: 61250, 4: 67250, 5: 77250, 6: 83250}
    for n, f in low.items():
        out.append((f"Channel {n}", f))
    for n in range(7, 14):
        out.append((f"Channel {n}", 175250 + 6000 * (n - 7)))
    for n in range(14, 70):
        out.append((f"Channel {n}", 471250 + 6000 * (n - 14)))
    out.append(("Cable 1", 73250))
    for n in range(14, 23):
        out.append((f"Cable {n}", 121250 + 6000 * (n - 14)))
    for n in range(23, 95):
        out.append((f"Cable {n}", 217250 + 6000 * (n - 23)))
    for n in range(95, 100):
        out.append((f"Cable {n}", 91250 + 6000 * (n - 95)))
    for n in range(100, 126):
        out.append((f"Cable {n}", 649250 + 6000 * (n - 100)))
    return out


US_CHANNELS = _us_tables()


def snap(band: str, hz: int) -> int:
    """The kHz a channel is kept under: a US channel within 1 MHz (the
    Mac's fine tuning moves it a little), else to the nearest 50 kHz."""
    khz = round(hz / 1000)
    if band == TV:
        best = min(US_CHANNELS, key=lambda c: abs(c[1] - khz))
        if abs(best[1] - khz) < 1000:
            return best[1]
    return round(khz / 50) * 50


def channel_name(k: str) -> str:
    p = parse_key(k)
    if not p:
        return k
    band, khz = p
    if band == FM:
        return f"FM {khz / 1000:.1f} MHz"
    for name, f in US_CHANNELS:
        if f == khz:
            return name
    return f"TV {khz / 1000:.2f} MHz"


def short_name(k: str) -> str:
    n = channel_name(k)
    return n.replace("Channel ", "").replace(" MHz", "")


def summary(channels, limit: int = 12) -> str:
    """The channels' short names, FM first, at most @limit of them."""
    keys = sorted((k for k in channels if parse_key(k)),
                  key=lambda c: (parse_key(c)[0] != FM, parse_key(c)[1]))
    names = ", ".join(short_name(k) for k in keys[:limit])
    return names + (f" and {len(keys) - limit} more" if len(keys) > limit else "")


def stations(channels: dict, band: str) -> str:
    """The "stations" value for QEMU: the band's frequencies in kHz."""
    out = []
    for k in channels:
        p = parse_key(k)
        if p and p[0] == band:
            out.append(p[1])
    return ",".join(str(f) for f in sorted(out))


def send_stations(port: int, channels: dict) -> None:
    """Tell a running machine where something plays now."""
    for band, path in TUNER_PATH.items():
        qmp.execute(port, "qom-set", {"path": path, "property": "stations",
                                      "value": stations(channels, band)})


# ---------------- a stations file

STATIONS_FILE_HELP = """\
# Stations for the Apple TV/FM Radio card, one per line:
#   98.5 https://example.com/stream.mp3     an FM station (MHz, 88-108)
#   channel 4 /path/to/a/movie.mp4          a TV channel (also: cable 23)
#   channel 7 test                          the test picture and tone
# What follows the station is a web address, a file (a path relative to
# this file is fine) or "test". A comment after it (# ...) names it.
# An M3U playlist works too: entries whose title starts with a station
# ("98.5 Jazz", "channel 4 News") go there, the rest get FM frequencies
# (TV channels for a group-title with "TV" in it).
"""

FM_LOW_MHZ, FM_HIGH_MHZ = 87.5, 108.0
FM_FIRST_KHZ, FM_LAST_KHZ = 88100, 107900       # US stations: odd tenths


def _channel_khz(word: str, number: str) -> int | None:
    name = ("Cable " if word == "cable" else "Channel ") + number
    return next((f for n, f in US_CHANNELS if n == name), None)


def _station(words: list[str]) -> tuple[str | None, int, str]:
    """The station a line starts with: (key, words used, complaint)."""
    if not words:
        return None, 0, "it is empty"
    first = words[0].lower()
    if first in ("channel", "ch", "tv", "cable"):
        if len(words) < 2:
            return None, 0, f"{first} needs a number"
        khz = _channel_khz("cable" if first == "cable" else "channel", words[1])
        if khz is None:
            return None, 0, f"there is no US {first} {words[1]}"
        return key(TV, khz), 2, ""
    try:
        mhz = float(words[0].replace(",", "."))
    except ValueError:
        return None, 0, "start with an FM frequency (98.5) or \"channel 4\""
    if not FM_LOW_MHZ <= mhz <= FM_HIGH_MHZ:
        return None, 0, f"{words[0]} MHz is outside the FM band"
    return key(FM, round(mhz * 1000 / 50) * 50), 1, ""


def _source(text: str, folder, name: str = ""):
    """A web address, a file or "test": (source, complaint)."""
    from .stream import StreamSource, FILE, URL, TEST
    text = text.strip()
    if text.lower() == "test":
        return StreamSource(kind=TEST, name=name), ""
    if "://" in text:
        return StreamSource(kind=URL, path=text, name=name), ""
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = Path(folder) / path
    if not path.is_file():
        return None, f"no file {path}"
    return StreamSource(kind=FILE, path=str(path), name=name), ""


def is_playlist(text: str, filename: str = "") -> bool:
    return (text.lstrip("\ufeff").lstrip().upper().startswith("#EXTM3U")
            or filename.lower().endswith((".m3u", ".m3u8")))


def read_stations(text: str, folder: Path | str = ".",
                  filename: str = "") -> tuple[dict, list[str]]:
    """A stations file or an M3U playlist: {key: StreamSource} and a list
    of complaints, one per line that made no sense ("line 3: ...")."""
    if is_playlist(text, filename):
        return read_playlist(text, folder)
    out, errors = {}, []
    for n, raw in enumerate(text.lstrip("\ufeff").splitlines(), 1):
        if raw.lstrip().startswith("#"):
            continue
        line, _, comment = raw.partition(" #")
        line = line.strip()
        if not line:
            continue
        words = line.split()
        k, used, why = _station(words)
        if k and len(words) <= used:
            why = "a station needs a source after it"
        if why:
            errors.append(f"line {n}: {why}")
            continue
        rest = line.split(None, used)[used]
        src, why = _source(rest, folder, comment.strip())
        if why:
            errors.append(f"line {n}: {why}")
            continue
        out[k] = src
    return out, errors


def _free(band: str, used: set[str], count: int) -> list[str]:
    """@count free channels of a band, spread out: FM over the whole band
    (at least 0.2 MHz apart, at most 2), TV the US channels in order."""
    if band == TV:
        free = [key(TV, f) for name, f in US_CHANNELS
                if name.startswith("Channel") and key(TV, f) not in used]
        return free[:count]
    steps = (FM_LAST_KHZ - FM_FIRST_KHZ) // 200 + 1
    free = [key(FM, FM_FIRST_KHZ + 200 * i) for i in range(steps)]
    free = [k for k in free if k not in used]
    if count <= 0 or not free:
        return []
    every = max(1, min(10, len(free) // count))
    return (free[::every] + [k for i, k in enumerate(free) if i % every])[:count]


def read_playlist(text: str, folder: Path | str = ".") -> tuple[dict, list[str]]:
    """An M3U playlist: each entry is a station. A title that starts with
    one ("98.5 Jazz", "channel 4 News") puts it there; the others get the
    next free frequencies, FM unless their group-title says TV."""
    out, errors, later = {}, [], []
    title, group, line_no = "", "", 0
    for n, raw in enumerate(text.lstrip("\ufeff").splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if line.upper().startswith("#EXTINF"):
            head, _, title = line.partition(",")
            title, line_no = title.strip(), n
            g = head.lower().split('group-title="', 1)
            group = g[1].split('"', 1)[0] if len(g) > 1 else ""
            continue
        if line.startswith("#"):
            continue
        name, at, grp = title, line_no or n, group
        title, group, line_no = "", "", 0
        k, used, why = _station(name.split()) if name else (None, 0, "")
        if k:
            name = name.split(None, used)[used] if len(name.split()) > used else ""
        name = name.strip(" -–:|") or (line.rsplit("/", 1)[-1] if "://" not in line
                                       else line.split("://", 1)[1].split("/", 1)[0])
        src, why = _source(line, folder, name)
        if why:
            errors.append(f"line {at}: {why}")
            continue
        if k:
            out[k] = src
        else:
            later.append((TV if "tv" in re.split(r"\W+", grp) else FM, src))
    for band in (FM, TV):
        srcs = [src for b, src in later if b == band]
        free = _free(band, set(out), len(srcs))
        if len(free) < len(srcs):
            errors.append(f"{len(srcs) - len(free)} {band.upper()} entries found no "
                          f"free {'frequency' if band == FM else 'channel'}")
        for k, src in zip(free, srcs):
            out[k] = src
    return out, errors


# ---------------- the events

@dataclass
class TunerWatcher:
    """Listens for one machine's TUNER_CHANGED events, on a thread. The
    latest channel is in @tuned (a key), from @since (time.time())."""
    port: int
    tuned: str | None = None
    since: float = 0.0
    _stop: threading.Event = field(default_factory=threading.Event)
    _sock: socket.socket | None = None
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        s = self._sock
        if s:
            try:
                s.close()
            except OSError:
                pass

    def _connect(self) -> socket.socket | None:
        deadline = time.time() + WAIT_FOR_MACHINE
        while not self._stop.is_set() and time.time() < deadline:
            try:
                return socket.create_connection(("127.0.0.1", self.port), timeout=2)
            except OSError:
                self._stop.wait(1)
        return None

    def _run(self) -> None:
        s = self._connect()
        if not s:
            return
        self._sock = s
        try:
            s.settimeout(None)
            f = s.makefile("rw", encoding="utf-8", newline="\n")
            if "QMP" not in json.loads(f.readline() or "{}"):
                return
            f.write(json.dumps({"execute": "qmp_capabilities"}) + "\n")
            f.flush()
            for line in f:
                if self._stop.is_set():
                    break
                try:
                    msg = json.loads(line)
                except ValueError:
                    continue
                if msg.get("event") == "TUNER_CHANGED":
                    d = msg.get("data", {})
                    band = d.get("band")
                    if band in (TV, FM):
                        self.tuned = key(band, snap(band, int(d.get("frequency", 0))))
                        self.since = time.time()
        except (OSError, ValueError):
            pass
        finally:
            try:
                s.close()
            except OSError:
                pass
