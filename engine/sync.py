#!/usr/bin/env python3
"""FebVault: mirror a Febspot channel into GitHub release assets and publish data/library.json.
Febspot-only: crawling is limited to febspot.com and yt-dlp is limited to the generic/Febspot extractors."""
import argparse, datetime as dt, hashlib, html as htmlmod, json, os, re, shutil, subprocess, sys, time, traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import yt_dlp
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "data" / "library.json"
WORK = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "febvault"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}

CHANNEL = os.environ.get("CHANNEL_URL", "").strip()
KEYWORDS = [k.strip().casefold() for k in os.environ.get("TITLE_KEYWORDS", "").split(",") if k.strip()]
SINCE = os.environ.get("SINCE_DATE", "").strip()
CUSTOM_REGEX = os.environ.get("VIDEO_URL_REGEX") or ""
VIDEO_RE = re.compile(CUSTOM_REGEX or r"febspot\.com/(?:video|videos|watch|v)/[^/?#\s\"'<>]+", re.I)
BUDGET = float(os.environ.get("TIME_BUDGET_MIN") or 290) * 60
REPO = os.environ.get("GITHUB_REPOSITORY", "")
RETRY_FAILED = os.environ.get("RETRY_FAILED") == "1"
PART_LIMIT = 1_900_000_000      # GitHub release assets must stay under 2 GiB
MAX_ASSETS = 900                # GitHub allows 1000 assets per release
MAX_TRIES = 3
T0 = time.monotonic()
NEXT_WORDS = {"next", "next »", "next ›", "»", "›", ">", "more", "load more", "show more"}

# Febspot-only switches. YouTube and every other site are disabled unless ALLOW_ANY_EXTRACTOR=1.
FEB_HOST = "febspot.com"
ANY_EXTRACTOR = os.environ.get("ALLOW_ANY_EXTRACTOR") == "1"
EXTRACTORS = None if ANY_EXTRACTOR else [r"(?i)^(generic|febspot.*)$"]

TAIL_RE = re.compile(r"(?:\s*\|\s*(?:like\b[^|]*|share|comment[^|]*|subscribe[^|]*))+\s*$", re.I)


def log(m):
    print(m, flush=True)


def sh(cmd, **kw):
    r = subprocess.run(cmd, text=True, capture_output=True, **kw)
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {(r.stderr or r.stdout).strip()[-600:]}")
    return r.stdout


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def clean_title(t):
    t = htmlmod.unescape(t or "")
    return re.sub(r"\s+", " ", TAIL_RE.sub("", t)).strip()


def ep_of(t):
    m = re.search(r"episode\s*(\d+)", t or "", re.I)
    return int(m[1]) if m else None


def is_feb(u):
    return urlparse(u).netloc.lower().endswith(FEB_HOST)


def ydl_opts(extra=None):
    o = {"quiet": True, "no_warnings": True, "noplaylist": True}
    if EXTRACTORS:
        o["allowed_extractors"] = EXTRACTORS
    o.update(extra or {})
    return o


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


def crawl():
    found, seen, todo = {}, set(), [CHANNEL]
    base = urlparse(CHANNEL)
    pages = 0

    def scan(u, html):
        new = 0
        soup = BeautifulSoup(html, "html.parser")
        for a in soup.find_all("a", href=True):
            href = urljoin(u, a["href"]).split("#")[0]
            if VIDEO_RE.search(href) and (CUSTOM_REGEX or is_feb(href)):
                n = norm(href)
                text = clean_title(a.get_text(" ", strip=True) or a.get("title") or "")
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
    if pages == 1:      # no pagination links found: probe ?page=N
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
    title = clean_title(title)
    raw = meta("article:published_time", "uploadDate", "datePublished", "og:video:release_date", "og:updated_time")
    if not raw:
        m = re.search(r'"(?:uploadDate|datePublished)"\s*:\s*"([^"]+)"', html)
        raw = m.group(1) if m else None
    if not raw:
        t = soup.find("time", attrs={"datetime": True})
        raw = t["datetime"] if t else None
    return {"title": title, "date": parse_date(raw), "media": media_urls(html, url), "html": html}


# ------------------------------------------------------------------ manifest + git
def load():
    if MANIFEST.exists():
        try:
            return json.loads(MANIFEST.read_text())
        except ValueError:
            pass
    return {"version": 1, "videos": [], "skipped": {}, "failed": {}}


def save(m):
    for v in m["videos"]:
        v["title"] = clean_title(v.get("title"))
        v["ep"] = ep_of(v["title"])
    m["videos"].sort(key=lambda v: (v.get("date") or "", v.get("ep") or 0, v["id"]), reverse=True)
    m["channel"], m["updated"] = CHANNEL, now_iso()
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    tmp = MANIFEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(m, indent=1, ensure_ascii=False))
    tmp.replace(MANIFEST)


def commit(msg):
    subprocess.run(["git", "-C", str(ROOT), "add", "data"], check=True)
    if subprocess.run(["git", "-C", str(ROOT), "diff", "--cached", "--quiet"]).returncode == 0:
        return
    subprocess.run(["git", "-C", str(ROOT), "commit", "-q", "-m", msg], check=True)
    for _ in range(3):
        if subprocess.run(["git", "-C", str(ROOT), "push", "-q", "origin", "HEAD:main"]).returncode == 0:
            return
        subprocess.run(["git", "-C", str(ROOT), "pull", "-q", "--rebase", "origin", "main"])
    log("WARNING: could not push the library file; it will be retried next commit")


# ------------------------------------------------------------------ GitHub releases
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


def download(c, d):
    last = None
    for src in [c["source"]] + c["media"][:6]:
        for p in d.glob("src.*"):
            p.unlink()
        try:
            opts = ydl_opts({"format": "bv*+ba/b", "format_sort": ["res", "fps", "br"],
                             "merge_output_format": "mkv", "outtmpl": str(d / "src.%(ext)s"),
                             "http_headers": {**HEADERS, "Referer": c["source"]},
                             "retries": 10, "fragment_retries": 10, "concurrent_fragment_downloads": 4})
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


def split(mp4, d, base):
    size = mp4.stat().st_size
    final = d / f"{base}.mp4"
    if size <= PART_LIMIT:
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


def process(c, rels):
    d = WORK / c["id"]
    shutil.rmtree(d, ignore_errors=True)
    d.mkdir(parents=True)
    try:
        src, info = download(c, d)
        up = str(info.get("upload_date") or "")
        date = c["date"] or (f"{up[:4]}-{up[4:6]}-{up[6:]}" if re.fullmatch(r"\d{8}", up) else None) \
            or dt.date.today().isoformat()
        title = clean_title(c["title"] or info.get("title") or c["id"])
        full = d / "full.mp4"
        convert(src, full)
        src.unlink()
        meta = probe(full)
        base = f"{date}_{c['id']}_{slug(title)}"
        files = split(full, d, base)
        tag = rels.tag_for(date[:4], len(files))
        parts = []
        for f in files:
            log(f"  uploading {f.name} ({f.stat().st_size / 1e6:.0f} MB) -> {tag}")
            rels.upload(tag, f)
            parts.append({"url": f"https://github.com/{REPO}/releases/download/{tag}/{f.name}",
                          "size": f.stat().st_size, "duration": round(probe(f)["duration"])})
        return {"id": c["id"], "title": title, "ep": ep_of(title), "date": date, "source": c["source"],
                "duration": round(meta["duration"]), "height": meta["height"],
                "size": sum(p["size"] for p in parts), "parts": parts}
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ main flow
def gather(item):
    url, list_title = item
    list_title = clean_title(list_title)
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


def doctor():
    log(f"Channel: {CHANNEL}")
    log(f"Febspot-only mode: {'OFF (all extractors)' if ANY_EXTRACTOR else 'ON (generic/febspot extractors only)'}")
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
    log(f"First video: {first}\n  title={info['title']!r} date={info['date']} ep={ep_of(info['title'])}")
    log(f"  <video> tags={info['html'].count('<video')} iframes={info['html'].count('<iframe')} "
        f"m3u8 mentions={info['html'].lower().count('.m3u8')}")
    log(f"  media URLs: {info['media'][:5]}")
    for src in [first] + info["media"][:3]:
        try:
            with yt_dlp.YoutubeDL(ydl_opts({"http_headers": {**HEADERS, "Referer": first}})) as y:
                inf = y.extract_info(src, download=False)
            log(f"  yt-dlp OK via {src[:90]}")
            for f in inf.get("formats", [])[:20]:
                log(f"    {f.get('format_id')} {f.get('height')}p v={f.get('vcodec')} a={f.get('acodec')} {f.get('protocol')}")
            return
        except Exception as e:
            log(f"  yt-dlp failed via {src[:90]}: {str(e)[:200]}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--doctor", action="store_true")
    args = ap.parse_args()
    if not CHANNEL:
        sys.exit("CHANNEL_URL is not set (repo Settings > Secrets and variables > Actions > Variables)")
    if args.doctor:
        return doctor()
    m = load()
    if RETRY_FAILED:
        m["failed"] = {}
    links = crawl()
    log(f"Channel lists {len(links)} video link(s)")
    if not links:
        log("No video links found. Diagnostics:")
        doctor()
        sys.exit(1)
    done = {v["id"] for v in m["videos"]}
    todo = []
    for url, t in links.items():
        i = vid(url)
        if i in done or i in m["skipped"]:
            continue
        f = m["failed"].get(i)
        if f and f["count"] >= MAX_TRIES:
            continue
        todo.append((url, t))
    log(f"{len(todo)} video(s) to look at")
    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(gather, todo))
    cands = []
    for r in results:
        if r[0] == "skip":
            m["skipped"][r[1]] = r[2]
        elif r[0] == "ok":
            cands.append(r[1])
    cands.sort(key=lambda c: (c["date"] or "", ep_of(c["title"]) or 0), reverse=True)     # newest first
    log(f"{len(cands)} to download")

    rels, processed, failed = Releases(), 0, 0
    WORK.mkdir(parents=True, exist_ok=True)
    for idx, c in enumerate(cands, 1):
        if time.monotonic() - T0 > BUDGET:
            log("Time budget reached; the rest continues in the next run")
            break
        log(f"[{idx}/{len(cands)}] {c['date']} {c['title']}")
        try:
            v = process(c, rels)
            m["videos"].append(v)
            m["failed"].pop(c["id"], None)
            processed += 1
            save(m)
            commit(f"Add {v['date']} {v['title'][:60]}")
        except Exception as e:
            failed += 1
            traceback.print_exc()
            f = m["failed"].setdefault(c["id"], {"count": 0})
            f.update(count=f["count"] + 1, error=str(e)[:300], title=c["title"], source=c["source"])
            save(m)
    have = {v["id"] for v in m["videos"]}
    remaining = sum(1 for c in cands if c["id"] not in have and m["failed"].get(c["id"], {}).get("count", 0) < MAX_TRIES)
    m["checked"] = now_iso()
    save(m)
    commit("Daily check")
    log(f"Done: {processed} added, {failed} failed, {remaining} remaining")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a") as f:
            f.write(f"remaining={remaining}\nprocessed={processed}\n")
    if failed and not processed:
        sys.exit(1)


if __name__ == "__main__":
    main()
