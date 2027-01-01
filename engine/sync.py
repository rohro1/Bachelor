#!/usr/bin/env python3
"""Bachelor sync: mirror Febspot channels into GitHub release assets, keep the best copy of every
episode, build thumbnails + lower-quality renditions and publish data/library.json."""
import argparse, datetime as dt, hashlib, html as htmlmod, json, os, re, shutil, subprocess, sys, time, traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlparse, unquote

import requests
import yt_dlp
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "data" / "library.json"
THUMBS = ROOT / "data" / "thumbs"
SERIES_FILE = ROOT / "series.txt"
CHANNELS_FILE = ROOT / "channels.txt"
WORK = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "bachelor"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}

KEYWORDS = [k.strip().casefold() for k in (os.environ.get("TITLE_KEYWORDS") or "bachelor point").split(",") if k.strip()]
IMPORT_ALL = os.environ.get("IMPORT_ALL") == "1"
SINCE = os.environ.get("SINCE_DATE", "").strip()
VIDEO_RE = re.compile(os.environ.get("VIDEO_URL_REGEX") or
                      r"febspot\.com/(?:video|videos|watch|v)/[^/?#\s\"'<>]+", re.I)
BUDGET = float(os.environ.get("TIME_BUDGET_MIN") or 290) * 60
REPO = os.environ.get("GITHUB_REPOSITORY", "rohro1/Bachelor")
RETRY_FAILED = os.environ.get("RETRY_FAILED") == "1"
MAX_H = int(os.environ.get("MAX_HEIGHT") or 4320)
UPGRADE_TARGET_H = 1080
RENDITIONS = sorted({int(x) for x in re.findall(r"\d+", os.environ.get("RENDITIONS") or "0")
                     if int(x) > 0}, reverse=True)
TOL = float(os.environ.get("DURATION_TOLERANCE") or 0.04)
PART_LIMIT = 1_900_000_000
MAX_ASSETS = 900
MAX_TRIES = 3
T0 = time.monotonic()
NEXT_WORDS = {"next", "next »", "next ›", "»", "›", ">", "more", "load more", "show more"}
ACTIVITY = []


def log(m):
    print(m, flush=True)
    ACTIVITY.append(f"{dt.datetime.now(dt.timezone.utc):%m-%d %H:%M:%S} {str(m)[:300]}")
    del ACTIVITY[:-400]


def sh(cmd, **kw):
    r = subprocess.run(cmd, text=True, capture_output=True, **kw)
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {(r.stderr or r.stdout).strip()[-600:]}")
    return r.stdout


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def out_of_time():
    return time.monotonic() - T0 > BUDGET


def yopts(headers=None, **kw):
    o = {"quiet": True, "no_warnings": True}
    if headers:
        o["http_headers"] = headers
    o.update(kw)
    return o


# ------------------------------------------------------------------ series.txt / channels.txt
def ntitle(t):
    return re.sub(r"[\s_|·•:;,\-–—]+", " ", (t or "").casefold()).strip()


def load_cfg():
    cfg = {"channels": [], "series": [], "hide": []}
    if not SERIES_FILE.exists():
        return cfg
    sec = None
    for raw in SERIES_FILE.read_text(encoding="utf-8-sig").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        mm = re.fullmatch(r"\[(\w+)\]", line)
        if mm:
            sec = mm[1].lower()
            continue
        if sec == "channels":
            cfg["channels"].append(line)
        elif sec == "series":
            name, _, kws = line.partition("|")
            cfg["series"].append({"id": "s%d" % (len(cfg["series"]) + 1), "name": name.strip(),
                                  "keywords": [ntitle(k) for k in kws.split(",") if k.strip()]})
        elif sec == "hide":
            cfg["hide"] += [h.strip() for h in line.split(",") if h.strip()]
    return cfg


CFG = load_cfg()


def norm_channel(u):
    u = (u or "").split("#")[0].strip()
    if not u:
        return ""
    return u if re.match(r"https?://", u, re.I) else "https://" + u.lstrip("/")


def merge_channels(*lists):
    out, seen = [], set()
    for lst in lists:
        for r in lst:
            u = norm_channel(r)
            k = u.rstrip("/").lower()
            if u and k not in seen:
                seen.add(k)
                out.append(u)
    return out


def load_channels():
    raw = []
    if CHANNELS_FILE.exists():
        raw += CHANNELS_FILE.read_text(encoding="utf-8-sig").splitlines()
    for var in ("CHANNEL_URLS", "CHANNEL_URL"):
        raw += re.split(r"[\s,]+", os.environ.get(var) or "")
    return merge_channels(raw)


def account_of(url):
    p = urlparse(url)
    seg = p.path.strip("/").split("/")[0]
    return seg or p.netloc


def series_of(title):
    t = " " + ntitle(title) + " "
    for s in CFG["series"]:
        for k in s["keywords"]:
            if re.search(r"(?<![a-z0-9])" + re.escape(k) + r"(?![0-9])", t):
                return s["id"]
    return None


def ep_of(title):
    mm = re.search(r"(?<![a-z])ep(?:isode)?\.? ?0*(\d+)", ntitle(title))
    return int(mm[1]) if mm else None


def episode_key(title):
    e = ep_of(title)
    if not e:
        return None
    show = ntitle((title or "").split("|")[0])
    mm = re.search(r"(?<![a-z])season ?0*(\d+)", ntitle(title))
    return f"{show}|s{int(mm[1]) if mm else 0}|e{e}"


def assign(m):
    for v in m["videos"]:
        v["series"] = series_of(v["title"]) or "other"
        e = ep_of(v["title"])
        if e:
            v["ep"] = e
        else:
            v.pop("ep", None)
    m["series"] = [{"id": s["id"], "name": s["name"]} for s in CFG["series"]]
    m["hide"] = CFG["hide"]


# ------------------------------------------------------------------ best-copy selection
def q_of(v):
    d = v.get("duration") or 0
    size = v.get("size") or 0
    return {"height": v.get("height") or 0, "duration": d, "size": size,
            "bitrate": (size * 8 / d) if d else 0}


def similar(a, b):
    da, db = (a or {}).get("duration") or 0, (b or {}).get("duration") or 0
    if da <= 0 or db <= 0:
        return True
    return 0.5 <= da / db <= 2.0


def better(new, old):
    nh, nd = new.get("height") or 0, new.get("duration") or 0
    oh, od = old.get("height") or 0, old.get("duration") or 0
    nb, ob = new.get("bitrate") or 0, old.get("bitrate") or 0
    ns, osize = new.get("size") or 0, old.get("size") or 0
    if nh <= 0 or nd <= 0:
        return False
    if oh <= 0 or od <= 0:
        return True
    longest = max(nd, od)
    if nd < longest * (1 - TOL):
        return False
    if od < longest * (1 - TOL):
        return True
    if nh >= oh * 1.08:
        return True
    if nh * 1.08 <= oh:
        return False
    if ns and osize:
        return ns > osize
    return nb > ob * 1.15


def select(m, cands):
    dups = m.setdefault("duplicates", {})
    have = {}
    for v in m["videos"]:
        k = episode_key(v.get("title"))
        if k:
            have.setdefault(k, []).append(v)
    keep, by_key = [], {}
    for c in cands:
        k = episode_key(c.get("title"))
        if not k:
            keep.append(c)
        else:
            by_key.setdefault(k, []).append(c)
    for k, cs in by_key.items():
        clusters = []
        for c in cs:
            for cl in clusters:
                if similar(c.get("q"), cl[0].get("q")):
                    cl.append(c)
                    break
            else:
                clusters.append([c])
        for cl in clusters:
            ex = [v for v in have.get(k, []) if similar(cl[0].get("q"), q_of(v))]
            best = None
            for c in cl:
                if best is None or better(c.get("q") or {}, best.get("q") or {}):
                    best = c
            win = best
            if ex:
                cur = ex[0]
                for v in ex[1:]:
                    if better(q_of(v), q_of(cur)):
                        cur = v
                if not better(best.get("q") or {}, q_of(cur)):
                    win = None
            others = [c for c in cl if c is not win]
            for c in others:
                dups[c["id"]] = c["source"]
            if win:
                dups.pop(win["id"], None)
                if ex:
                    win["replaces"] = [v["id"] for v in ex]
                if others:
                    win["alternates"] = others
                keep.append(win)
    return keep


def supersede(m, old_id, new):
    old = next((v for v in m["videos"] if v["id"] == old_id), None)
    if not old:
        return
    m["videos"] = [v for v in m["videos"] if v["id"] != old_id]
    m.setdefault("superseded", {})[old_id] = {
        "replaced_by": new["id"], "title": old.get("title"), "source": old.get("source"),
        "parts": old.get("parts", []), "variants": old.get("variants", []), "at": now_iso()}


# ------------------------------------------------------------------ web helpers
def get(url, tries=3):
    for i in range(tries):
        try:
            r = requests.get(url, headers=HEADERS, timeout=30)
            if r.status_code == 200:
                return r.text
            if r.status_code in (403, 404, 410):
                log(f"  HTTP {r.status_code} for {url}")
                return ""
        except requests.RequestException:
            pass
        time.sleep(2 * (i + 1))
    return ""


def norm(u):
    p = urlparse(u)
    return f"https://{p.netloc.lower()}{p.path.rstrip('/')}"


def vid(u):
    return hashlib.sha1(norm(u).encode()).hexdigest()[:12]


def crawl(channel):
    found, seen, todo = {}, set(), [channel]
    base = urlparse(channel)
    pages = 0

    def scan(u, html):
        new = 0
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            href = urljoin(u, a["href"]).split("#")[0]
            if VIDEO_RE.search(href):
                n = norm(href)
                text = (a.get_text(" ", strip=True) or a.get("title") or "").strip()
                if n not in found:
                    found[n] = text
                    new += 1
                elif not found[n]:
                    found[n] = text
        nxt = []
        for a in soup.find_all("a", href=True):
            href = urljoin(u, a["href"]).split("#")[0]
            pu = urlparse(href)
            if pu.netloc != base.netloc or href in seen or href in todo:
                continue
            txt = a.get_text(" ", strip=True).lower()
            rel = " ".join(a.get("rel") or [])
            paged = re.search(r"([?&]page=\d+|/page/\d+|[?&]p=\d+)", href) and \
                pu.path.startswith(base.path.rstrip("/"))
            if "next" in rel or txt in NEXT_WORDS or paged:
                nxt.append(href)
        return new, nxt

    while todo and pages < 300:
        u = todo.pop(0)
        if u in seen:
            continue
        seen.add(u)
        pages += 1
        html = get(u)
        if not html:
            continue
        _, nxt = scan(u, html)
        todo.extend(nxt)
    if pages == 1:
        for n in range(2, 300):
            u = channel + ("&" if "?" in channel else "?") + f"page={n}"
            html = get(u)
            if not html:
                break
            new, _ = scan(u, html)
            if new == 0:
                break
    return dict(found)


DATE_RE = re.compile(r"(\d{4})-(\d{2})-(\d{2})")
MEDIA_RE = re.compile(r"""["'(]((?:https?:)?[^"'<>\s()\\]+?\.(?:m3u8|mp4|webm|mov|mkv)(?:\?[^"'<>\s()\\]*)?)""", re.I)


def parse_date(s):
    m = DATE_RE.search(s or "")
    if not m:
        return None
    try:
        return dt.date(int(m[1]), int(m[2]), int(m[3])).isoformat()
    except ValueError:
        return None


def media_urls(html, base):
    html = html.replace("\\/", "/")
    soup = BeautifulSoup(html, "html.parser")
    out = []

    def add(u):
        u = htmlmod.unescape((u or "").strip())
        if not u or u.startswith(("data:", "blob:", "javascript:")):
            return
        u = urljoin(base, u)
        path = urlparse(u).path.casefold()
        if "/videos_screenshots/" in path or re.search(r"(?:^|[/_.-])preview(?:[_./-]|$)", path):
            return
        if u.startswith("http") and u not in out:
            out.append(u)

    for p in ("og:video", "og:video:url", "og:video:secure_url"):
        t = soup.find("meta", attrs={"property": p})
        if t:
            add(t.get("content"))
    for t in soup.find_all(["video", "source"]):
        add(t.get("src"))
        add(t.get("data-src"))
    for script in soup.find_all("script", attrs={"type": "application/ld+json"}):
        try:
            data = json.loads(script.string or "{}")
        except Exception:
            continue
        for obj in (data if isinstance(data, list) else [data]):
            if not isinstance(obj, dict):
                continue
            if obj.get("contentUrl"):
                add(obj["contentUrl"])
            vo = obj.get("video")
            if isinstance(vo, dict):
                if vo.get("contentUrl"):
                    add(vo["contentUrl"])
                if vo.get("url"):
                    add(vo["url"])
    for mm in re.findall(r'https?://[^"\'\s<>\\]+\.(?:mp4|webm|m3u8)(?:\?[^"\'\s<>]*)?', html, re.I):
        add(mm)
    try:
        for mm in MEDIA_RE.findall(html):
            add(mm)
    except NameError:
        pass

    def height_of(u):
        mm = re.search(r'[_-](\d{3,4})p?\.(?:mp4|webm|m3u8)', u, re.I)
        if mm:
            return int(mm.group(1))
        mm = re.search(r'(\d{3,4})p', u, re.I)
        if mm:
            return int(mm.group(1))
        return 0

    def sort_key(u):
        h = height_of(u)
        if ".m3u8" in u.lower():
            return (1, h)
        if h > 0:
            return (3, h)
        return (2, 0)

    return sorted(out, key=sort_key, reverse=True)


def page_info(url):
    html = get(url)
    if not html:
        return None
    soup = BeautifulSoup(html, "html.parser")

    def meta(*names):
        for n in names:
            t = (soup.find("meta", attrs={"property": n}) or soup.find("meta", attrs={"name": n})
                 or soup.find("meta", attrs={"itemprop": n}))
            if t and t.get("content"):
                return t["content"].strip()
        return None

    title = meta("og:title", "twitter:title") or (soup.title.string.strip() if soup.title and soup.title.string else "")
    title = re.sub(r"\s*[|\-–]\s*Febspot.*$", "", title, flags=re.I).strip()
    raw = meta("article:published_time", "uploadDate", "datePublished", "og:video:release_date", "og:updated_time")
    if not raw:
        m = re.search(r'"(?:uploadDate|datePublished)"\s*:\s*"([^"]+)"', html)
        raw = m.group(1) if m else None
    if not raw:
        t = soup.find("time", attrs={"datetime": True})
        raw = t["datetime"] if t else None
    return {"title": title, "date": parse_date(raw), "media": media_urls(html, url), "html": html}


def probe_stream_height(url, referer):
    headers = f"User-Agent: {UA}\r\nReferer: {referer}\r\n"
    try:
        result = subprocess.run(
            ["ffprobe", "-v", "error", "-headers", headers, "-select_streams", "v:0",
             "-show_entries", "stream=height", "-of", "csv=p=0", url],
            text=True, capture_output=True, timeout=45)
        return int(result.stdout.strip()) if result.returncode == 0 and result.stdout.strip() else 0
    except (OSError, subprocess.TimeoutExpired, ValueError):
        return 0


def probe_stream_size(url, referer):
    try:
        response = requests.head(url, headers={**HEADERS, "Referer": referer},
                                 timeout=30, allow_redirects=True)
        return int(response.headers.get("Content-Length") or 0) if response.ok else 0
    except requests.RequestException:
        return 0


def upgrade_quality_verified(actual, current):
    nh, nd, ns = actual.get("height") or 0, actual.get("duration") or 0, actual.get("size") or 0
    oh, od, osize = current.get("height") or 0, current.get("duration") or 0, current.get("size") or 0
    if nh <= 0 or nd <= 0:
        return False
    if oh <= 0 or od <= 0:
        return True
    if nh < oh:
        return False
    longest = max(nd, od)
    if nd < longest * (1 - TOL):
        return False
    if od < longest * (1 - TOL):
        return True
    if nh > oh:
        return True
    return ns > osize


class QualityNotImproved(RuntimeError):
    pass


def probe_quality(src, media):
    """Best quality (<= MAX_H) the source offers right now: height, duration, bitrate."""
    best = {"height": 0, "duration": 0, "bitrate": 0, "size": 0, "source": None}
    sources = list(dict.fromkeys([src] + list(media or [])))
    heights = {}
    sizes = {}
    for s in sources:
        try:
            with yt_dlp.YoutubeDL(yopts(headers={**HEADERS, "Referer": src}, noplaylist=True)) as y:
                inf = y.extract_info(s, download=False)
            fs = []
            for f in inf.get("formats") or [inf]:
                if f.get("vcodec") == "none":
                    continue
                stream_url = f.get("url") or s
                if stream_url not in heights:
                    heights[stream_url] = probe_stream_height(stream_url, src)
                h = heights[stream_url] or int(f.get("height") or 0)
                if 0 < h <= MAX_H:
                    size = int(f.get("filesize") or f.get("filesize_approx") or 0)
                    if not size:
                        if stream_url not in sizes:
                            sizes[stream_url] = probe_stream_size(stream_url, src)
                        size = sizes[stream_url]
                    fs.append((f, h, size, stream_url))
            if not fs:
                continue
            h = max(height for _, height, _, _ in fs)
            best_item = max((item for item in fs if item[1] == h), key=lambda x: x[2])
            best_fmt, _, size, best_stream_url = best_item
            duration = float(inf.get("duration") or 0)
            br = max(((f.get("tbr") or 0) * 1000 or (fsize * 8 / duration if duration else 0)
                      for f, height, fsize, _ in fs if height == h), default=0)
            if (h, br, duration, size) > (best["height"], best["bitrate"], best["duration"], best["size"]):
                best = {"height": h, "duration": duration, "bitrate": br, "size": size,
                        "source": best_stream_url or s}
        except Exception:
            continue
    return best


def best_height(src, media):
    return probe_quality(src, media)["height"]


# ------------------------------------------------------------------ manifest + git
def load():
    m = {}
    if MANIFEST.exists():
        try:
            m = json.loads(MANIFEST.read_text(encoding="utf-8"))
        except ValueError:
            shutil.copy(MANIFEST, MANIFEST.with_name("library.broken.json"))
            log("library.json is unreadable; copy saved as library.broken.json. Nothing was changed.")
            return None
    m.setdefault("videos", [])
    for k in ("skipped", "failed", "duplicates", "superseded"):
        m.setdefault(k, {})
        for key in [x for x in m[k] if str(x).startswith("yt")]:   # old YouTube leftovers
            del m[k][key]
    m["version"] = 2
    return m


def dedupe_by_content(m):
    """Dedupe: one entry per episode number, keep best quality.
    Prefers YouTube over Febspot when quality is equal (S5 priority).
    Different episode numbers are always preserved as separate entries."""
    vids = m.get("videos") or []
    groups = {}
    for v in vids:
        ep = v.get("ep")
        if ep is not None:
            groups.setdefault(ep, []).append(v)

    def sort_key(v):
        src = (v.get("source") or "").lower()
        is_yt = 1 if ("youtube.com" in src or "youtu.be" in src) else 0
        return (v.get("height") or 0, is_yt,
                v.get("date") or "", v.get("id") or "")

    remove_ids = set()
    for ep, entries in groups.items():
        if len(entries) < 2:
            continue
        entries.sort(key=sort_key, reverse=True)
        for e in entries[1:]:
            remove_ids.add(e.get("id"))

    m["videos"] = [v for v in vids if v.get("id") not in remove_ids]



def fix_series_classification(m):
    """Force-reassign misclassified episodes to 's5'.
    This corrects cases where the scraper failed to detect the season
    from the title or metadata, causing them to appear under 'other'."""
    if not m or not isinstance(m.get("videos"), list):
        return
    for v in m["videos"]:
        title = str(v.get("title") or "").lower()
        # Strong signals that this is Season 5 content
        if any(k in title for k in ("season 05", "season 5", "s5", "chapters 17")):
            if v.get("series") != "s5":
                v["series"] = "s5"
                # log the correction
                print(f"  [fix_series] corrected ep {v.get('ep')} -> s5 (was {v.get('series')})")





def yt_scan_channel(channel_url):
    url = channel_url.rstrip("/")
    if "/@" in url and not url.endswith("/videos"):
        url += "/videos"
    opts = {
        "quiet": True, "no_warnings": True,
        "extract_flat": True, "skip_download": True, "ignoreerrors": True,
    }
    try:
        with yt_dlp.YoutubeDL(opts) as y:
            info = y.extract_info(url, download=False)
    except Exception as e:
        log(f"yt_scan_channel error for {channel_url}: {e}")
        return []

    entries = info.get("entries") or []
    found = []
    skipped_clip = 0
    skipped_no_marker = 0
    is_boomfilms = "boomfilm" in channel_url.lower()

    CLIP_WORDS = (
        "top shot", "topshot", "best scene", "best of", "highlight",
        "clip", "teaser", "trailer", "promo", "blooper", "reaction",
        "interview", "behind the scene", "bts", "making", "moments",
        "compilation", "full movie", "movie", "short film",
        "mega version", "megaversion",
    )

    for entry in entries:
        vid_id = entry.get("id") or ""
        title = entry.get("title") or ""
        if not vid_id or not title:
            continue
        t = title.lower()

        if not ("bachelor point" in t or "bachelorpoint" in t
                or "\u09ac\u09cd\u09af\u09be\u099a\u09c7\u09b2\u09b0" in title):
            continue

        if any(w in t for w in CLIP_WORDS):
            skipped_clip += 1
            continue

        season = None
        for pat in (r"season\s*[-\u2013]?\s*0?([1-5])\b",
                    r"\bs0?([1-5])\s*e\d+",
                    r"\bs0?([1-5])\b"):
            mm = re.search(pat, t)
            if mm:
                season = f"s{mm.group(1)}"
                break

        if not season and is_boomfilms:
            season = "s5"

        if not season:
            continue

        ep = 0
        has_marker = False
        for pat in (r"episode\s*[-\u2013]?\s*0*(\d+)",
                    r"\bep\s*[-\u2013]?\s*0*(\d+)",
                    r"\be0*(\d+)",
                    r"s0?\d+[\s\-\u2013]*e0*(\d+)"):
            em = re.search(pat, t)
            if em:
                ep = int(em.group(1))
                has_marker = True
                break
        if not has_marker:
            skipped_no_marker += 1
            continue

        src = entry.get("url") or f"https://www.youtube.com/watch?v={vid_id}"
        found.append({
            "url": src, "id": vid_id, "title": title, "ep": ep,
            "series": season,
            "date": entry.get("upload_date") or "",
            "duration": entry.get("duration") or 0,
            "height": 0, "size": 0, "source": src, "account": channel_url,
        })

    log(f"yt_scan_channel: {channel_url} -> {len(found)} episodes "
        f"(skipped {skipped_clip} clips, {skipped_no_marker} non-episodes)")
    return found



_orig_crawl = crawl

def crawl(channel):
    if isinstance(channel, str) and ("youtube.com" in channel.lower() or "youtu.be" in channel.lower()):
        out = {}
        for c in yt_scan_channel(channel):
            out[c["source"]] = c.get("title") or ""
        return out
    return _orig_crawl(channel)



def save(m, channels=None):
    dedupe_by_content(m)
    m["videos"].sort(key=lambda v: (v.get("date") or "", v["id"]), reverse=True)
    if channels:
        m["channels"] = channels
    m.pop("channel", None)
    m["updated"] = now_iso()
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    tmp = MANIFEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(m, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(MANIFEST)


def commit(msg):
    try:
        (ROOT / "data" / "activity.log").write_text("\n".join(ACTIVITY) + "\n", encoding="utf-8")
    except Exception:
        pass
    added = subprocess.run(["git", "-C", str(ROOT), "add", "data"], capture_output=True, text=True)
    if added.returncode:
        log(f"WARNING: could not stage library changes: {added.stderr.strip()[-300:]}")
        return False
    if subprocess.run(["git", "-C", str(ROOT), "diff", "--cached", "--quiet"]).returncode != 0:
        committed = subprocess.run(["git", "-C", str(ROOT), "commit", "-q", "-m", msg],
                                   capture_output=True, text=True)
        if committed.returncode:
            log(f"WARNING: could not commit library changes: {committed.stderr.strip()[-300:]}")
            return False
    ahead = subprocess.run(["git", "-C", str(ROOT), "rev-list", "--count", "origin/main..HEAD"],
                           capture_output=True, text=True)
    if ahead.returncode or not ahead.stdout.strip() or ahead.stdout.strip() == "0":
        return ahead.returncode == 0
    for attempt in range(3):
        pushed = subprocess.run(["git", "-C", str(ROOT), "push", "-q", "origin", "HEAD:main"],
                                capture_output=True, text=True)
        if pushed.returncode == 0:
            return True
        if attempt < 2:
            rebased = subprocess.run(
                ["git", "-C", str(ROOT), "pull", "-q", "--rebase", "--autostash", "origin", "main"],
                capture_output=True, text=True)
            if rebased.returncode:
                subprocess.run(["git", "-C", str(ROOT), "rebase", "--abort"], capture_output=True)
                log(f"WARNING: library push/rebase failed: {(rebased.stderr or rebased.stdout).strip()[-400:]}")
                return False
    log("WARNING: could not push the library file; it will be retried on the next commit")
    return False


def deploy_now():
    if not os.environ.get("GITHUB_REPOSITORY"):
        return
    subprocess.run(["gh", "workflow", "run", "pages.yml", "-R", REPO], capture_output=True)


# ------------------------------------------------------------------ GitHub releases
def split_url(u):
    mm = re.search(r"/download/([^/]+)/([^/?#]+)$", u)
    return (mm[1], unquote(mm[2])) if mm else (None, None)


def own(u):
    return f"github.com/{REPO}/releases/download/".lower() in u.lower()


def urls(x):
    return {p["url"] for p in x.get("parts", [])} | \
        {p["url"] for y in x.get("variants", []) for p in y["parts"]}


class Releases:
    def __init__(self):
        self.c = {}

    def assets(self, tag):
        if tag in self.c:
            return self.c[tag]
        exists = subprocess.run(["gh", "release", "view", tag, "-R", REPO], capture_output=True).returncode == 0
        if not exists:
            sh(["gh", "release", "create", tag, "-R", REPO, "--title", tag,
                "--notes", "Bachelor video storage", "--latest=false"])
        rid = sh(["gh", "api", f"repos/{REPO}/releases/tags/{tag}", "--jq", ".id"]).strip()
        out = sh(["gh", "api", "--paginate", f"repos/{REPO}/releases/{rid}/assets?per_page=100",
                  "--jq", ".[] | [.name,.size,.state] | @tsv"])
        d = {}
        for line in out.splitlines():
            n, s, st = line.split("\t")
            if st == "uploaded":
                d[n] = int(s)
        self.c[tag] = d
        return d

    def tag_for(self, year, need):
        n = 1
        while True:
            tag = f"archive-{year}" + ("" if n == 1 else f"-{n}")
            if len(self.assets(tag)) + need <= MAX_ASSETS:
                return tag
            n += 1

    def upload(self, tag, path):
        size = path.stat().st_size
        if self.assets(tag).get(path.name) == size:
            return
        last = None
        for i in range(3):
            try:
                sh(["gh", "release", "upload", tag, str(path), "-R", REPO, "--clobber"])
                self.c.pop(tag, None)
                if self.assets(tag).get(path.name) == size:
                    return
                last = RuntimeError("size mismatch after upload")
            except Exception as e:
                last = e
            time.sleep(5 * (i + 1))
        raise last

    def delete(self, tag, name):
        try:
            sh(["gh", "release", "delete-asset", tag, name, "-R", REPO, "-y"])
        except Exception as e:
            log(f"  could not delete old asset {name}: {str(e)[:120]}")
        self.c.pop(tag, None)


def drop_assets(old_urls, new_urls, rels):
    for u in old_urls - new_urls:
        if not own(u):          # files that live in the old storage repo are left alone
            continue
        tag, name = split_url(u)
        if tag:
            rels.delete(tag, name)


# ------------------------------------------------------------------ download + convert
def probe(path):
    j = json.loads(sh(["ffprobe", "-v", "error", "-print_format", "json", "-show_streams",
                       "-show_format", str(path)]))
    v = next((s for s in j["streams"] if s.get("codec_type") == "video"), None)
    a = next((s for s in j["streams"] if s.get("codec_type") == "audio"), None)
    return {"v": v, "a": a, "duration": float(j.get("format", {}).get("duration") or 0),
            "height": int(v.get("height") or 0) if v else 0}


def direct(url, ref, dest):
    with requests.get(url, headers={**HEADERS, "Referer": ref}, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(dest, "wb") as f:
            for ch in r.iter_content(1 << 20):
                f.write(ch)


FMT = f"bv*[height<=?{MAX_H}]+ba/b[height<=?{MAX_H}]/bv*+ba/b"


def download(c, d):
    last = None
    pairs = []
    for item in [c] + c.get("alternates", []):
        preferred = (item.get("q") or {}).get("source")
        sources = ([preferred] if preferred else []) + [item["source"]] + list(item.get("media") or [])
        for source in sources:
            pair = (source, item["source"])
            if pair not in pairs:
                pairs.append(pair)
    for src, ref in pairs:
        for p in d.glob("src.*"):
            p.unlink()
        try:
            opts = yopts(headers={**HEADERS, "Referer": ref}, format=FMT,
                         format_sort=["res", "vcodec:h264", "acodec:aac", "fps", "br"],
                         merge_output_format="mkv", outtmpl=str(d / "src.%(ext)s"), noplaylist=True,
                         retries=10, fragment_retries=10, concurrent_fragment_downloads=4)
            with yt_dlp.YoutubeDL(opts) as y:
                info = y.extract_info(src, download=True)
            if info and info.get("entries"):
                info = next(iter(info["entries"]))
            files = [p for p in d.glob("src.*") if p.suffix not in (".part", ".ytdl")]
            if files:
                return max(files, key=lambda p: p.stat().st_size), info or {}
        except Exception as e:
            last = e
            if re.search(r"\.(mp4|webm|mov|mkv)(\?|$)", src, re.I):
                try:
                    dest = d / "src.mp4"
                    direct(src, ref, dest)
                    if dest.stat().st_size > 0:
                        return dest, {}
                except Exception as e2:
                    last = e2
    raise RuntimeError(f"could not download any media source: {str(last)[:300]}")


def convert(src, dst):
    p = probe(src)
    v, a = p["v"], p["a"]
    if not v:
        raise RuntimeError("downloaded file has no video stream")
    ok_v = v.get("codec_name") == "h264" and v.get("pix_fmt") in ("yuv420p", "yuvj420p")
    ok_a = a is None or a.get("codec_name") == "aac"
    cmd = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-map", "0:v:0"]
    if a:
        cmd += ["-map", "0:a:0"]
    if ok_v:
        cmd += ["-c:v", "copy"]
    else:
        cmd += ["-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2", "-c:v", "libx264", "-preset", "medium",
                "-crf", "17", "-pix_fmt", "yuv420p", "-profile:v", "high"]
    if a:
        cmd += ["-c:a", "copy"] if ok_a else ["-c:a", "aac", "-b:a", "192k"]
    cmd += ["-movflags", "+faststart", str(dst)]
    log(f"  {'remux (no quality loss)' if ok_v and ok_a else 'converting to H.264/AAC MP4'}")
    sh(cmd)


def transcode(src, dst, h):
    r = int(h * 4.2)
    sh(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
        "-vf", f"scale=-2:{h}", "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
        "-maxrate", f"{r}k", "-bufsize", f"{2 * r}k", "-pix_fmt", "yuv420p", "-profile:v", "high",
        "-c:a", "aac", "-b:a", "128k", "-movflags", "+faststart", str(dst)])


def thumb(src, dur, dest):
    THUMBS.mkdir(parents=True, exist_ok=True)
    t = 3 if dur < 20 else dur * 0.15
    tmp = dest.with_name(dest.stem + ".tmp.jpg")
    sh(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-ss", f"{t:.1f}", "-i", str(src),
        "-frames:v", "1", "-vf", "scale=480:-2", "-q:v", "6", str(tmp)], timeout=240)
    if tmp.exists() and tmp.stat().st_size > 0:
        tmp.replace(dest)
        return True
    return False


def split(mp4, d, base):
    size = mp4.stat().st_size
    final = d / f"{base}.mp4"
    if size <= PART_LIMIT:
        if mp4 != final:
            mp4.rename(final)
        return [final]
    dur = probe(mp4)["duration"]
    seg = dur * (PART_LIMIT * 0.85 / size)
    for _ in range(6):
        for old in d.glob(f"{base}_p*.mp4"):
            old.unlink()
        sh(["ffmpeg", "-y", "-hide_banner", "-loglevel", "error", "-i", str(mp4), "-map", "0",
            "-c", "copy", "-f", "segment", "-segment_time", f"{seg:.0f}", "-reset_timestamps", "1",
            "-segment_start_number", "1", "-segment_format", "mp4",
            "-segment_format_options", "movflags=+faststart", str(d / f"{base}_p%02d.mp4")])
        parts = sorted(d.glob(f"{base}_p*.mp4"))
        if parts and all(p.stat().st_size < PART_LIMIT for p in parts):
            mp4.unlink()
            return parts
        seg *= 0.7
    raise RuntimeError("could not split the video under the 2 GiB asset limit")


def slug(t):
    s = re.sub(r"[^a-z0-9]+", "-", t.lower().encode("ascii", "ignore").decode()).strip("-")[:50].strip("-")
    return s or "video"


def upload_group(rels, tag, files):
    parts = []
    for f in files:
        log(f"  uploading {f.name} ({f.stat().st_size / 1e6:.0f} MB) -> {tag}")
        rels.upload(tag, f)
        parts.append({"url": f"https://github.com/{REPO}/releases/download/{tag}/{f.name}",
                      "size": f.stat().st_size, "duration": round(probe(f)["duration"])})
    return parts


def process(c, rels):
    d = WORK / c["id"]
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    try:
        src, info = download(c, d)
        up = str(info.get("upload_date") or "")
        date = c.get("date") or (f"{up[:4]}-{up[4:6]}-{up[6:]}" if re.fullmatch(r"\d{8}", up) else None) \
            or dt.date.today().isoformat()
        title = (c.get("title") or info.get("title") or c["id"]).strip()
        full = d / "full.mp4"
        convert(src, full)
        src.unlink()
        meta = probe(full)
        minimum_quality = c.get("min_quality")
        actual_quality = {"height": meta["height"], "duration": meta["duration"], "size": full.stat().st_size}
        if minimum_quality is not None and not upgrade_quality_verified(actual_quality, minimum_quality):
            raise QualityNotImproved(
            f"downloaded {meta['height']}p/{actual_quality['size']}B did not improve "
            f"existing {minimum_quality['height']}p/{minimum_quality['size']}B")
        base = f"{date}_{c['id']}_{slug(title)}"
        th = False
        try:
            th = thumb(full, meta["duration"], THUMBS / f"{c['id']}.jpg")
        except Exception as e:
            log(f"  thumbnail failed: {str(e)[:150]}")
        lows = []
        for h in RENDITIONS:
            if meta["height"] > h * 1.08:
                out = d / f"{base}_{h}p.mp4"
                log(f"  rendering {h}p")
                transcode(full, out, h)
                lows.append((h, out))
        groups = [(meta["height"], split(full, d, base))] + [(h, split(o, d, f"{base}_{h}p")) for h, o in lows]
        tag = rels.tag_for(date[:4], sum(len(f) for _, f in groups))
        res = []
        for h, files in groups:
            parts = upload_group(rels, tag, files)
            res.append({"height": h, "size": sum(p["size"] for p in parts), "parts": parts})
        best = res[0]
        return {"id": c["id"], "title": title, "date": date, "source": c["source"],
                "account": c.get("account"), "duration": round(meta["duration"]), "height": meta["height"],
                "size": best["size"], "parts": best["parts"], "variants": res[1:],
                "thumb": 1 if th else 0, "qcheck": now_iso()}
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ maintenance jobs
def backfill_thumbs(m, cap=80):
    n = 0
    for v in m["videos"]:
        if out_of_time() or n >= cap:
            break
        f = THUMBS / f"{v['id']}.jpg"
        if (v.get("thumb") and f.exists()) or v.get("thumbtried", 0) >= 3:
            continue
        n += 1
        try:
            ok = thumb(v["parts"][0]["url"], v["parts"][0].get("duration") or 0, f)
        except Exception as e:
            log(f"  thumb failed {v['id']}: {str(e)[:120]}")
            ok = False
        v["thumb"] = 1 if ok else 0
        if not ok:
            v["thumbtried"] = v.get("thumbtried", 0) + 1
    return n


def needs_var(v):
    have = {x["height"] for x in v.get("variants", [])}
    return bool(RENDITIONS) and v.get("vtried", 0) < 3 and len(v["parts"]) == 1 and \
        any((v.get("height") or 0) > h * 1.08 and h not in have for h in RENDITIONS)


def add_variants(v, rels):
    have = {x["height"] for x in v.get("variants", [])}
    need = [h for h in RENDITIONS if (v.get("height") or 0) > h * 1.08 and h not in have]
    d = WORK / ("v" + v["id"])
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    try:
        url = v["parts"][0]["url"]
        best = d / "best.mp4"
        log(f"  fetching original to build {need}")
        direct(url, v["source"], best)
        stem = Path(urlparse(url).path).stem
        outs = []
        for h in need:
            o = d / f"{stem}_{h}p.mp4"
            log(f"  rendering {h}p")
            transcode(best, o, h)
            outs.append((h, o))
        tag = rels.tag_for((v.get("date") or "undated")[:4], len(outs))
        vs = list(v.get("variants", []))
        for h, o in outs:
            parts = upload_group(rels, tag, [o])
            vs.append({"height": h, "size": parts[0]["size"], "parts": parts})
        vs.sort(key=lambda x: -x["height"])
        v["variants"] = vs
        return True
    finally:
        shutil.rmtree(d, ignore_errors=True)


def upgrade_candidates(m):
    return sorted((v for v in m["videos"] if (v.get("height") or 0) < UPGRADE_TARGET_H),
                  key=video_order, reverse=True)


def video_order(v):
    episode = episode_key(v.get("title")) or ""
    match = re.search(r"\|s(\d+)\|e(\d+)$", episode)
    season, number = (int(match[1]), int(match[2])) if match else (0, 0)
    return (v.get("date") or "", season, number, v["id"])


# ------------------------------------------------------------------ main flow
def wanted_title(title):
    if IMPORT_ALL or series_of(title):
        return True
    t = (title or "").casefold()
    return any(k in t for k in KEYWORDS)


def should_scan(i, done, m):
    if i in done or i in m["skipped"] or i in m["superseded"]:
        return False
    failed = m["failed"].get(i)
    return not (failed and failed["count"] >= MAX_TRIES)


def gather(item):
    url, list_title, acct = item
    info = page_info(url)
    if not info:
        return ("retry", vid(url))
    title = (list_title or info["title"] or "").strip()
    if info["title"] and len(info["title"]) > len(title):
        title = info["title"]
    if not wanted_title(title) or (SINCE and info["date"] and info["date"] < SINCE):
        return ("skip", vid(url), url)
    return ("ok", {"id": vid(url), "title": title, "source": url, "date": info["date"],
                   "media": info["media"], "account": acct, "q": probe_quality(url, info["media"])})


def doctor(channels):
    log(f"Channels ({len(channels)}): MAX_HEIGHT={MAX_H} RENDITIONS={RENDITIONS} keywords={KEYWORDS}")
    for ch in channels:
        try:
            links = crawl(ch)
        except Exception as e:
            log(f"  {ch}: failed {e}")
            continue
        log(f"  {account_of(ch)}: {len(links)} video link(s)")
        for u, t in list(links.items())[:3]:
            log(f"     {t[:60]} | key={episode_key(t)}")
        if links:
            first = next(iter(links))
            info = page_info(first)
            if info:
                log(f"     probe {first}: {probe_quality(first, info['media'])}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doctor", action="store_true")
    args = ap.parse_args()
    WORK.mkdir(parents=True, exist_ok=True)
    channels = merge_channels(load_channels(), CFG["channels"])
    if not channels:
        log("No Febspot channels configured. Add URLs to channels.txt.")
        return
    if args.doctor:
        return doctor(channels)

    m = load()
    if m is None:
        return
    h = hashlib.sha1(SERIES_FILE.read_bytes()).hexdigest() if SERIES_FILE.exists() else ""
    if m.get("serieshash") != h:
        m["skipped"] = {}
        m["serieshash"] = h
    if RETRY_FAILED:
        m["failed"] = {}
    rels = Releases()
    assign(m)
    save(m, channels)
    if commit("Organize library into series"):
        deploy_now()

    n = backfill_thumbs(m)
    if n:
        log(f"Built {n} thumbnail(s)")
        save(m, channels)
        if commit(f"Thumbnails ({n})"):
            deploy_now()

    links = {}
    for ch in channels:                      # channel order = tie-break order
        try:
            found = crawl(ch)
        except Exception as e:
            log(f"{ch}: crawl failed: {str(e)[:150]}")
            continue
        log(f"{account_of(ch)}: {len(found)} video(s)")
        for u, t in found.items():
            links.setdefault(u, (t, account_of(ch)))
    log(f"{len(links)} unique video link(s) across {len(channels)} channel(s)")

    done = {v["id"] for v in m["videos"]}

    todo = [(u, t, a) for u, (t, a) in links.items() if should_scan(vid(u), done, m)]
    log(f"{len(todo)} new video(s) to look at")
    results = []
    if todo:
        with ThreadPoolExecutor(6) as ex:
            results = list(ex.map(gather, todo))
    cands = []
    for r in results:
        if r[0] == "skip":
            m["skipped"][r[1]] = r[2]
        elif r[0] == "ok":
            cands.append(r[1])
    cands = select(m, cands)
    cands.sort(key=video_order, reverse=True)
    log(f"{len(cands)} to download")

    processed, failed = 0, 0
    for idx, c in enumerate(cands, 1):
        if out_of_time():
            log("Time budget reached; the rest continues in the next run")
            break
        q = c.get("q") or {}
        log(f"[{idx}/{len(cands)}] {c['date']} {c['title']} ({q.get('height')}p, from {c.get('account')})")
        try:
            if c.get("replaces"):
                replaced = [x for x in m["videos"] if x["id"] in c["replaces"]]
                if replaced:
                    current = replaced[0]
                    for old in replaced[1:]:
                        if better(q_of(old), q_of(current)):
                            current = old
                    c["min_quality"] = {"height": current.get("height") or 0,
                                         "duration": current.get("duration") or 0,
                                         "size": current.get("size") or 0}
            v = process(c, rels)
            for oid in c.get("replaces", []):
                old = next((x for x in m["videos"] if x["id"] == oid), None)
                if old:
                    log(f"  replacing the {old.get('height')}p copy with {v['height']}p")
                    supersede(m, oid, v)
                    drop_assets(urls(old), urls(v), rels)
                    (THUMBS / f"{oid}.jpg").unlink(missing_ok=True)
            m["videos"].append(v)
            m["failed"].pop(c["id"], None)
            processed += 1
            assign(m)
            save(m, channels)
            if commit(f"Add {v['date']} {v['title'][:60]}"):
                deploy_now()
        except QualityNotImproved as e:
            log(f"  kept existing copy: {e}")
            m["duplicates"][c["id"]] = c["source"]
            m["failed"].pop(c["id"], None)
            save(m, channels)
        except Exception as e:
            failed += 1
            traceback.print_exc()
            f = m["failed"].setdefault(c["id"], {"count": 0})
            f.update(count=f["count"] + 1, error=str(e)[:300], title=c["title"], source=c["source"])
            save(m, channels)

    # Re-probe every sub-1080p source on each run, newest first.
    for v in upgrade_candidates(m):
        if out_of_time():
            break
        media = (page_info(v["source"]) or {}).get("media", [])
        quality = probe_quality(v["source"], media)
        bh = quality["height"]
        v["qcheck"] = now_iso()
        if bh > (v.get("height") or 0) + 40:
            log(f"Upgrade: {v['title'][:60]} {v.get('height')}p -> {bh}p")
            try:
                new = process({"id": v["id"], "title": v["title"], "date": v["date"],
                               "source": v["source"], "media": media, "account": v.get("account"),
                               "q": quality, "min_quality": {"height": v.get("height") or 0,
                                                                "duration": v.get("duration") or 0,
                                                                "size": v.get("size") or 0}}, rels)
                drop_assets(urls(v), urls(new), rels)
                v.clear()
                v.update(new)
                processed += 1
                assign(m)
                save(m, channels)
                if commit(f"Upgrade quality {v['date']} {v['title'][:50]}"):
                    deploy_now()
            except QualityNotImproved as e:
                log(f"  kept existing copy: {e}")
            except Exception:
                traceback.print_exc()
        save(m, channels)

    for v in sorted([x for x in m["videos"] if needs_var(x)], key=lambda x: x.get("date") or "", reverse=True):
        if out_of_time():
            break
        log(f"Renditions for {v['title'][:60]}")
        try:
            if add_variants(v, rels):
                processed += 1
                save(m, channels)
                if commit(f"Add lower qualities {v['date']}"):
                    deploy_now()
        except Exception as e:
            v["vtried"] = v.get("vtried", 0) + 1
            log(f"  failed: {str(e)[:200]}")
            save(m, channels)

    have = {v["id"] for v in m["videos"]}
    remaining = sum(1 for c in cands if c["id"] not in have and m["failed"].get(c["id"], {}).get("count", 0) < MAX_TRIES)
    remaining += sum(1 for v in m["videos"] if needs_var(v))
    m["checked"] = now_iso()
    assign(m)
    save(m, channels)
    if commit("Daily check"):
        deploy_now()
    log(f"Done: {processed} changes, {failed} failed, {remaining} remaining")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"remaining={remaining}\nprocessed={processed}\n")


if __name__ == "__main__":
    try:
        main()
    except SystemExit:
        raise
    except Exception:
        traceback.print_exc()
        print("::warning::sync hit an error; see the log above. Exiting 0 so the site still deploys.")
    sys.exit(0)
