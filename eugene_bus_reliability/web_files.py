"""The site's own files, where the web server can hand them out itself.

A browser that has never been here fetches about 125 of Streamlit's files (scripts, styles, a
font) before it can show a page, and the charts' script, the largest, after that. Streamlit
serves them from the same Python process that draws the pages, so while a page is being
drawn each file waits its turn: on the server the charts' script took 2 to 5 seconds to
arrive during a first visit, and half a second when nothing else was going on. Caddy can read
them straight from disk instead, already compressed, whatever the app is doing.

Two steps. `pack` runs once when the site's image is built (Dockerfile.app): beside every
script and style sheet it writes the same file compressed (zstd and gzip), smaller than
compressing on the way out and at no cost per visit. `publish` runs each time the site
starts (app/serve.py): it copies the files, and the page that loads them, to a folder Caddy
serves (Caddyfile, docker-compose.yml). A file Caddy doesn't find there it still asks the app
for, so a failed or unfinished copy costs speed, not the site.
"""

from __future__ import annotations

import filecmp
import gzip
import os
import sys
import time
from pathlib import Path

PACKED = (".js", ".css")  # text, and nearly all of the bytes; fonts and images are compressed
MIN_BYTES = 512  # Caddy doesn't compress anything smaller either
ZSTD_LEVEL = 19
# files of an earlier version of Streamlit stay this long after an update of the site, for a
# browser tab opened before it
KEEP_OLD_DAYS = 30
PAGE = "index.html"


def streamlit_static() -> Path:
    """The folder Streamlit serves its front end from (the app image has Streamlit; the
    collector's doesn't, and never calls this)."""
    import streamlit

    return Path(streamlit.__file__).parent / "static"


def _zstd(data: bytes) -> bytes | None:
    try:
        from compression import zstd  # Python 3.14, which the site's image runs
    except ImportError:
        return None
    return zstd.compress(data, level=ZSTD_LEVEL)


def pack(static: Path) -> str:
    """Write x.js.zst and x.js.gz beside every script and style sheet under static/static.
    Returns a line saying what was done."""
    t0 = time.monotonic()
    n = raw = zst = gz = 0
    for path in sorted((static / "static").rglob("*")):
        if path.suffix not in PACKED or not path.is_file() or path.stat().st_size < MIN_BYTES:
            continue
        data = path.read_bytes()
        n += 1
        raw += len(data)
        small = gzip.compress(data, compresslevel=9, mtime=0)
        path.with_name(path.name + ".gz").write_bytes(small)
        gz += len(small)
        smaller = _zstd(data)
        if smaller is not None:
            path.with_name(path.name + ".zst").write_bytes(smaller)
            zst += len(smaller)
    return (
        f"web files: {n} scripts and style sheets, {raw / 1e6:.1f} MB, compressed beforehand to "
        + (f"{zst / 1e6:.1f} MB (zstd) and " if zst else "")
        + f"{gz / 1e6:.1f} MB (gzip) in {time.monotonic() - t0:.0f} s"
    )


def _copy(src: Path, dst: Path) -> None:
    """Copy one file so that a reader sees the old one or the new one, never half of it."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp = dst.with_name(dst.name + ".part")
    tmp.write_bytes(src.read_bytes())
    os.replace(tmp, dst)


def publish(static: Path, dest: Path) -> str:
    """Copy Streamlit's files (static/static, with their compressed copies) and its page
    (index.html, as app/seo_index.py set it) to dest. Returns a line saying what was done.

    A file that is already there, byte for byte, is left alone: after the first time this
    copies nothing (Streamlit's files carry a fingerprint of their content in their name).
    The page goes last, and an outdated one is removed first, so Caddy never serves a page
    whose files are not all there (it asks the app instead)."""
    t0 = time.monotonic()
    page_src, page_dst = static / PAGE, dest / PAGE
    page_same = page_dst.exists() and filecmp.cmp(page_src, page_dst, shallow=False)
    if not page_same:
        page_dst.unlink(missing_ok=True)
    wanted: set[Path] = set()
    copied = 0
    for src in sorted((static / "static").rglob("*")):
        if not src.is_file():
            continue
        rel = src.relative_to(static)
        wanted.add(rel)
        dst = dest / rel
        if not (dst.exists() and filecmp.cmp(src, dst, shallow=False)):
            _copy(src, dst)
            copied += 1
    removed = 0
    too_old = time.time() - KEEP_OLD_DAYS * 86400
    for old in list((dest / "static").rglob("*")):
        if (
            old.is_file()
            and old.relative_to(dest) not in wanted
            and (old.suffix == ".part" or old.stat().st_mtime < too_old)
        ):
            old.unlink()
            removed += 1
    if not page_same:
        _copy(page_src, page_dst)
    return (
        f"web files: {len(wanted)} of the site's files in {dest} for the web server to hand out "
        f"({copied} copied, {removed} old ones removed, page {'unchanged' if page_same else 'set'}) "
        f"in {time.monotonic() - t0:.1f} s"
    )


if __name__ == "__main__":
    if sys.argv[1:] == ["pack"]:
        print(pack(streamlit_static()))
    elif len(sys.argv) == 3 and sys.argv[1] == "publish":
        print(publish(streamlit_static(), Path(sys.argv[2])))
    else:
        sys.exit("usage: python -m eugene_bus_reliability.web_files pack | publish FOLDER")
