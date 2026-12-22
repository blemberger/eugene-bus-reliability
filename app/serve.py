"""Starts the site: Streamlit, as `streamlit run app/streamlit_app.py` does, and beside it the
thread that keeps the main pages ready (ready.py). Before that it puts the site's own files
where the web server hands them out itself (WEB_FILES_DIR; eugene_bus_reliability/
web_files.py). It is the site container's command (Dockerfile.app), which passes the server's
options on (--server.port=8501 ...). `make app` on a laptop runs Streamlit alone."""

from __future__ import annotations

import os
import sys
import threading
import traceback
from pathlib import Path


def publish_web_files() -> None:
    """Copy Streamlit's files and page to the folder Caddy serves, when there is one. Whatever
    goes wrong, the site starts: Caddy asks the app for any file it doesn't find there."""
    dest = os.environ.get("WEB_FILES_DIR")
    if not dest:
        return
    try:
        from eugene_bus_reliability import web_files

        print(web_files.publish(web_files.streamlit_static(), Path(dest)), flush=True)
    except Exception as exc:  # noqa: BLE001
        print(
            f"WARNING web files: not copied to {dest} ({exc!r}); the app serves them itself, "
            "more slowly",
            flush=True,
        )


def port_in(args: list[str], default: int = 8501) -> int:
    """The port Streamlit is told to listen on (--server.port=8501, or the two as separate
    words)."""
    for i, arg in enumerate(args):
        if arg.startswith("--server.port="):
            return int(arg.split("=", 1)[1])
        if arg == "--server.port" and i + 1 < len(args):
            return int(args[i + 1])
    return default


if __name__ == "__main__":
    # Streamlit first, here: the thread below uses its modules too, and Python must not be
    # loading them in two threads at once.
    from streamlit.web.cli import main

    publish_web_files()
    options = sys.argv[1:]
    try:
        import ready

        threading.Thread(
            target=ready.keep_ready, args=(port_in(options),), name="keep-ready", daemon=True
        ).start()
    except Exception:  # noqa: BLE001 — the site starts whatever happens here
        traceback.print_exc()
    sys.argv = ["streamlit", "run", "app/streamlit_app.py", *options]
    sys.exit(main())
