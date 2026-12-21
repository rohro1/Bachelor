#!/usr/bin/env python3
"""Launcher: runs engine/sync.py with yt-dlp restricted to the generic/Febspot extractors.
YouTube and every other site are blocked. Set ALLOW_ANY_EXTRACTOR=1 to lift this."""
import os, runpy, sys
from pathlib import Path
import yt_dlp

os.environ["FEBSPOT_ONLY"] = "1"

if os.environ.get("ALLOW_ANY_EXTRACTOR") != "1":
    _orig = yt_dlp.YoutubeDL.__init__

    def _init(self, params=None, *a, **k):
        params = dict(params or {})
        params["allowed_extractors"] = [r"(?i)^(generic|febspot.*)$"]
        _orig(self, params, *a, **k)

    yt_dlp.YoutubeDL.__init__ = _init

target = Path(__file__).resolve().parent / "sync.py"
sys.argv[0] = str(target)
sys.path.insert(0, str(target.parent))
runpy.run_path(str(target), run_name="__main__")
