#!/usr/bin/env python3
"""Offline tests: no network, no downloads."""
import json, os, sys, tempfile
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent))
import sync

fails = []


def check(name, cond):
    print(("PASS  " if cond else "FAIL  ") + name)
    if not cond:
        fails.append(name)


upgrade_list = {"videos": [
    {"id": "ep138", "date": "2026-03-01", "height": 432,
     "title": "Bachelor Point | Season 05 | Episode 138"},
    {"id": "ep140", "date": "2026-03-01", "height": 432,
     "title": "Bachelor Point | Season 05 | Episode 140"},
    {"id": "ep139", "date": "2026-03-01", "height": 432,
     "title": "Bachelor Point | Season 05 | Episode 139"},
    {"id": "old", "date": "2026-01-01", "height": 432, "qcheck": "2026-12-26T00:00:00+00:00"},
    {"id": "new", "date": "2026-02-01", "height": 720, "qcheck": "2026-12-26T00:00:00+00:00"},
    {"id": "full", "date": "2026-03-01", "height": 1080},
]}
check("upgrade scan checks recently probed sub-1080p videos newest first",
    [v["id"] for v in sync.upgrade_candidates(upgrade_list)] ==
    ["ep140", "ep139", "ep138", "new", "old"])
media = sync.media_urls(
    '<video src="/contents/videos_screenshots/3601000/3601595/preview_720p.mp4"></video>'
    '<source src="/contents/videos/3601000/3601595/stream_1080p.mp4">',
    "https://www.febspot.com/video/3601595")
check("media discovery ignores preview assets and keeps real streams",
      media == ["https://www.febspot.com/contents/videos/3601000/3601595/stream_1080p.mp4"])
current_quality = {"height": 432, "duration": 1198, "size": 140_659_922}
check("larger complete same-height file is a valid quality improvement",
    sync.upgrade_quality_verified({"height": 432, "duration": 1433, "size": 167_571_315},
                        current_quality))
check("same-height smaller or cut-short file is not an upgrade",
    not sync.upgrade_quality_verified({"height": 432, "duration": 1198, "size": 140_000_000}, current_quality)
    and not sync.upgrade_quality_verified({"height": 432, "duration": 900, "size": 200_000_000}, current_quality)
    and not sync.upgrade_quality_verified({"height": 360, "duration": 1433, "size": 200_000_000}, current_quality))

class FakeYDL:
    def __init__(self, params):
        pass

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        return False

    def extract_info(self, url, download=False):
        seen_sources.append(url)
        height = 720 if url.endswith("720p.mp4") else 1080 if url.endswith("1080p.mp4") else None
        return {"duration": 1200, "formats": [{"vcodec": "h264", "height": height,
                                                  "tbr": 1000, "url": url}]}


seen_sources = []
original_ytdlp = sync.yt_dlp.YoutubeDL
original_stream_probe = sync.probe_stream_height
original_size_probe = sync.probe_stream_size
sync.probe_stream_height = lambda url, ref: (360 if url.endswith("page") else
                                             432 if url.endswith("720p.mp4") else 1080)
sync.probe_stream_size = lambda url, ref: 167_571_315 if url.endswith("720p.mp4") else 200_000_000
sync.yt_dlp.YoutubeDL = FakeYDL
try:
    best = sync.probe_quality("https://example.test/page", [
        "https://cdn.example.test/video_720p.mp4",
        "https://cdn.example.test/video_1080p.mp4",
    ])
    scan_count = len(seen_sources)
    seen_sources.clear()
    mislabeled = sync.probe_quality("https://example.test/page", [
        "https://cdn.example.test/video_720p.mp4",
    ])
finally:
    sync.yt_dlp.YoutubeDL = original_ytdlp
    sync.probe_stream_height = original_stream_probe
    sync.probe_stream_size = original_size_probe
check("quality probe scans every stream and keeps the highest", best["height"] == 1080 and
    best["source"].endswith("1080p.mp4") and best["size"] == 200_000_000 and scan_count == 3)
check("actual dimensions override a misleading 720p format label",
    mislabeled["height"] == 432 and mislabeled["size"] == 167_571_315)
check("previously duplicate channel copies remain eligible for rescanning",
      sync.should_scan("duplicate", set(), {"skipped": {}, "superseded": {},
                         "duplicates": {"duplicate": "https://example.test/video"}, "failed": {}}))

q = lambda h, d, b: {"height": h, "duration": d, "bitrate": b}
T1 = "Bachelor Point | Season 05 | Chapters 17 Last | Episode 138 | King Shahapur Tv | Like Common | Share"
T2 = "Bachelor Point | Season 05 | Chapters 16 | Episode 138 | King Shahapur Tv Natok"
T3 = "Bachelor Point | Season 05 | Chapters 16 | Episode 200 | King Shahapur Tv Natok"

check("episode key", sync.episode_key(T1) == "bachelor point|s5|e138")
check("same episode, different wording -> same key", sync.episode_key(T1) == sync.episode_key(T2))
check("different episode -> different key", sync.episode_key(T1) != sync.episode_key(T3))
check("no episode -> None", sync.episode_key("Random clip") is None)
check("'step 5' is not an episode", sync.episode_key("Next step 5 | Season 1") is None)

check("1080p beats 432p", sync.better(q(1080, 1200, 2_000_000), q(432, 1200, 800_000)))
check("432p does not beat 1080p", not sync.better(q(432, 1200, 800_000), q(1080, 1200, 2_000_000)))
check("cut-short copy never wins", not sync.better(q(1080, 900, 2_000_000), q(432, 1200, 800_000)))
check("complete copy beats cut-short copy", sync.better(q(360, 1300, 500_000), q(1080, 1200, 2_000_000)))
check("tiny bitrate gain is ignored", not sync.better(q(1080, 1200, 2_100_000), q(1080, 1200, 2_000_000)))
check("big bitrate gain wins at same height", sync.better(q(1080, 1200, 2_600_000), q(1080, 1200, 2_000_000)))
check("unknown quality never wins", not sync.better(q(0, 0, 0), q(432, 1200, 800_000)))


def fresh():
    return {"videos": [{"id": "old1", "title": T1, "height": 432, "duration": 1283, "size": 148_065_875,
                        "source": "s", "parts": [{"url": "x"}]}], "duplicates": {}, "superseded": {},
            "skipped": {}, "failed": {}}


def cand(i, title, qq, acct="b"):
    return {"id": i, "title": title, "source": "u" + i, "media": [], "date": "2026-01-01", "account": acct, "q": qq}


m = fresh()
c = cand("n1", T2, q(1080, 1283, 2_000_000))
keep = sync.select(m, [c])
check("better copy is downloaded and replaces the old one", keep == [c] and c["replaces"] == ["old1"])

m = fresh()
larger = {"height": 432, "duration": 1283, "bitrate": 1_000_000, "size": 167_571_315}
c = cand("nsize", T2, larger)
keep = sync.select(m, [c])
check("larger same-resolution candidate is selected", keep == [c] and c["replaces"] == ["old1"])

m = fresh()
c = cand("n2", T2, q(360, 1283, 300_000))
check("worse copy is skipped and recorded", sync.select(m, [c]) == [] and "n2" in m["duplicates"])
check("existing video untouched by worse copy", len(m["videos"]) == 1)

m = fresh()
c = cand("n3", T2, q(0, 0, 0))
check("unknown-quality copy keeps the existing one", sync.select(m, [c]) == [] and "n3" in m["duplicates"])

m = fresh()
c = cand("n4", T2, q(1080, 300, 2_000_000))
check("short clip is not treated as a duplicate", sync.select(m, [c]) == [c] and "replaces" not in c)

m = {"videos": [], "duplicates": {}, "superseded": {}, "skipped": {}, "failed": {}}
a, b = cand("c1", T3, q(480, 1200, 900_000), "acct1"), cand("c2", T3, q(1080, 1200, 2_500_000), "acct2")
keep = sync.select(m, [a, b])
check("two new accounts: best copy chosen", keep == [b] and b["alternates"] == [a])

m = {"videos": [], "duplicates": {}, "superseded": {}, "skipped": {}, "failed": {}}
x = cand("s1", "Some standalone video", None)
del x["q"]
check("non-episode video passes straight through", sync.select(m, [x]) == [x])

m = fresh()
new = {"id": "n1", "title": T2}
sync.supersede(m, "old1", new)
check("superseded video leaves library but is remembered",
      not m["videos"] and m["superseded"]["old1"]["replaced_by"] == "n1" and m["superseded"]["old1"]["parts"])

with tempfile.TemporaryDirectory() as td:
    f = Path(td) / "channels.txt"
    f.write_text("# comment\nhttps://www.febspot.com/a/\n\nwww.febspot.com/b # trailing\nhttps://www.febspot.com/a\n")
    sync.CHANNELS_FILE = f
    for k in ("CHANNEL_URL", "CHANNEL_URLS"):
        os.environ.pop(k, None)
    ch = sync.load_channels()
    check("channels.txt: comments, blanks, duplicates handled",
          ch == ["https://www.febspot.com/a/", "https://www.febspot.com/b"])
    check("account name from URL", sync.account_of("https://www.febspot.com/shakil23/") == "shakil23")

lib = Path(__file__).resolve().parent.parent / "data" / "library.json"
data = json.loads(lib.read_text(encoding="utf-8"))
ids = [v["id"] for v in data["videos"]]
check("library.json: ids unique", len(ids) == len(set(ids)))
check("library.json: every video has title + part url",
      all(v.get("title") and v.get("parts") and v["parts"][0].get("url") for v in data["videos"]))
need = int(os.environ.get("EXPECT_MIN_VIDEOS") or 0)
check(f"library.json: at least {need} videos preserved", len(ids) >= need)

try:
    import yaml
    wf = yaml.safe_load((Path(__file__).resolve().parent.parent / ".github/workflows/sync.yml").read_text())
    check("workflow: parses, has sync + deploy jobs", {"sync", "deploy"} <= set(wf["jobs"]))
    checkout = next(s for s in wf["jobs"]["sync"]["steps"] if s.get("uses") == "actions/checkout@v4")
    check("workflow: queued sync checks out current main", checkout.get("with", {}).get("ref") == "main")
except ImportError:
    print("SKIP  workflow YAML check (PyYAML not installed)")

print(f"\n{'ALL TESTS PASSED' if not fails else str(len(fails)) + ' TEST(S) FAILED'}")
sys.exit(1 if fails else 0)
