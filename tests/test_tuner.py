"""Golden-output tests for qemugui.command (headless, no Tk).

Run:  python -m pytest tests      or   python -m unittest discover -s tests
"""

from __future__ import annotations

import shlex
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from qemugui import stream, tuner  # noqa: E402


class StationsFile(unittest.TestCase):
    def test_read(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "movie.mp4").write_bytes(b"")
            text = ("# a comment\n"
                    "98.5 https://example.com/a.mp3   # a station\n"
                    "101,1 http://example.com/b\n"
                    "channel 4 movie.mp4\n"
                    "cable 23 test\n"
                    "\n")
            ch, errors = tuner.read_stations(text, d)
        self.assertEqual(errors, [])
        self.assertEqual(ch["fm:98500"], stream.StreamSource(kind=stream.URL,
                                                            path="https://example.com/a.mp3",
                                                            name="a station"))
        self.assertEqual(ch["fm:101100"].path, "http://example.com/b")
        self.assertEqual(ch["tv:67250"].kind, stream.FILE)
        self.assertTrue(ch["tv:67250"].path.endswith("movie.mp4"))
        self.assertEqual(ch["tv:217250"].kind, stream.TEST)
        self.assertEqual(tuner.stations(ch, tuner.FM), "98500,101100")

    def test_errors(self):
        ch, errors = tuner.read_stations("120 x\nchannel 99 test\nhello\n98.1\n"
                                         "90.1 missing.mp4\n", "/nonexistent")
        self.assertEqual(ch, {})
        self.assertEqual([e.split(":")[0] for e in errors],
                         ["line 1", "line 2", "line 3", "line 4", "line 5"])


    def test_names(self):
        ch, _ = tuner.read_stations("98.5 https://example.com/a  # Jazz FM\n")
        self.assertEqual(ch["fm:98500"].name, "Jazz FM")
        self.assertEqual(ch["fm:98500"].describe(), "Jazz FM")
        self.assertEqual(stream.StreamSource.from_dict(ch["fm:98500"].to_dict()),
                         ch["fm:98500"])


class Playlist(unittest.TestCase):
    TEXT = ("#EXTM3U\n"
            "#EXTINF:-1,98.5 Groove Salad\n"
            "https://example.com/groove\n"
            "#EXTINF:-1 group-title=\"Radio\",FIP\n"
            "https://example.com/fip\n"
            "#EXTINF:-1 tvg-id=\"x\" group-title=\"TV News\",News\n"
            "https://example.com/news.m3u8\n"
            "https://example.com/noname.mp3\n"
            "#EXTINF:-1,channel 9 Movies\n"
            "test\n")

    def test_read(self):
        ch, errors = tuner.read_stations(self.TEXT)
        self.assertEqual(errors, [])
        self.assertEqual(ch["fm:98500"].name, "Groove Salad")
        self.assertEqual(ch["tv:187250"].kind, stream.TEST)
        self.assertEqual(ch["tv:187250"].name, "Movies")
        self.assertEqual(ch["tv:55250"].name, "News")             # channel 2
        fm = {k: v.name for k, v in ch.items() if k.startswith("fm")}
        self.assertEqual(fm, {"fm:98500": "Groove Salad", "fm:88100": "FIP",
                              "fm:90100": "example.com"})

    def test_by_name(self):
        self.assertTrue(tuner.is_playlist("https://a/b\n", "x.m3u"))
        self.assertFalse(tuner.is_playlist("98.5 https://a/b\n", "x.txt"))

    def test_spread_and_full(self):
        many = "#EXTM3U\n" + "".join(f"https://example.com/{i}\n" for i in range(105))
        ch, errors = tuner.read_stations(many)
        self.assertEqual(len(ch), 100)                           # 88.1 .. 107.9
        self.assertEqual(len(errors), 1)
        ch, _ = tuner.read_stations("#EXTM3U\nhttps://a/1\nhttps://a/2\nhttps://a/3\n")
        self.assertEqual(sorted(ch), ["fm:88100", "fm:90100", "fm:92100"])


if __name__ == "__main__":
    unittest.main()
