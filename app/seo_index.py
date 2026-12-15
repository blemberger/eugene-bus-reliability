"""Prepare the one HTML page Streamlit serves for every address of the site. Streamlit fills
in each page's content with JavaScript after loading, so what is in the HTML itself is what a
crawler or a link preview reads, and what a visitor sees until the app has started.

What is set here:
- the site's title, description and icon;
- a loading shell: the site's header and empty cards, shown the moment the HTML arrives;
- early downloads of the code the pages need (the chart code, the largest file of the site at
  about 1.3 MB compressed, then the map and table code), which Streamlit would fetch only
  when a page first draws a chart, a map or a table.

Run once when the dashboard image is built (Dockerfile.app); safe to run again.
"""

from __future__ import annotations

import json
import re
import shutil
from html import escape
from pathlib import Path

import streamlit

APP_STATIC = Path(__file__).resolve().parent / "static"
MARK = "<!-- eugene-bus-watch -->"

TITLE = "Eugene Bus Watch: how reliable are Eugene's buses?"
DESCRIPTION = (
    "How late Lane Transit District buses really run in Eugene and Springfield, Oregon: every "
    "route and stop measured against the timetable, hour by hour, plus how far off LTD's "
    "real-time arrival predictions are. Independent; updated every 15 minutes."
)
HEAD = (
    f"<title>{escape(TITLE)}</title>\n"
    f'    <meta name="description" content="{escape(DESCRIPTION)}" />\n'
    f'    <meta property="og:title" content="{escape(TITLE)}" />\n'
    f'    <meta property="og:description" content="{escape(DESCRIPTION)}" />\n'
    '    <meta property="og:type" content="website" />\n'
    '    <meta property="og:site_name" content="Eugene Bus Watch" />'
)
ICON = '<link rel="icon" type="image/svg+xml" href="/favicon.svg" />'

# Streamlit's front end comes in pieces, each fetched the first time a page needs it.
# - SOON: what every report page needs: the chart code and the controls. Fetched once the
#   page's title is on screen. Earlier, the download (1.6 MB) shares the connection with the
#   files the title itself needs and holds it back by most of a second; later (Streamlit asks
#   only when the first chart is about to be drawn), the chart waits for it.
# - LATER: what the pages opened next need (the live map, the tables on a stop's and a
#   route's page), fetched a few seconds after, when the first page has been drawn.
SOON = ["PlotlyChart", "ButtonGroup", "Selectbox", "Metric", "PageLink"]
LATER = ["DeckGlJsonChart", "DataFrame", "TextInput", "Expander", "Button"]
LATER_FONTS = ["MaterialSymbols-Rounded"]  # the icons on the live map's controls
LATER_AFTER_MS = 4000

# The menu as Streamlit draws it (streamlit_app.py); plain links, so they work before the app
# has started and a crawler can follow them.
MENU = [
    ("/", "Overview"),
    ("/map", "Live map"),
    ("/stops", "Stops"),
    ("/routes", "Routes"),
    ("/accuracy", "Predictions"),
    ("/methods", "Data &amp; methods"),
]
# The page frame of static/site.css (header, column width, card), so nothing moves when the
# app takes over. Sizes in px: Streamlit sets the page's base font size (17 px,
# .streamlit/config.toml) only once it runs, so the rem sizes there are written out here.
SHELL_CSS = """
body{margin:0}
#ebw-shell{font-family:'Source Sans','Source Sans Pro',system-ui,sans-serif;color:#1b2533;
background:#f3f5f7;min-height:100vh}
#ebw-shell header{height:71px;box-sizing:border-box;background:#fff;border-bottom:1px solid #d6dbe1}
#ebw-shell header div{max-width:1218px;height:100%;margin:0 auto;padding:0 51px;display:flex;
align-items:center;overflow:hidden;white-space:nowrap}
#ebw-shell header svg{height:36px;width:auto;flex:none;margin-right:34px}
#ebw-shell nav a{font-size:18px;font-weight:500;color:#1b2533;text-decoration:none;
padding:5px 13px;margin-right:4px}
#ebw-shell main{max-width:1218px;margin:0 auto;padding:24px 51px}
#ebw-shell p{font-size:17px;color:#4a5565;margin:0 0 14px}
#ebw-shell p a{color:#1f5f9e}
#ebw-shell .c{background:#fff;border:1px solid #e1e5ea;border-radius:12px;margin-bottom:17px;
padding:20px 23px;box-sizing:border-box}
#ebw-shell .b{height:100%;border-radius:10px;background:linear-gradient(90deg,#eef1f4 25%,#f7f8fa 50%,
#eef1f4 75%);background-size:200% 100%;animation:ebw-shell 1.4s linear infinite}
@keyframes ebw-shell{0%{background-position:200% 0}100%{background-position:-200% 0}}
@media (max-width:760px){#ebw-shell nav{display:none}}
@media (max-width:640px){#ebw-shell main{padding:20px 10px}#ebw-shell header div{padding:0 16px}}
@media (prefers-reduced-motion:reduce){#ebw-shell .b{animation:none}}
"""
NOSCRIPT = (
    f"<noscript><h1>{escape(TITLE)}</h1><p>{escape(DESCRIPTION)}</p>"
    "<p>This site needs JavaScript. Plain report pages for every route and stop: "
    '<a href="/reports/">/reports/</a></p></noscript>'
)


def shell() -> str:
    """Shown the moment the HTML arrives, until Streamlit draws the page over it (React
    replaces whatever is inside the root element): the site's header and the outline of a page.
    Without it the window is blank for the seconds Streamlit takes to start, which speed tests
    report as "no first contentful paint"."""
    wordmark = (APP_STATIC / "wordmark.svg").read_text().strip()
    menu = "".join(f'<a href="{href}">{label}</a>' for href, label in MENU)
    cards = "".join(
        f'<div class="c" style="height:{h}px"><div class="b"></div></div>' for h in (420, 300)
    )
    return (
        f'<div id="root"><style>{SHELL_CSS}</style><div id="ebw-shell">'
        f"<header><div>{wordmark}<nav>{menu}</nav></div></header>"
        "<main><p>Loading the latest data&hellip; "
        # a plain link a crawler can follow to the report pages (static_site.py)
        '<a href="/reports/">Every route and stop on one page</a></p>'
        f"{cards}</main></div></div>"
    )


def chunk(js_dir: Path, name: str) -> Path | None:
    """The one file of Streamlit's front end called name.<hash>.js, if there is exactly one."""
    found = sorted(js_dir.glob(f"{name}.*.js"))
    return found[0] if len(found) == 1 else None


def with_imports(js_dir: Path, start: Path, skip: set[str]) -> list[str]:
    """`start` and every file it imports when it loads (not the ones it only fetches on
    demand), as file names; a browser asked to preload a file doesn't fetch these itself."""
    seen: list[str] = []
    todo = [start.name]
    while todo:
        name = todo.pop()
        if name in seen or name in skip:
            continue
        path = js_dir / name
        if not path.exists():
            continue
        seen.append(name)
        code = path.read_text(errors="replace")
        # static imports: `import{a as b}from"./x.js"` and `import"./x.js"`; a dynamic
        # `import("./x.js")` has a bracket and is left for when it is needed
        todo += re.findall(r'(?:from|import)\s*"\./([\w.\-~+@]+\.js)"', code)
    return seen


def preload_script(static: Path, html: str) -> str:
    """A script for the page's head that fetches the SOON and LATER files (above)."""
    js_dir = static / "static" / "js"
    already = set(re.findall(r'href="\./static/js/([^"]+)"', html))

    def files(names: list[str], skip: set[str]) -> list[str]:
        out: list[str] = []
        for name in names:
            start = chunk(js_dir, name)
            if start is not None:
                out += [f for f in with_imports(js_dir, start, skip) if f not in out]
        return out

    soon = files(SOON, already)
    later = files(LATER, already | set(soon))
    fonts = [
        f.name
        for name in LATER_FONTS
        for f in sorted((static / "static" / "media").glob(f"{name}.*.woff2"))[:1]
    ]
    if not soon and not later and not fonts:
        return ""
    # SOON starts when the page's title has been drawn (or 6 s after the page loaded, should
    # there be none); LATER a few seconds after that, and not for a visitor who has asked their
    # browser to save data.
    return (
        "\n    <script>(function(){"
        "function get(fs,font){fs.forEach(function(f){var l=document.createElement('link');"
        "l.crossOrigin='';if(font){l.rel='preload';l.as='font';l.type='font/woff2';"
        "l.href='./static/media/'+f}else{l.rel='modulepreload';l.href='./static/js/'+f}"
        "document.head.appendChild(l)})}"
        "var done=false,seen=new MutationObserver(function(){"
        "if(document.querySelector('.stApp h1'))go()});"
        "function go(){if(done)return;done=true;seen.disconnect();"
        f"get({json.dumps(soon)});"
        "if(navigator.connection&&navigator.connection.saveData)return;"
        f"setTimeout(function(){{get({json.dumps(later)});get({json.dumps(fonts)},1)}},"
        f"{LATER_AFTER_MS})}}"
        "seen.observe(document.documentElement,{childList:true,subtree:true});"
        "window.addEventListener('load',function(){setTimeout(go,6000)});"
        "})();</script>"
    )


def main() -> None:
    static = Path(streamlit.__file__).parent / "static"
    index = static / "index.html"
    html = index.read_text()
    if MARK in html:
        print(f"{index}: already set")
        return
    # the site's icon at an address of its own, for the HTML below and for search engines
    shutil.copyfile(APP_STATIC / "favicon.svg", static / "favicon.svg")
    html = html.replace('<link rel="shortcut icon" href="./favicon.png" />', ICON)
    script = preload_script(static, html)
    html = html.replace("<title>Streamlit</title>", f"{MARK}\n    {HEAD}{script}")
    html = html.replace(
        "<noscript>You need to enable JavaScript to run this app.</noscript>", NOSCRIPT
    )
    html = html.replace('<div id="root"></div>', shell())
    index.write_text(html)
    print(f"{index}: title, description, icon, loading shell and early downloads set")


if __name__ == "__main__":
    main()
