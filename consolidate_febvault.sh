#!/usr/bin/env bash
# =============================================================================
# FebVault consolidation: ONE engine, many channels, best-copy selection.
#
#   bash consolidate_febvault.sh                  # run inside the repo / Codespace
#   bash consolidate_febvault.sh /path/to/repo    # or point it at the repo
#   bash consolidate_febvault.sh URL [URL ...]    # optional: add channels while you're at it
#
# What it does (nothing is force-pushed, nothing is deleted):
#   1. Backs up everything (git bundle + working-tree tarball + backup branch)
#   2. Aborts any half-finished rebase/merge, fetches origin
#   3. Puts local main exactly on origin/main (the production history)
#   4. Installs the unified engine, workflow, channels.txt and a self-test
#   5. Runs syntax / logic / library-integrity tests; stops if anything fails
#   6. Verifies data/library.json is byte-for-byte untouched
#   7. Commits and pushes with a normal (fast-forward) push
#
# Channels live in channels.txt (one URL per line). Edit it on GitHub or here.
# =============================================================================
set -euo pipefail

say() { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
ok()  { printf '\033[1;32m  ok\033[0m  %s\n' "$*"; }
die() { printf '\n\033[1;31mSTOP: %s\033[0m\n' "$*" >&2; exit 1; }

# ---------------------------------------------------------------- arguments
REPO_DIR=""
CHANNEL_ARGS=()
for a in "$@"; do
  case "$a" in
    http*|www.*|febspot.com*) CHANNEL_ARGS+=("$a") ;;
    *) REPO_DIR="$a" ;;
  esac
done

if [ -z "$REPO_DIR" ]; then
  if [ -d /workspaces/Bachelor/febvault/.git ]; then REPO_DIR=/workspaces/Bachelor/febvault
  elif git rev-parse --show-toplevel >/dev/null 2>&1; then REPO_DIR="$(git rev-parse --show-toplevel)"
  else die "Run this inside the febvault repo, or pass its path: bash consolidate_febvault.sh /path/to/febvault"
  fi
fi
cd "$REPO_DIR"
git rev-parse --git-dir >/dev/null 2>&1 || die "$REPO_DIR is not a git repository"
REPO_DIR="$(pwd)"
command -v python3 >/dev/null || die "python3 is required"

# ---------------------------------------------------------------- 1. backup
say "1/7  Backing up"
TS="$(date +%Y%m%d-%H%M%S)"
BK="$HOME/febvault-backups/$TS"
mkdir -p "$BK"
git bundle create "$BK/repo.bundle" --all >/dev/null 2>&1 || true
tar --exclude=.git -czf "$BK/working-tree.tgz" -C "$REPO_DIR" .
git branch "backup/pre-consolidation-$TS" HEAD >/dev/null 2>&1 || true
ok "backup folder: $BK"
ok "backup branch: backup/pre-consolidation-$TS"

# ---------------------------------------------------------------- 2. clean state + fetch
say "2/7  Clearing any unfinished git operation and fetching origin"
for op in rebase merge cherry-pick am; do git "$op" --abort >/dev/null 2>&1 || true; done
git remote get-url origin >/dev/null 2>&1 || die "no 'origin' remote configured"
git fetch origin --prune || die "could not reach origin (network / auth)"
git rev-parse --verify origin/main >/dev/null 2>&1 || die "origin/main does not exist"
ok "origin: $(git remote get-url origin)"

# ---------------------------------------------------------------- 3. guard + align with production
say "3/7  Checking production engine, then aligning main with origin/main"
git show origin/main:engine/sync.py > "$BK/origin_sync.py" 2>/dev/null \
  || die "origin/main has no engine/sync.py"
git show origin/main:data/library.json > "$BK/origin_library.json" 2>/dev/null \
  || die "origin/main has no data/library.json"
OLD_LINES="$(wc -l < "$BK/origin_sync.py" | tr -d ' ')"
if grep -q 'def episode_key' "$BK/origin_sync.py"; then
  ok "origin/main already has the unified engine - will just refresh files"
elif grep -qiE 'youtube\.com|youtu\.be|youtube[_-]|thumbnail|rendition' "$BK/origin_sync.py" && [ "${FORCE:-0}" != "1" ]; then
  die "origin/main's engine/sync.py ($OLD_LINES lines) contains YouTube/thumbnail/rendition code that this
script's engine does not include. Installing it would REMOVE those features.
Nothing has been changed. Send me the file: $BK/origin_sync.py
(To override anyway: FORCE=1 bash consolidate_febvault.sh)"
fi
git checkout -f -B main origin/main >/dev/null 2>&1
git branch --set-upstream-to=origin/main main >/dev/null 2>&1 || true
ok "main == origin/main ($(git rev-parse --short HEAD)), engine/sync.py was $OLD_LINES lines"

LIB="data/library.json"
BEFORE_SHA="$(sha256sum "$LIB" | cut -d' ' -f1)"
BEFORE_N="$(python3 -c "import json;print(len(json.load(open('$LIB'))['videos']))")"
ok "library: $BEFORE_N videos, sha256 ${BEFORE_SHA:0:12}..."

# ---------------------------------------------------------------- 4. install files
say "4/7  Installing unified engine"
mkdir -p engine .github/workflows data

# ------------------------------- engine/sync.py
cat > engine/sync.py <<'PYEOF'
#!/usr/bin/env python3
"""FebVault: mirror one or more Febspot channels into GitHub release assets and publish
data/library.json.  Channels are listed in channels.txt (one URL per line).

When the same episode exists on several accounts, the best copy is kept
(complete duration first, then resolution, then bitrate) and an
account/quality report is written to data/quality_report.md and .json."""
import argparse, datetime as dt, hashlib, html as htmlmod, json, os, re, shutil, subprocess, sys, time, traceback
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
import yt_dlp
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent.parent
MANIFEST = ROOT / "data" / "library.json"
REPORT_JSON = ROOT / "data" / "quality_report.json"
REPORT_MD = ROOT / "data" / "quality_report.md"
CHANNELS_FILE = ROOT / "channels.txt"
WORK = Path(os.environ.get("RUNNER_TEMP", "/tmp")) / "febvault"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HEADERS = {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"}

CHANNELS = []
KEYWORDS = [k.strip().casefold() for k in os.environ.get("TITLE_KEYWORDS", "").split(",") if k.strip()]
SINCE = os.environ.get("SINCE_DATE", "").strip()
VIDEO_RE = re.compile(os.environ.get("VIDEO_URL_REGEX") or
                      r"febspot\.com/(?:video|videos|watch|v)/[^/?#\s\"'<>]+", re.I)
BUDGET = float(os.environ.get("TIME_BUDGET_MIN") or 290) * 60
REPO = os.environ.get("GITHUB_REPOSITORY", "")
RETRY_FAILED = os.environ.get("RETRY_FAILED") == "1"
DUR_TOL = float(os.environ.get("DURATION_TOLERANCE") or 0.05)   # 5 % length difference = "different cut"
PART_LIMIT = 1_900_000_000      # GitHub release assets must stay under 2 GiB
MAX_ASSETS = 900                # GitHub allows 1000 assets per release
MAX_TRIES = 3
T0 = time.monotonic()
NEXT_WORDS = {"next", "next »", "next ›", "»", "›", ">", "more", "load more", "show more"}


def log(m):
    print(m, flush=True)


def sh(cmd, **kw):
    r = subprocess.run(cmd, text=True, capture_output=True, **kw)
    if r.returncode:
        raise RuntimeError(f"{cmd[0]} failed: {(r.stderr or r.stdout).strip()[-600:]}")
    return r.stdout


def now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


# ------------------------------------------------------------------ channels
def account_of(url):
    p = urlparse(url)
    seg = [s for s in p.path.split("/") if s]
    return (seg[-1] if seg else p.netloc).lower()


def load_channels():
    raw = []
    if CHANNELS_FILE.exists():
        for line in CHANNELS_FILE.read_text(encoding="utf-8").splitlines():
            line = line.split("#", 1)[0].strip()
            if line:
                raw.append(line)
    for var in ("CHANNEL_URLS", "CHANNEL_URL"):        # optional extras from repo variables
        for part in re.split(r"[,\s]+", os.environ.get(var, "")):
            if part.strip():
                raw.append(part.strip())
    out, seen = [], set()
    for u in raw:
        if not u.startswith("http"):
            u = "https://" + u.lstrip("/")
        key = u.rstrip("/").lower()
        if key not in seen:
            seen.add(key)
            out.append(u)
    return out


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
    if pages == 1:      # no pagination links found: probe ?page=N
        for n in range(2, 300):
            u = channel + ("&" if "?" in channel else "?") + f"page={n}"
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


# ------------------------------------------------------------------ episode identity + quality
SEASON_RE = re.compile(r"\bseason\s*0*(\d+)", re.I)
EP_RE = re.compile(r"\b(?:episode|ep)\b\.?\s*0*(\d+)", re.I)


def episode_key(title):
    """'Bachelor Point | Season 05 | ... | Episode 138 | ...' -> 'bachelor point|s5|e138'."""
    t = title or ""
    e = EP_RE.search(t)
    if not e:
        return None
    s = SEASON_RE.search(t)
    series = re.sub(r"[^a-z0-9]+", " ", re.split(r"\s*[|｜]\s*", t)[0].lower()).strip()
    if not series or EP_RE.search(series):
        return None
    return f"{series}|s{int(s.group(1)) if s else 0}|e{int(e.group(1))}"


def qv(v):
    """Quality of a library entry."""
    d = v.get("duration") or 0
    b = v.get("bitrate") or (int((v.get("size") or 0) * 8 / d) if d else 0)
    return {"height": int(v.get("height") or 0), "duration": d, "bitrate": b}


def compatible(a, b):
    """Guard against treating a short clip / trailer as a copy of the full episode."""
    if not a["duration"] or not b["duration"]:
        return True
    return min(a["duration"], b["duration"]) / max(a["duration"], b["duration"]) >= 0.5


def better(new, old):
    """True only if `new` is clearly better than `old`: complete length, then resolution, then bitrate."""
    nd, od = new["duration"], old["duration"]
    if nd and od:
        if nd > od * (1 + DUR_TOL):
            return True            # the other copy is cut short
        if nd < od * (1 - DUR_TOL):
            return False
    if not new["height"] or not old["height"]:
        return False
    if new["height"] != old["height"]:
        return new["height"] > old["height"]
    if new["bitrate"] and old["bitrate"]:
        return new["bitrate"] > old["bitrate"] * 1.15
    return False


def remote_quality(c):
    """Ask yt-dlp for height/duration/bitrate WITHOUT downloading."""
    for src in [c["source"]] + c["media"][:3]:
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True,
                                   "skip_download": True,
                                   "http_headers": {**HEADERS, "Referer": c["source"]}}) as y:
                inf = y.extract_info(src, download=False)
            if inf and inf.get("entries"):
                inf = next(iter(inf["entries"]))
            fm = inf.get("formats") or [inf]
            h = max((int(f.get("height") or 0) for f in fm), default=0)
            tbr = max((float(f.get("tbr") or 0) for f in fm), default=0.0)
            return {"height": h, "duration": round(float(inf.get("duration") or 0)),
                    "bitrate": int(tbr * 1000)}
        except Exception:
            continue
    return {"height": 0, "duration": 0, "bitrate": 0}


def mark_dup(m, c, of, reason):
    m["duplicates"][c["id"]] = {"of": of, "title": c["title"], "source": c["source"],
                                "account": c.get("account"), "quality": c.get("q"),
                                "reason": reason, "at": now_iso()}


def select(m, cands):
    """Drop candidates that are worse copies of an episode we already have (or of a better candidate)."""
    ex = {}
    for v in m["videos"]:
        k = v.get("episode") or episode_key(v.get("title", ""))
        if k:
            ex.setdefault(k, []).append(v)
    groups = {}
    for c in cands:
        c["episode"] = episode_key(c["title"])
        groups.setdefault(c["episode"] or "solo:" + c["id"], []).append(c)
    need = [c for k, g in groups.items()
            if not k.startswith("solo:") and (len(g) > 1 or k in ex)
            for c in g if "q" not in c]
    if need:
        log(f"Comparing quality of {len(need)} possible duplicate copy(ies)")
        with ThreadPoolExecutor(4) as e:
            for c, q in zip(need, e.map(remote_quality, need)):
                c["q"] = q
    keep = []
    for k, g in groups.items():
        if k.startswith("solo:") or (len(g) == 1 and k not in ex):
            keep.extend(g)
            continue
        base = None
        for v in ex.get(k, []):
            if base is None or better(qv(v), qv(base)):
                base = v
        clusters = []
        for c in g:
            for cl in clusters:
                if compatible(c["q"], cl[0]["q"]):
                    cl.append(c)
                    break
            else:
                clusters.append([c])
        for cl in clusters:
            ref = base if base is not None and compatible(cl[0]["q"], qv(base)) else None
            best = None
            for c in cl:
                cur = best["q"] if best else (qv(ref) if ref else None)
                if cur is None or better(c["q"], cur):
                    best = c
            losers = [c for c in cl if c is not best]
            if best is None:
                for c in losers:
                    mark_dup(m, c, ref["id"], "existing copy is at least as good")
                    log(f"  duplicate of {ref['id']} (kept existing): {c['title'][:70]}")
                continue
            best["alternates"] = losers
            if ref is not None:
                best["replaces"] = [ref["id"]]
                log(f"  better copy found for {ref['id']}: {best['title'][:70]}")
            keep.append(best)
    return keep


def supersede(m, old_id, new):
    old = next((v for v in m["videos"] if v["id"] == old_id), None)
    if old:
        m["videos"].remove(old)
        m["superseded"][old_id] = {**old, "replaced_by": new["id"], "at": now_iso()}   # release assets are kept


# ------------------------------------------------------------------ manifest + git
def load():
    if MANIFEST.exists():
        try:
            m = json.loads(MANIFEST.read_text(encoding="utf-8"))
        except ValueError as e:
            sys.exit(f"data/library.json is not valid JSON ({e}). Stopping so it is NOT replaced by an empty library.")
    else:
        m = {}
    m.setdefault("version", 1)
    for k, d in (("videos", []), ("skipped", {}), ("failed", {}), ("duplicates", {}), ("superseded", {})):
        m.setdefault(k, d)
    return m


def migrate(m):
    """Backfill new fields on old entries without touching ids, parts or any site-facing field."""
    legacy = account_of(m["channel"]) if m.get("channel") else "unknown"
    for v in m["videos"]:
        v.setdefault("account", legacy)
        v.setdefault("episode", episode_key(v.get("title", "")))
        if v.get("duration") and v.get("size") and not v.get("bitrate"):
            v["bitrate"] = int(v["size"] * 8 / v["duration"])


def save(m):
    m["videos"].sort(key=lambda v: (v.get("date") or "", v["id"]), reverse=True)
    m["channels"] = CHANNELS or m.get("channels", [])
    if m["channels"]:
        m["channel"] = m["channels"][0]
    m["updated"] = now_iso()
    MANIFEST.parent.mkdir(parents=True, exist_ok=True)
    tmp = MANIFEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(m, indent=1, ensure_ascii=False), encoding="utf-8")
    tmp.replace(MANIFEST)
    try:
        write_reports(m)
    except Exception as e:
        log(f"(quality report skipped: {e})")


def kbps(q):
    return round((q or {}).get("bitrate", 0) / 1000)


def write_reports(m):
    vids = m["videos"]
    accts = {}
    for v in vids:
        a = accts.setdefault(v.get("account", "unknown"), {"videos": 0, "hours": 0.0, "gigabytes": 0.0, "heights": {}})
        a["videos"] += 1
        a["hours"] += (v.get("duration") or 0) / 3600
        a["gigabytes"] += (v.get("size") or 0) / 1e9
        h = str(v.get("height") or 0)
        a["heights"][h] = a["heights"].get(h, 0) + 1
    for a in accts.values():
        a["hours"], a["gigabytes"] = round(a["hours"], 1), round(a["gigabytes"], 2)
    by_id = {v["id"]: v for v in vids}
    alts = {}
    for did, d in m["duplicates"].items():
        alts.setdefault(d.get("of"), []).append({"id": did, **d})
    kept = []
    for of, lst in alts.items():
        v = by_id.get(of)
        if not v:
            continue
        kept.append({"episode": v.get("episode"), "title": v["title"], "account": v.get("account"),
                     "height": v.get("height"), "duration": v.get("duration"),
                     "bitrate_kbps": kbps(qv(v)),
                     "alternatives": [{"account": a.get("account"), "source": a.get("source"),
                                       "height": (a.get("quality") or {}).get("height"),
                                       "duration": (a.get("quality") or {}).get("duration"),
                                       "bitrate_kbps": kbps(a.get("quality")), "reason": a.get("reason")}
                                      for a in lst]})
    rep = {"generated": now_iso(), "channels": m.get("channels", []),
           "totals": {"videos": len(vids), "skipped": len(m["skipped"]), "failed": len(m["failed"]),
                      "duplicates_not_stored": len(m["duplicates"]), "superseded": len(m["superseded"])},
           "accounts": accts, "episodes_with_alternatives": kept,
           "superseded": [{"id": i, "title": s.get("title"), "replaced_by": s.get("replaced_by"),
                           "old_height": s.get("height")} for i, s in m["superseded"].items()],
           "failed": [{"id": i, **f} for i, f in m["failed"].items()]}
    REPORT_JSON.write_text(json.dumps(rep, indent=1, ensure_ascii=False), encoding="utf-8")

    L = [f"# FebVault quality report", f"_Generated {rep['generated']}_", "",
         f"**{len(vids)} videos** · {len(m['skipped'])} skipped · {len(m['failed'])} failed · "
         f"{len(m['duplicates'])} duplicate copies not stored · {len(m['superseded'])} upgraded to a better copy", "",
         "## Accounts", "", "| Account | Videos | Hours | GB | Resolutions |", "|---|---|---|---|---|"]
    for name, a in sorted(accts.items()):
        res = ", ".join(f"{h}p×{n}" for h, n in sorted(a["heights"].items(), key=lambda x: -int(x[0])))
        L.append(f"| {name} | {a['videos']} | {a['hours']} | {a['gigabytes']} | {res} |")
    if kept:
        L += ["", "## Episodes available on more than one account", "",
              "| Episode | Kept (account, p, kbps) | Other copies |", "|---|---|---|"]
        for k in kept[:200]:
            others = "; ".join(f"{a['account']} {a['height'] or '?'}p {a['bitrate_kbps']}kbps" for a in k["alternatives"])
            L.append(f"| {k['episode']} | {k['account']}, {k['height']}p, {k['bitrate_kbps']}kbps | {others} |")
    if rep["superseded"]:
        L += ["", "## Upgraded to a better copy", ""]
        L += [f"- {s['title']} ({s['old_height']}p) → replaced by `{s['replaced_by']}`" for s in rep["superseded"][:200]]
    if rep["failed"]:
        L += ["", "## Failed", ""]
        L += [f"- {f.get('title') or f['id']}: {f.get('error', '')} (tries: {f.get('count')})" for f in rep["failed"][:100]]
    REPORT_MD.write_text("\n".join(L) + "\n", encoding="utf-8")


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
            opts = {"format": "bv*+ba/b", "format_sort": ["res", "fps", "br"],
                    "merge_output_format": "mkv", "outtmpl": str(d / "src.%(ext)s"),
                    "http_headers": {**HEADERS, "Referer": c["source"]}, "noplaylist": True,
                    "retries": 10, "fragment_retries": 10, "concurrent_fragment_downloads": 4,
                    "quiet": True, "no_warnings": True}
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
        title = (c["title"] or info.get("title") or c["id"]).strip()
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
        total = sum(p["size"] for p in parts)
        dur = round(meta["duration"])
        return {"id": c["id"], "title": title, "date": date, "source": c["source"],
                "duration": dur, "height": meta["height"], "size": total,
                "account": c.get("account", "unknown"), "episode": c.get("episode") or episode_key(title),
                "bitrate": int(total * 8 / dur) if dur else 0, "parts": parts}
    finally:
        shutil.rmtree(d, ignore_errors=True)


# ------------------------------------------------------------------ main flow
def gather(item):
    url, list_title, acct = item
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
    return ("ok", {"id": vid(url), "title": title, "source": url, "date": info["date"],
                   "media": info["media"], "account": acct})


def doctor(channel):
    log(f"\n=== Channel: {channel}")
    try:
        r = requests.get(channel, headers=HEADERS, timeout=30)
        log(f"Channel page: HTTP {r.status_code}, {len(r.text)} bytes")
    except Exception as e:
        log(f"Channel page failed: {e}")
        return
    links = crawl(channel)
    log(f"Video links found: {len(links)}")
    for u, t in list(links.items())[:10]:
        log(f"  {u} | {t[:60]}")
    if not links:
        soup = BeautifulSoup(r.text, "html.parser")
        log("No links matched VIDEO_URL_REGEX. Links actually on the page:")
        for a in soup.find_all("a", href=True)[:40]:
            log(f"  {urljoin(channel, a['href'])}")
        return
    first = next(iter(links))
    info = page_info(first)
    if not info:
        log(f"Could not fetch {first}")
        return
    log(f"First video: {first}\n  title={info['title']!r} date={info['date']} episode={episode_key(info['title'])}")
    log(f"  <video> tags={info['html'].count('<video')} iframes={info['html'].count('<iframe')} "
        f"m3u8 mentions={info['html'].lower().count('.m3u8')}")
    log(f"  media URLs: {info['media'][:5]}")
    for src in [first] + info["media"][:3]:
        try:
            with yt_dlp.YoutubeDL({"quiet": True, "no_warnings": True, "noplaylist": True,
                                   "http_headers": {**HEADERS, "Referer": first}}) as y:
                inf = y.extract_info(src, download=False)
            log(f"  yt-dlp OK via {src[:90]}")
            for f in inf.get("formats", [])[:20]:
                log(f"    {f.get('format_id')} {f.get('height')}p v={f.get('vcodec')} a={f.get('acodec')} {f.get('protocol')}")
            return
        except Exception as e:
            log(f"  yt-dlp failed via {src[:90]}: {str(e)[:200]}")


def main():
    global CHANNELS
    ap = argparse.ArgumentParser()
    ap.add_argument("--doctor", action="store_true")
    args = ap.parse_args()
    CHANNELS = load_channels()
    if not CHANNELS:
        sys.exit("No channels configured. Add Febspot channel URLs (one per line) to channels.txt")
    log(f"{len(CHANNELS)} channel(s): " + ", ".join(account_of(c) for c in CHANNELS))
    if args.doctor:
        for ch in CHANNELS:
            doctor(ch)
        return
    m = load()
    migrate(m)
    if RETRY_FAILED:
        m["failed"] = {}

    links = {}                                   # url -> (title, account)
    for ch in CHANNELS:
        found = crawl(ch)
        acct = account_of(ch)
        log(f"{acct}: {len(found)} video link(s)")
        if not found:
            log(f"  WARNING: no videos found for {ch} - check the URL (run the workflow with 'doctor')")
        for u, t in found.items():
            if u not in links:
                links[u] = (t, acct)
    if not links:
        log("No video links found on any channel. Diagnostics:")
        for ch in CHANNELS:
            doctor(ch)
        sys.exit(1)

    done = {v["id"] for v in m["videos"]}
    todo = []
    for url, (t, acct) in links.items():
        i = vid(url)
        if i in done or i in m["skipped"] or i in m["duplicates"] or i in m["superseded"]:
            continue
        f = m["failed"].get(i)
        if f and f["count"] >= MAX_TRIES:
            continue
        todo.append((url, t, acct))
    log(f"{len(todo)} video(s) to look at")
    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(gather, todo))
    cands = []
    for r in results:
        if r[0] == "skip":
            m["skipped"][r[1]] = r[2]
        elif r[0] == "ok":
            cands.append(r[1])
    cands = select(m, cands)                      # best-copy selection BEFORE anything is downloaded
    cands.sort(key=lambda c: c["date"] or "", reverse=True)     # newest first
    log(f"{len(cands)} to download")

    rels, processed, failed = Releases(), 0, 0
    WORK.mkdir(parents=True, exist_ok=True)
    for idx, c in enumerate(cands, 1):
        if time.monotonic() - T0 > BUDGET:
            log("Time budget reached; the rest continues in the next run")
            break
        log(f"[{idx}/{len(cands)}] {c['date']} [{c['account']}] {c['title']}")
        try:
            v = process(c, rels)
            for old_id in c.get("replaces", []):
                supersede(m, old_id, v)
            m["videos"].append(v)
            for a in c.get("alternates", []):
                mark_dup(m, a, v["id"], "lower-quality copy of the same episode")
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
PYEOF
ok "engine/sync.py"

# ------------------------------- engine/selftest.py
cat > engine/selftest.py <<'PYEOF'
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


q = lambda h, d, b: {"height": h, "duration": d, "bitrate": b}
T1 = "Bachelor Point | Season 05 | Chapters 17 Last | Episode 138 | King Shahapur Tv | Like Common | Share"
T2 = "Bachelor Point | Season 05 | Chapters 16 | Episode 138 | King Shahapur Tv Natok"
T3 = "Bachelor Point | Season 05 | Chapters 16 | Episode 200 | King Shahapur Tv Natok"

# --- episode identification
check("episode key", sync.episode_key(T1) == "bachelor point|s5|e138")
check("same episode, different wording -> same key", sync.episode_key(T1) == sync.episode_key(T2))
check("different episode -> different key", sync.episode_key(T1) != sync.episode_key(T3))
check("no episode -> None", sync.episode_key("Random clip") is None)
check("'step 5' is not an episode", sync.episode_key("Next step 5 | Season 1") is None)

# --- quality comparison
check("1080p beats 432p", sync.better(q(1080, 1200, 2_000_000), q(432, 1200, 800_000)))
check("432p does not beat 1080p", not sync.better(q(432, 1200, 800_000), q(1080, 1200, 2_000_000)))
check("cut-short copy never wins", not sync.better(q(1080, 900, 2_000_000), q(432, 1200, 800_000)))
check("complete copy beats cut-short copy", sync.better(q(360, 1300, 500_000), q(1080, 1200, 2_000_000)))
check("tiny bitrate gain is ignored", not sync.better(q(1080, 1200, 2_100_000), q(1080, 1200, 2_000_000)))
check("big bitrate gain wins at same height", sync.better(q(1080, 1200, 2_600_000), q(1080, 1200, 2_000_000)))
check("unknown quality never wins", not sync.better(q(0, 0, 0), q(432, 1200, 800_000)))


# --- best-copy selection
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

# --- channels.txt parsing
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

# --- library integrity
lib = Path(__file__).resolve().parent.parent / "data" / "library.json"
data = json.loads(lib.read_text(encoding="utf-8"))
ids = [v["id"] for v in data["videos"]]
check("library.json: ids unique", len(ids) == len(set(ids)))
check("library.json: every video has title + part url",
      all(v.get("title") and v.get("parts") and v["parts"][0].get("url") for v in data["videos"]))
need = int(os.environ.get("EXPECT_MIN_VIDEOS") or 0)
check(f"library.json: at least {need} videos preserved", len(ids) >= need)

# --- workflow validity
try:
    import yaml
    wf = yaml.safe_load((Path(__file__).resolve().parent.parent / ".github/workflows/sync.yml").read_text())
    check("workflow: parses, has sync + deploy jobs", {"sync", "deploy"} <= set(wf["jobs"]))
except ImportError:
    print("SKIP  workflow YAML check (PyYAML not installed)")

print(f"\n{'ALL TESTS PASSED' if not fails else str(len(fails)) + ' TEST(S) FAILED'}")
sys.exit(1 if fails else 0)
PYEOF
ok "engine/selftest.py"

# ------------------------------- workflow
cat > .github/workflows/sync.yml <<'YMLEOF'
name: Sync videos
on:
  schedule:
    - cron: "23 9 * * *"
  push:
    branches: [main]
    paths: ["channels.txt"]          # edit channels.txt -> sync starts automatically
  workflow_dispatch:
    inputs:
      doctor:
        description: Only print diagnostics (no downloads)
        type: boolean
        default: false
      retry_failed:
        description: Retry videos that failed 3 times
        type: boolean
        default: false
permissions:
  contents: write
  actions: write
  pages: write
  id-token: write
concurrency:
  group: febvault-sync
  cancel-in-progress: false
jobs:
  sync:
    runs-on: ubuntu-latest
    timeout-minutes: 355
    env:
      GH_TOKEN: ${{ github.token }}
      CHANNEL_URL: ${{ vars.CHANNEL_URL }}
      CHANNEL_URLS: ${{ vars.CHANNEL_URLS }}
      TITLE_KEYWORDS: ${{ vars.TITLE_KEYWORDS }}
      SINCE_DATE: ${{ vars.SINCE_DATE }}
      VIDEO_URL_REGEX: ${{ vars.VIDEO_URL_REGEX }}
      TIME_BUDGET_MIN: ${{ vars.TIME_BUDGET_MIN }}
      DURATION_TOLERANCE: ${{ vars.DURATION_TOLERANCE }}
      RETRY_FAILED: ${{ inputs.retry_failed && '1' || '0' }}
    steps:
      - uses: actions/checkout@v4
      - uses: actions/setup-python@v5
        with:
          python-version: "3.12"
      - name: Tools
        run: |
          if ! ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libx264; then
            sudo apt-get update -qq && sudo apt-get install -y -qq ffmpeg
          fi
          pip install -q -U yt-dlp requests beautifulsoup4
      - name: Keep the schedule enabled
        continue-on-error: true
        run: gh api -X PUT "repos/$GITHUB_REPOSITORY/actions/workflows/sync.yml/enable"
      - name: Git identity
        run: |
          git config user.name "febvault[bot]"
          git config user.email "febvault@users.noreply.github.com"
      - name: Sync
        id: sync
        run: python engine/sync.py ${{ inputs.doctor && '--doctor' || '' }}
      - name: Continue backfill in a new run
        if: ${{ steps.sync.outcome == 'success' && steps.sync.outputs.remaining != '' && steps.sync.outputs.remaining != '0' && steps.sync.outputs.processed != '0' }}
        run: gh workflow run sync.yml
  deploy:
    needs: sync
    if: ${{ always() && needs.sync.result != 'skipped' }}
    runs-on: ubuntu-latest
    environment:
      name: github-pages
      url: ${{ steps.dep.outputs.page_url }}
    steps:
      - uses: actions/checkout@v4
        with:
          ref: main
      - run: |
          mkdir _site
          cp site/* _site/
          cp data/library.json _site/library.json
          cp data/quality_report.md data/quality_report.json _site/ 2>/dev/null || true
      - uses: actions/configure-pages@v5
      - uses: actions/upload-pages-artifact@v3
        with:
          path: _site
      - id: dep
        uses: actions/deploy-pages@v4
YMLEOF
ok ".github/workflows/sync.yml"

# ------------------------------- channels.txt (never overwrite an existing one)
if [ ! -f channels.txt ]; then
  cat > channels.txt <<'CHEOF'
# ============================================================================
#  FebVault channels  -  ONE Febspot channel URL per line.
#  - Lines starting with # are ignored.  Blank lines are ignored.
#  - Edit this file right on GitHub (pencil icon -> Commit). The sync starts
#    automatically after you save a change.
#  - Order matters only as a tie-breaker: if two accounts have an identical
#    copy of an episode, the one listed first wins.
#  - To stop syncing an account, delete its line (videos already saved stay).
# ============================================================================
https://www.febspot.com/md-shaifuddin/
https://www.febspot.com/shakil23/
https://www.febspot.com/9bce8daa6444c292bf733a8dc76968b5/
CHEOF
  ok "channels.txt created"
else
  ok "channels.txt already exists - kept as is"
fi

# channels passed on the command line get appended (if not already present)
for u in "${CHANNEL_ARGS[@]:-}"; do
  [ -z "$u" ] && continue
  case "$u" in http*) ;; *) u="https://${u#/}" ;; esac
  norm="$(printf '%s' "${u%/}" | tr 'A-Z' 'a-z')"
  if ! sed 's/#.*//' channels.txt | tr -d ' \r' | sed 's:/$::' | tr 'A-Z' 'a-z' | grep -qxF "$norm"; then
    printf '%s\n' "$u" >> channels.txt
    ok "added channel: $u"
  fi
done

# ---------------------------------------------------------------- 5. tests
say "5/7  Installing Python packages and running tests"
python3 -m pip install -q requests beautifulsoup4 yt-dlp pyyaml 2>/dev/null \
  || python3 -m pip install -q --user requests beautifulsoup4 yt-dlp pyyaml 2>/dev/null \
  || python3 -m pip install -q --break-system-packages requests beautifulsoup4 yt-dlp pyyaml \
  || die "could not install Python packages"
python3 -m py_compile engine/sync.py engine/selftest.py && ok "python syntax"
python3 - <<'JSEOF' || die "data/library.json is not valid JSON"
import json; json.load(open("data/library.json", encoding="utf-8"))
JSEOF
ok "library.json is valid JSON"
EXPECT_MIN_VIDEOS="$BEFORE_N" python3 engine/selftest.py || die "self-test failed - nothing was committed. Your backup is in $BK"

# ---------------------------------------------------------------- 6. verify nothing destructive happened
say "6/7  Verifying the library was not touched"
AFTER_SHA="$(sha256sum "$LIB" | cut -d' ' -f1)"
[ "$BEFORE_SHA" = "$AFTER_SHA" ] || die "library.json changed unexpectedly. Backup: $BK"
ok "data/library.json identical ($BEFORE_N videos)"

# ---------------------------------------------------------------- 7. commit + push
say "7/7  Committing and pushing (normal push, no force)"
git config user.name  >/dev/null 2>&1 || git config user.name  "febvault"
git config user.email >/dev/null 2>&1 || git config user.email "febvault@users.noreply.github.com"
git add engine/sync.py engine/selftest.py .github/workflows/sync.yml channels.txt
if git diff --cached --quiet; then
  ok "nothing new to commit - already consolidated"
else
  git commit -q -m "Consolidate engine: multi-channel (channels.txt), best-copy selection, quality report [skip ci]"
  ok "committed $(git rev-parse --short HEAD)"
fi

PUSHED=0
for i in 1 2 3; do
  if OUT="$(git push origin main 2>&1)"; then PUSHED=1; break; fi
  echo "$OUT"
  if printf '%s' "$OUT" | grep -qi 'workflow'; then break; fi
  git pull --rebase origin main >/dev/null 2>&1 || { git rebase --abort >/dev/null 2>&1 || true; break; }
done

if [ "$PUSHED" = 1 ]; then
  ok "pushed to origin/main"
else
  printf '\n\033[1;33mThe commit is safe locally but the push was refused.\033[0m\n'
  printf 'If the message mentions "workflow" scope, run:\n  gh auth refresh -h github.com -s workflow\n  git push origin main\n'
  printf 'Otherwise: git pull --rebase origin main && git push origin main\n'
fi

cat <<EOF

================================================================
 DONE
================================================================
 Videos preserved : $BEFORE_N   (library.json byte-identical)
 Backup           : $BK
 Backup branch    : backup/pre-consolidation-$TS

 NEXT STEPS
 1. GitHub -> Actions -> "Sync videos" -> Run workflow -> tick "doctor".
    It tests every channel in channels.txt without downloading anything.
 2. Run it again with doctor unticked for the real sync.
 3. To add/remove channels: edit channels.txt (GitHub web UI is fine).
    Saving it starts a sync automatically.
 4. Quality report: data/quality_report.md (also published next to your site).
 5. ONE codespace is enough now: GitHub is the single source of truth.
    In the other codespace run:   git fetch origin && git reset --hard origin/main
    (or just delete it from github.com/codespaces).
================================================================
EOF