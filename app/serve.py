"""Starts the site: Streamlit, as `streamlit run app/streamlit_app.py` does, and beside it the
thread that keeps the main pages ready (ready.py). It is the site container's command
(Dockerfile.app), which passes the server's options on (--server.port=8501 ...). `make app` on
a laptop runs Streamlit alone."""

from __future__ import annotations

import sys
import threading
import traceback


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
