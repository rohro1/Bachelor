#!/usr/bin/env python3
"""FebVault v2: mirror Febspot + YouTube into GitHub release assets, build thumbnails,
lower-quality renditions, series folders, and publish data/library.json."""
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
WORK = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "febvault"
COOKIES = WORK / "yt_cookies.txt"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}

CHANNEL = os.environ.get("CHANNEL_URL", "").strip()
KEYWORDS = [k.strip().casefold() for k in os.environ.get("TITLE_KEYWORDS", "").split(",") if k.strip()]
SINCE = os.environ.get("SINCE_DATE", "").strip()
VIDEO_RE = re.compile(os.environ.get("VIDEO_URL_REGEX") or
                      r"febspot\.com/(?:video|videos|watch|v)/[^/?#\s\"'<>]+", re.I)
BUDGET = float(os.environ.get("TIME_BUDGET_MIN") or 290) * 60
REPO = os.environ.get("GITHUB_REPOSITORY", "")
RETRY_FAILED = os.environ.get("RETRY_FAILED") == "1"
MAX_H = int(os.environ.get("MAX_HEIGHT") or 1080)           # highest resolution to keep
RENDITIONS = sorted({int(x) for x in re.findall(r"\d+", os.environ.get("RENDITIONS") or "720,480")
                     if int(x) > 0}, reverse=True)           # extra lower qualities (0 = none)
PART_LIMIT = 1_900_000_000
MAX_ASSETS = 900
MAX_TRIES = 3
T0 = time.monotonic()
NEXT_WORDS = {"next", "next »", "next ›", "»", "›", ">", "more", "load more", "show more"}
_last_deploy = [None]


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


def is_yt(u):
    return "youtube.com" in u or "youtu.be" in u


def yopts(headers=None, **kw):
    o = {"quiet": True, "no_warnings": True}
    if headers:
        o["http_headers"] = headers
    if COOKIES.exists():
        o["cookiefile"] = str(COOKIES)
    o.update(kw)
    return o


# ------------------------------------------------------------------ series.txt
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

# Production policy: this launcher imports Febspot only.
FEBSPOT_ONLY = os.environ.get("FEBSPOT_ONLY", "1") == "1"
if FEBSPOT_ONLY:
    CFG["channels"] = []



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


def yvid(video_id):
    return "yt" + hashlib.sha1(("youtube:" + video_id).encode()).hexdigest()[:10]


def crawl():
    found, seen, todo = {}, set(), [CHANNEL]
    base = urlparse(CHANNEL)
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
            u = CHANNEL + ("&" if "?" in CHANNEL else "?") + f"page={n}"
            html = get(u)
            if not html:
                break
            new, _ = scan(u, html)
            if new == 0:
                break
    return {u: t for u, t in found.items()}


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
        if u.startswith("http") and u not in out:
            out.append(u)

    for p in ("og:video", "og:video:url", "og:video:secure_url"):
        t = soup.find("meta", attrs={"property": p})
        if t:
            add(t.get("content"))
    for t in soup.find_all(["video", "source"]):
        add(t.get("src"))
        add(t.get("data-src"))
    for m in MEDIA_RE.findall(html):
        add(m)
    return sorted(out, key=lambda u: ".m3u8" not in u)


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


# ------------------------------------------------------------------ YouTube
def yt_list(url):
    u = url.strip()
    if re.search(r"youtube\.com/(@[^/?#]+|channel/[^/?#]+|c/[^/?#]+|user/[^/?#]+)/?$", u):
        u = u.rstrip("/") + "/videos"
    out = []

    def walk(es):
        for e in es or []:
            if not e:
                continue
            if e.get("_type") == "playlist" and e.get("entries") is not None:
                walk(e["entries"])
            elif e.get("id"):
                out.append((f"https://www.youtube.com/watch?v={e['id']}", (e.get("title") or "").strip()))

    try:
        with yt_dlp.YoutubeDL(yopts(extract_flat="in_playlist", skip_download=True)) as y:
            info = y.extract_info(u, download=False)
        walk(info.get("entries"))
    except Exception as ex:
        log(f"  YouTube list failed for {u}: {str(ex)[:250]}")
    return out


def gather_yt(item):
    url, flat_title = item
    try:
        with yt_dlp.YoutubeDL(yopts(noplaylist=True)) as y:
            info = y.extract_info(url, download=False)
    except Exception as e:
        log(f"  YouTube info failed {url}: {str(e)[:160]}")
        return ("retry", yvid(url.split("v=")[1]))
    up = str(info.get("upload_date") or "")
    date = f"{up[:4]}-{up[4:6]}-{up[6:]}" if re.fullmatch(r"\d{8}", up) else None
    return ("ok", {"id": yvid(url.split("v=")[1]), "title": (info.get("title") or flat_title).strip(),
                   "source": url, "date": date, "media": []})


# ------------------------------------------------------------------ manifest + git
def load():
    if MANIFEST.exists():
        try:
            return json.loads(MANIFEST.read_text())
        except ValueError:
            pass
    return {"version": 2, "videos": [], "skipped": {}, "failed": {}}


def save(m):
    m["videos"].sort(key=lambda v: (v.get("date") or "", v["id"]), reverse=True)
    m["channel"], m["updated"] = CHANNEL, now_iso()
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    tmp = MANIFEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(m, indent=1, ensure_ascii=False))
    tmp.replace(MANIFEST)


def commit(msg):
    try:
        (ROOT / "data" / "activity.log").write_text("\n".join(ACTIVITY) + "\n", encoding="utf-8")
    except Exception:
        pass
    subprocess.run(["git", "-C", str(ROOT), "add", "data"], check=True)
    if subprocess.run(["git", "-C", str(ROOT), "diff", "--cached", "--quiet"]).returncode == 0:
        return
    subprocess.run(["git", "-C", str(ROOT), "commit", "-q", "-m", msg], check=True)
    for _ in range(3):
        if subprocess.run(["git", "-C", str(ROOT), "push", "-q", "origin", "HEAD:main"]).returncode == 0:
            return
        subprocess.run(["git", "-C", str(ROOT), "pull", "-q", "--rebase", "origin", "main"])
    log("WARNING: could not push the library file; it will be retried next commit")


def deploy_now(force=False):
    """Ask the Pages workflow to publish the latest data (throttled to once per 30 min)."""
    if not REPO:
        return
    if not force and _last_deploy[0] and time.monotonic() - _last_deploy[0] < 1800:
        return
    subprocess.run(["gh", "workflow", "run", "pages.yml", "-R", REPO], capture_output=True)
    _last_deploy[0] = time.monotonic()


# ------------------------------------------------------------------ GitHub releases
def split_url(u):
    mm = re.search(r"/download/([^/]+)/([^/?#]+)$", u)
    return (mm[1], unquote(mm[2])) if mm else (None, None)


class Releases:
    def __init__(self):
        self.c = {}

    def assets(self, tag):
        if tag in self.c:
            return self.c[tag]
        exists = subprocess.run(["gh", "release", "view", tag, "-R", REPO], capture_output=True).returncode == 0
        if not exists:
            sh(["gh", "release", "create", tag, "-R", REPO, "--title", tag,
                "--notes", "FebVault video storage", "--latest=false"])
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
    yt = is_yt(c["source"])
    for src in [c["source"]] + c["media"][:6]:
        for p in d.glob("src.*"):
            p.unlink()
        try:
            opts = yopts(headers=None if yt else {**HEADERS, "Referer": c["source"]},
                         format=FMT, format_sort=["res", "vcodec:h264", "acodec:aac", "fps", "br"],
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
                    direct(src, c["source"], dest)
                    if dest.stat().st_size > 0:
                        return dest, {}
                except Exception as e2:
                    last = e2
    raise RuntimeError(f"could not download any media source: {str(last)[:300]}")


def best_height(src, media):
    """Highest height (<= MAX_H) currently offered by the source, 0 if unknown."""
    for s in [src] + list(media)[:3]:
        try:
            hdr = None if is_yt(s) else {**HEADERS, "Referer": src}
            with yt_dlp.YoutubeDL(yopts(headers=hdr, noplaylist=True)) as y:
                inf = y.extract_info(s, download=False)
            hs = [f.get("height") or 0 for f in inf.get("formats", [])
                  if f.get("vcodec") != "none" and (f.get("height") or 0) <= MAX_H]
            if not hs and inf.get("height"):
                hs = [inf["height"]]
            if hs and max(hs) > 0:
                return max(hs)
        except Exception:
            continue
    return 0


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
                "duration": round(meta["duration"]), "height": meta["height"],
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


def due(v):
    q = v.get("qcheck")
    if not q:
        return True
    try:
        age = (dt.date.today() - dt.date.fromisoformat(v["date"])).days
    except Exception:
        age = 999
    gap = 18 if age < 14 else 70 if age < 90 else 160
    try:
        return (dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(q)).total_seconds() / 3600 >= gap
    except ValueError:
        return True


# ------------------------------------------------------------------ main flow
def gather(item):
    url, list_title = item
    info = page_info(url)
    if not info:
        return ("retry", vid(url))
    title = (list_title or info["title"] or "").strip()
    if info["title"] and len(info["title"]) > len(title):
        title = info["title"]
    if KEYWORDS and not any(k in (list_title or "").casefold() or k in (info["title"] or "").casefold()
                            for k in KEYWORDS):
        return ("skip", vid(url), url)
    if SINCE and info["date"] and info["date"] < SINCE:
        return ("skip", vid(url), url)
    return ("ok", {"id": vid(url), "title": title, "source": url, "date": info["date"], "media": info["media"]})


def gather_any(it):
    return gather((it[1], it[2])) if it[0] == "f" else gather_yt((it[1], it[2]))


def doctor():
    log(f"Febspot channel: {CHANNEL or '(none)'}")
    log(f"series.txt: {len(CFG['series'])} series, {len(CFG['channels'])} YouTube link(s)")
    for s in CFG["series"]:
        log(f"  {s['id']} {s['name']}: {s['keywords']}")
    log(f"MAX_HEIGHT={MAX_H} RENDITIONS={RENDITIONS} cookies={'yes' if os.environ.get('YT_COOKIES') else 'no'}")
    for ch in CFG["channels"]:
        lst = yt_list(ch)
        log(f"YouTube {ch}: {len(lst)} videos; matching your series: {sum(1 for _, t in lst if series_of(t))}")
        for u, t in lst[:5]:
            log(f"   {t[:70]} -> {series_of(t)}")
    if not CHANNEL:
        return
    try:
        r = requests.get(CHANNEL, headers=HEADERS, timeout=30)
        log(f"Channel page: HTTP {r.status_code}, {len(r.text)} bytes")
    except Exception as e:
        log(f"Channel page failed: {e}")
        return
    links = crawl()
    log(f"Video links found: {len(links)}")
    for u, t in list(links.items())[:10]:
        log(f"  {u} | {t[:60]}")
    if not links:
        soup = BeautifulSoup(r.text, "html.parser")
        log("No links matched VIDEO_URL_REGEX. Links actually on the page:")
        for a in soup.find_all("a", href=True)[:40]:
            log(f"  {urljoin(CHANNEL, a['href'])}")
        return
    first = next(iter(links))
    info = page_info(first)
    if not info:
        log(f"Could not fetch {first}")
        return
    log(f"First video: {first}\n  title={info['title']!r} date={info['date']}")
    log(f"  media URLs: {info['media'][:5]}  best height offered: {best_height(first, info['media'])}p")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doctor", action="store_true")
    args = ap.parse_args()
    WORK.mkdir(parents=True, exist_ok=True)
    if os.environ.get("YT_COOKIES"):
        COOKIES.write_text(os.environ["YT_COOKIES"])
    if not CHANNEL and not CFG["channels"]:
        sys.exit("Set CHANNEL_URL (Actions variable) and/or add YouTube links to series.txt")
    if args.doctor:
        return doctor()

    m = load()
    h = hashlib.sha1(SERIES_FILE.read_bytes()).hexdigest() if SERIES_FILE.exists() else ""
    if m.get("serieshash") != h:      # series.txt changed: re-evaluate YouTube videos that were skipped
        m["skipped"] = {k: v for k, v in m["skipped"].items() if not k.startswith("yt")}
        m["serieshash"] = h
    if RETRY_FAILED:
        m["failed"] = {}
    rels = Releases()
    assign(m)
    save(m)
    commit("Organize library into series")
    deploy_now(True)

    n = backfill_thumbs(m)
    if n:
        log(f"Built {n} thumbnail(s)")
        save(m)
        commit(f"Thumbnails ({n})")
        deploy_now(True)

    links = crawl() if CHANNEL else {}
    ytl, seen_y = [], set()
    for ch in CFG["channels"]:
        for u, t in yt_list(ch):
            if u not in seen_y:
                seen_y.add(u)
                ytl.append((u, t))
    log(f"Febspot lists {len(links)} video(s); YouTube lists {len(ytl)}")
    if not links and not ytl:
        log("No video links found.")
        if CHANNEL:
            doctor()
        sys.exit(1)

    done = {v["id"] for v in m["videos"]}

    def want(i):
        if i in done or i in m["skipped"]:
            return False
        f = m["failed"].get(i)
        return not (f and f["count"] >= MAX_TRIES)

    todo = []
    for url, t in links.items():
        if want(vid(url)):
            todo.append(("f", url, t))
    for url, t in ytl:
        i = yvid(url.split("v=")[1])
        if not want(i):
            continue
        if not series_of(t):            # keyword filter: only import videos that belong to one of your series
            m["skipped"][i] = url
            continue
        todo.append(("y", url, t))
    log(f"{len(todo)} video(s) to look at")
    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(gather_any, todo))
    cands = []
    for r in results:
        if r[0] == "skip":
            m["skipped"][r[1]] = r[2]
        elif r[0] == "ok":
            cands.append(r[1])

    keys = {(v.get("series"), v.get("ep")) for v in m["videos"] if v.get("ep") and v.get("series") != "other"}
    uniq = []
    for c in cands:                     # skip an episode that is already in the library (e.g. on both sites)
        s, e = series_of(c["title"]), ep_of(c["title"])
        if s and e and (s, e) in keys:
            log(f"  duplicate episode, skipping: {c['title'][:70]}")
            m["skipped"][c["id"]] = c["source"]
            continue
        if s and e:
            keys.add((s, e))
        uniq.append(c)
    cands = sorted(uniq, key=lambda c: c["date"] or "", reverse=True)
    log(f"{len(cands)} to download")

    processed, failed = 0, 0
    for idx, c in enumerate(cands, 1):
        if out_of_time():
            log("Time budget reached; the rest continues in the next run")
            break
        log(f"[{idx}/{len(cands)}] {c['date']} {c['title']}")
        try:
            v = process(c, rels)
            m["videos"].append(v)
            m["failed"].pop(c["id"], None)
            processed += 1
            assign(m)
            save(m)
            commit(f"Add {v['date']} {v['title'][:60]}")
            deploy_now()
        except Exception as e:
            failed += 1
            traceback.print_exc()
            f = m["failed"].setdefault(c["id"], {"count": 0})
            f.update(count=f["count"] + 1, error=str(e)[:300], title=c["title"], source=c["source"])
            save(m)

    # quality upgrades: re-check lower-quality videos and replace them once a better version exists
    ups = 0
    for v in sorted(m["videos"], key=lambda x: x.get("date") or "", reverse=True):
        if out_of_time() or ups >= 25:
            break
        if (v.get("height") or 0) >= MAX_H or not due(v):
            continue
        ups += 1
        media = [] if is_yt(v["source"]) else ((page_info(v["source"]) or {}).get("media", []))
        bh = best_height(v["source"], media)
        v["qcheck"] = now_iso()
        if bh > (v.get("height") or 0) + 40:
            log(f"Upgrade: {v['title'][:60]} {v.get('height')}p -> {bh}p")
            try:
                new = process({"id": v["id"], "title": v["title"], "date": v["date"],
                               "source": v["source"], "media": media}, rels)
                urls = lambda x: {p["url"] for p in x["parts"]} | \
                    {p["url"] for y in x.get("variants", []) for p in y["parts"]}
                for u in urls(v) - urls(new):
                    tag, name = split_url(u)
                    if tag:
                        rels.delete(tag, name)
                v.clear()
                v.update(new)
                processed += 1
                assign(m)
                save(m)
                commit(f"Upgrade quality {v['date']} {v['title'][:50]}")
                deploy_now()
            except Exception:
                traceback.print_exc()
        save(m)

    # add lower-quality renditions to videos that don't have them yet (newest first)
    for v in sorted([x for x in m["videos"] if needs_var(x)], key=lambda x: x.get("date") or "", reverse=True):
        if out_of_time():
            break
        log(f"Renditions for {v['title'][:60]}")
        try:
            if add_variants(v, rels):
                processed += 1
                save(m)
                commit(f"Add lower qualities {v['date']}")
                deploy_now()
        except Exception as e:
            v["vtried"] = v.get("vtried", 0) + 1
            log(f"  failed: {str(e)[:200]}")
            save(m)

    have = {v["id"] for v in m["videos"]}
    remaining = sum(1 for c in cands if c["id"] not in have and m["failed"].get(c["id"], {}).get("count", 0) < MAX_TRIES)
    remaining += sum(1 for v in m["videos"] if needs_var(v))
    m["checked"] = now_iso()
    assign(m)
    save(m)
    commit("Daily check")
    deploy_now(True)
    log(f"Done: {processed} changes, {failed} failed, {remaining} remaining")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"remaining={remaining}\nprocessed={processed}\n")
    if failed and not processed:
        sys.exit(1)


if __name__ == "__main__":
    main()
