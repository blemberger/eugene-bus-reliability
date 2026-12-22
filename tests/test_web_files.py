"""The site's files for the web server to hand out (eugene_bus_reliability/web_files.py)."""

from __future__ import annotations

import gzip
import os
import time
from pathlib import Path

from eugene_bus_reliability import web_files


def _static(tmp_path: Path) -> Path:
    static = tmp_path / "streamlit" / "static"
    (static / "static" / "js").mkdir(parents=True)
    (static / "static" / "media").mkdir()
    (static / "index.html").write_text("<html>page one</html>")
    (static / "static" / "js" / "index.abc123.js").write_text("console.log('x');\n" * 200)
    (static / "static" / "js" / "tiny.def456.js").write_text("1")
    (static / "static" / "media" / "font.ghi789.woff2").write_bytes(b"\x00" * 2000)
    return static


def test_pack_writes_a_compressed_copy_beside_each_script(tmp_path):
    static = _static(tmp_path)
    line = web_files.pack(static)
    script = static / "static" / "js" / "index.abc123.js"
    packed = script.with_name(script.name + ".gz")
    assert gzip.decompress(packed.read_bytes()) == script.read_bytes()
    assert packed.stat().st_size < script.stat().st_size
    # too small to be worth it, and already compressed: left as they are
    assert not (static / "static" / "js" / "tiny.def456.js.gz").exists()
    assert not (static / "static" / "media" / "font.ghi789.woff2.gz").exists()
    assert line.startswith("web files: 1 scripts and style sheets")


def test_publish_copies_everything_once_and_the_page_last(tmp_path):
    static, dest = _static(tmp_path), tmp_path / "web"
    web_files.pack(static)
    first = web_files.publish(static, dest)
    assert (dest / "index.html").read_text() == "<html>page one</html>"
    # the scripts, the font and the compressed copies (gzip, and zstd where Python has it)
    files = [f for f in (static / "static").rglob("*") if f.is_file()]
    assert {f.name for f in files} >= {
        "index.abc123.js",
        "index.abc123.js.gz",
        "tiny.def456.js",
        "font.ghi789.woff2",
    }
    for f in files:
        assert (dest / f.relative_to(static)).read_bytes() == f.read_bytes()
    assert f"({len(files)} copied, 0 old ones removed, page set)" in first
    again = web_files.publish(static, dest)
    assert "(0 copied, 0 old ones removed, page unchanged)" in again


def test_publish_after_an_update_keeps_recent_old_files_and_removes_ancient_ones(tmp_path):
    static, dest = _static(tmp_path), tmp_path / "web"
    web_files.publish(static, dest)
    # a newer Streamlit: the script has a new name, the page loads that one
    (static / "static" / "js" / "index.abc123.js").rename(static / "static" / "js" / "index.new.js")
    (static / "index.html").write_text("<html>page two</html>")
    ancient = dest / "static" / "js" / "long.gone.js"
    ancient.write_text("old")
    then = time.time() - 40 * 86400
    os.utime(ancient, (then, then))
    (dest / "static" / "js" / "half.js.part").write_text("an interrupted copy")
    line = web_files.publish(static, dest)
    assert (dest / "index.html").read_text() == "<html>page two</html>"
    assert (dest / "static" / "js" / "index.new.js").exists()
    assert (dest / "static" / "js" / "index.abc123.js").exists()  # for a tab opened before
    assert not ancient.exists()
    assert not (dest / "static" / "js" / "half.js.part").exists()
    assert "(1 copied, 2 old ones removed, page set)" in line


def test_a_changed_file_of_the_same_size_is_copied_again(tmp_path):
    static, dest = _static(tmp_path), tmp_path / "web"
    web_files.publish(static, dest)
    (static / "static" / "js" / "tiny.def456.js").write_text("2")
    assert "(1 copied" in web_files.publish(static, dest)
    assert (dest / "static" / "js" / "tiny.def456.js").read_text() == "2"


def test_an_outdated_page_is_gone_while_its_files_are_copied(tmp_path, monkeypatch):
    static, dest = _static(tmp_path), tmp_path / "web"
    web_files.publish(static, dest)
    (static / "index.html").write_text("<html>page two</html>")
    (static / "static" / "js" / "new.js").write_text("new")
    seen = []
    real = web_files._copy

    def watching(src, dst):
        seen.append((dst.name, (dest / "index.html").exists()))
        real(src, dst)

    monkeypatch.setattr(web_files, "_copy", watching)
    web_files.publish(static, dest)
    assert seen == [("new.js", False), ("index.html", False)]
