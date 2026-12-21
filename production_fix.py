
#!/usr/bin/env python3
"""
Bachelor / FEBVault production hardening installer.

Run:
    python production_fix.py

Creates timestamped backups before changing files.
Does not delete video assets or modify library entries.
"""

from pathlib import Path
from datetime import datetime, timezone
import re
import sys

ROOT = Path(__file__).resolve().parent

SYNC = ROOT / "engine" / "sync.py"
LAUNCHER = ROOT / "engine" / "febspot_only.py"
WORKFLOW = ROOT / ".github" / "workflows" / "sync.yml"

def fail(message):
    print(f"ERROR: {message}")
    sys.exit(1)

def backup(path):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    dest = path.with_name(path.name + f".backup_{stamp}")
    dest.write_bytes(path.read_bytes())
    print(f"Backup: {dest.relative_to(ROOT)}")

def replace_once(source, old, new, description):
    count = source.count(old)
    if count != 1:
        fail(
            f"Expected exactly one match for {description}; "
            f"found {count}. No safe automatic replacement."
        )
    return source.replace(old, new, 1)

def main():
    for path in (SYNC, LAUNCHER, WORKFLOW):
        if not path.is_file():
            fail(f"Missing required file: {path.relative_to(ROOT)}")

    sync = SYNC.read_text(encoding="utf-8")
    launcher = LAUNCHER.read_text(encoding="utf-8")
    workflow = WORKFLOW.read_text(encoding="utf-8")

    # ---------------------------------------------------------
    # 1. Production-mode source validation.
    # ---------------------------------------------------------

    sync = replace_once(
        sync,
        'CFG = load_cfg()\n',
        '''CFG = load_cfg()

# Production source policy.
FEBSPOT_ONLY = os.environ.get("FEBSPOT_ONLY", "1") == "1"

def valid_febspot_source(url):
    """Accept Febspot source pages only, never arbitrary website URLs."""
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        return (
            p.scheme == "https"
            and p.username is None
            and p.password is None
            and (host == "febspot.com" or host.endswith(".febspot.com"))
        )
    except (ValueError, TypeError):
        return False

if FEBSPOT_ONLY:
    # YouTube channel configuration must not enter the production queue.
    CFG["channels"] = []
    if CHANNEL and not valid_febspot_source(CHANNEL):
        raise SystemExit("Production safety: CHANNEL_URL must be an HTTPS Febspot URL.")
''',
        "production source policy",
    )

    # ---------------------------------------------------------
    # 2. Validate channel crawling.
    # ---------------------------------------------------------

    sync = replace_once(
        sync,
        'def crawl():\n    found, seen, todo = {}, set(), [CHANNEL]\n',
        '''def crawl():
    if not CHANNEL:
        return {}
    if FEBSPOT_ONLY and not valid_febspot_source(CHANNEL):
        raise RuntimeError("Blocked non-Febspot channel URL")

    found, seen, todo = {}, set(), [CHANNEL]
''',
        "channel crawl validation",
    )

    # ---------------------------------------------------------
    # 3. Validate discovered video pages.
    # ---------------------------------------------------------

    sync = replace_once(
        sync,
        'def page_info(url):\n    html = get(url)\n',
        '''def page_info(url):
    if FEBSPOT_ONLY and not valid_febspot_source(url):
        log(f"  blocked non-Febspot source: {url}")
        return None

    html = get(url)
''',
        "video page validation",
    )

    sync = replace_once(
        sync,
        'def gather(item):\n    url, list_title = item\n    info = page_info(url)\n',
        '''def gather(item):
    url, list_title = item

    if FEBSPOT_ONLY and not valid_febspot_source(url):
        log(f"  blocked non-Febspot candidate: {url}")
        return ("skip", vid(url), url)

    info = page_info(url)
''',
        "candidate validation",
    )

    # ---------------------------------------------------------
    # 4. Safe manifest loading.
    # Never silently replace an unreadable library with empty data.
    # ---------------------------------------------------------

    sync = replace_once(
        sync,
        '''def load():
    if MANIFEST.exists():
        try:
            return json.loads(MANIFEST.read_text())
        except ValueError:
            pass
    return {"version": 2, "videos": [], "skipped": {}, "failed": {}}
''',
        '''def load():
    if not MANIFEST.exists():
        return {"version": 2, "videos": [], "skipped": {}, "failed": {}}

    try:
        data = json.loads(MANIFEST.read_text(encoding="utf-8"))
    except (ValueError, OSError) as exc:
        raise RuntimeError(
            f"Library manifest is unreadable; refusing to reset it: {exc}"
        ) from exc

    if not isinstance(data, dict):
        raise RuntimeError("Invalid library manifest: expected JSON object")

    if not isinstance(data.get("videos"), list):
        raise RuntimeError("Invalid library manifest: videos must be a list")

    if not isinstance(data.get("skipped", {}), dict):
        raise RuntimeError("Invalid library manifest: skipped must be an object")

    if not isinstance(data.get("failed", {}), dict):
        raise RuntimeError("Invalid library manifest: failed must be an object")

    for video in data["videos"]:
        if not isinstance(video, dict):
            raise RuntimeError("Invalid library manifest: invalid video entry")
        for field in ("id", "title", "source", "parts"):
            if field not in video:
                raise RuntimeError(
                    f"Invalid library manifest: video missing {field}"
                )
        if not isinstance(video["parts"], list) or not video["parts"]:
            raise RuntimeError(
                f"Invalid library manifest: video {video['id']} has no parts"
            )

    return data
''',
        "safe manifest loading",
    )

    # ---------------------------------------------------------
    # 5. Atomic manifest writes with backup.
    # ---------------------------------------------------------

    sync = replace_once(
        sync,
        '''    tmp = MANIFEST.with_suffix(".tmp")
    tmp.write_text(json.dumps(m, indent=1, ensure_ascii=False))
    tmp.replace(MANIFEST)
''',
        '''    tmp = MANIFEST.with_suffix(".tmp")
    payload = json.dumps(m, indent=1, ensure_ascii=False) + "\\\\n"

    # Validate the serialized manifest before replacing the live copy.
    json.loads(payload)

    if MANIFEST.exists():
        backup_file = MANIFEST.with_suffix(".json.bak")
        backup_tmp = backup_file.with_suffix(".bak.tmp")
        shutil.copy2(MANIFEST, backup_tmp)
        backup_tmp.replace(backup_file)

    with open(tmp, "w", encoding="utf-8") as f:
        f.write(payload)
        f.flush()
        os.fsync(f.fileno())

    tmp.replace(MANIFEST)
''',
        "atomic manifest writes",
    )

    # ---------------------------------------------------------
    # 6. Git publication must not silently fail.
    # ---------------------------------------------------------

    sync = replace_once(
        sync,
        '''    log("WARNING: could not push the library file; it will be retried next commit")
''',
        '''    raise RuntimeError(
        "Git publication failed after three attempts; "
        "the workflow must report this run as failed."
    )
''',
        "Git push failure handling",
    )

    # ---------------------------------------------------------
    # 7. Prevent automatic YouTube configuration deletion.
    # ---------------------------------------------------------

    workflow = replace_once(
        workflow,
        '''      RETRY_FAILED: ${{ inputs.retry_failed && '1' || '0' }}
''',
        '''      RETRY_FAILED: ${{ inputs.retry_failed && '1' || '0' }}
      FEBSPOT_ONLY: "1"
''',
        "Febspot-only workflow environment",
    )

    workflow = replace_once(
        workflow,
        '''      - name: Remove YouTube links
        run: |
          sed -i -E '/youtube\\\\.com|youtu\\\\.be/Id' series.txt channels.txt || true

''',
        "",
        "remove destructive configuration editing",
    )

    workflow = replace_once(
        workflow,
        "          git push || true\n",
        "          git push\n",
        "make final Git push errors visible",
    )

    # ---------------------------------------------------------
    # 8. Replace the launcher with a simpler explicit policy.
    # ---------------------------------------------------------

    launcher = '''#!/usr/bin/env python3
"""Production Febspot-only launcher."""

import os
import runpy
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TARGET = Path(__file__).resolve().parent / "sync.py"

# Explicitly activate source validation in sync.py.
os.environ["FEBSPOT_ONLY"] = "1"

if not TARGET.is_file():
    raise SystemExit(f"Missing engine: {TARGET}")

sys.argv[0] = str(TARGET)
sys.path.insert(0, str(TARGET.parent))

runpy.run_path(str(TARGET), run_name="__main__")
'''

    # ---------------------------------------------------------
    # 9. Validate the resulting source before writing.
    # ---------------------------------------------------------

    compile(sync, str(SYNC), "exec")
    compile(launcher, str(LAUNCHER), "exec")

    if "FEBSPOT_ONLY: \"1\"" not in workflow:
        fail("Febspot-only workflow configuration missing")

    # ---------------------------------------------------------
    # 10. Save backups and install.
    # ---------------------------------------------------------

    for path in (SYNC, LAUNCHER, WORKFLOW):
        backup(path)

    SYNC.write_text(sync, encoding="utf-8")
    LAUNCHER.write_text(launcher, encoding="utf-8")
    WORKFLOW.write_text(workflow, encoding="utf-8")

    print()
    print("=" * 60)
    print("BACHELOR PRODUCTION HARDENING APPLIED")
    print("=" * 60)
    print("Febspot-only policy: ENABLED")
    print("YouTube import: DISABLED")
    print("Manifest corruption protection: ENABLED")
    print("Atomic manifest writes: ENABLED")
    print("Manifest backup: ENABLED")
    print("Git push failure detection: ENABLED")
    print("Destructive workflow editing: REMOVED")
    print()
    print("Next: run the validation commands before deployment.")

if __name__ == "__main__":
    main()
