"""Prepare the one HTML page Streamlit serves for every address of the site. Streamlit fills
in each page's content with JavaScript after loading, so what is in the HTML itself is what a
crawler or a link preview reads, and what a visitor sees until the app has started.

What is set here:
- the site's title, description and icon;
- the site's look (static/site.css) in the page itself, so that everything Streamlit draws is
  styled from its first frame (sent by the app alone, the styles arrived a moment after the
  first elements, which showed in Streamlit's default look until then);
- a loading shell: the site's header and the outline of a page, shown the moment the HTML
  arrives and kept on top until the app has drawn the real header and the page's title;
- the site's own scripts, running before Streamlit's: which of a loading section's
  placeholder and content shows (static/hold.js), links between pages and the countdown
  (static/site.js), and the report of what the browser showed (static/seen.js);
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
# - NOW: the controls and links at the top of every page and the number tiles: small (about
#   1 MB together, a third of that on the wire), and run, not only fetched, as soon as the app
#   itself has started. Asked for only when the first one is about to be drawn, Streamlit puts
#   a grey bar in its place until it next has time to draw, and on a page full of charts that
#   is most of a second later.
# - SOON: the chart code (4 MB, 1.3 MB on the wire). Fetched once the page's title is on
#   screen. Earlier, the download shares the connection with the files the title itself needs
#   and holds title and numbers back by about half a second on a 20 Mbit/s line; later
#   (Streamlit asks only when the first chart is about to be drawn), the chart waits for it.
# - LATER: what the pages opened next need (the live map, the tables on a stop's and a
#   route's page), fetched a few seconds after, when the first page has been drawn.
NOW = ["Html", "ButtonGroup", "Selectbox", "PageLink", "Metric"]
SOON = ["PlotlyChart"]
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
# The page frame of static/site.css (header, column width, card) at the sizes the app draws it
# (measured on the running site at each window width), so nothing moves when the shell is taken
# away. Sizes in px: Streamlit sets the page's base font size (17 px, .streamlit/config.toml)
# only once it runs. Under 768 px Streamlit folds the menu into a button left of the name.
SHELL_CSS = """
body{margin:0}
#ebw-shell{position:fixed;inset:0;z-index:1000000;overflow:hidden;transition:opacity .15s;
font-family:'Source Sans','Source Sans Pro',system-ui,sans-serif;color:#1b2533;background:#f3f5f7}
#ebw-shell header{height:71px;box-sizing:border-box;background:#fff;border-bottom:1px solid #d6dbe1}
#ebw-shell header div{max-width:1218px;height:100%;margin:0 auto;padding:0 51px;display:flex;
align-items:center;overflow:hidden;white-space:nowrap;position:relative}
#ebw-shell header svg{height:36px;width:auto;flex:none;margin-right:41px}
#ebw-shell nav a{display:inline-block;font-size:18px;font-weight:500;color:#1b2533;
text-decoration:none;padding:9px 13px;margin-right:4px;border-radius:8px}
#ebw-shell nav a.on{color:#1f5f9e;font-weight:650;background:#e6eaf0}
#ebw-shell main{max-width:1218px;margin:0 auto;padding:46px 51px 0}
#ebw-shell p{font-size:17px;color:#4a5565;margin:0 0 20px}
#ebw-shell p a{color:#1f5f9e}
#ebw-shell .c{background:#fff;border:1px solid #e1e5ea;border-radius:12px;margin-bottom:17px;
padding:20px 23px;box-sizing:border-box}
#ebw-shell .b{height:100%;border-radius:10px;background:linear-gradient(90deg,#eef1f4 25%,#f7f8fa 50%,
#eef1f4 75%);background-size:200% 100%;animation:ebw-shell 1.4s linear infinite}
#ebw-shell .t.b{height:38px;width:min(520px,80%);margin:0 0 14px;
background-image:linear-gradient(90deg,#e4e8ed 25%,#eef1f4 50%,#e4e8ed 75%)}
@keyframes ebw-shell{0%{background-position:200% 0}100%{background-position:-200% 0}}
@media (max-width:767px){#ebw-shell nav{display:none}#ebw-shell header div{padding-left:125px}
#ebw-shell header div:before{content:'';position:absolute;left:43px;top:13px;width:42px;height:42px;
border:1px solid #d5dae0;border-radius:8px;background:linear-gradient(#1b2533,#1b2533) center 14px/20px 2px
no-repeat,linear-gradient(#1b2533,#1b2533) center 20px/20px 2px no-repeat,
linear-gradient(#1b2533,#1b2533) center 26px/20px 2px no-repeat}}
@media (max-width:640px){#ebw-shell header{height:65px}#ebw-shell header div{padding:0 10px 0 94px}
#ebw-shell header div:before{left:19px;top:10px}#ebw-shell header svg{height:29px}
#ebw-shell main{padding:36px 10px 0}}
@media (prefers-reduced-motion:reduce){#ebw-shell{transition:none}#ebw-shell .b{animation:none}}
html[data-ebw-shell] [data-testid="stDialog"],html[data-ebw-shell] [data-baseweb="modal"]{display:none!important}
"""
# The shell is taken away when the app has drawn the real header (its menu, or the menu button
# on a narrow window), the page's title and the controls on the first screen (1.5 s after the
# title at the latest). Once the app has its connection to the server: at once if Streamlit
# shows an error or a dialog, and 12 s later whatever has happened, so that it can never hide
# a page that did come up. Without a connection it stays, and after 8 s says why: the server
# is restarting or can't be reached, and behind the shell there is nothing but an empty
# window. While the shell is up, Streamlit's dialogs are kept out of sight (the last line of
# the styles above): with the server away it puts "Connection error: Connection failed with
# status 502" over the shell. The menu item of the page being loaded is marked, as the app
# marks it.
SHELL_JS = (
    "(function(){var s=document.getElementById('ebw-shell');if(!s)return;"
    "var root=document.documentElement;root.setAttribute('data-ebw-shell','');"
    "var here=location.pathname.replace(/\\/+$/,'')||'/';"
    "s.querySelectorAll('nav a').forEach(function(a){"
    "if(a.getAttribute('href')===here)a.className='on'});"
    "var t0=Date.now(),t1=0,tc=0,gone=false,said=false;"
    "function q(x){return document.querySelector(x)}"
    # Streamlit's own thin grey bars, on the first screen and not in a part that has its
    # placeholder (static/site.css keeps those out of sight): a control or a link whose code
    # is still being fetched. They change size when it arrives.
    "function bars(){var a=document.querySelectorAll('[data-testid=\"stSkeleton\"]');"
    "for(var i=0;i<a.length;i++){if(a[i].closest('[class*=\"st-key-body_\"]'))continue;"
    "var r=a[i].getBoundingClientRect();if(r.height>0&&r.top<innerHeight)return true}"
    "return false}"
    "function drop(){if(gone)return;gone=true;seen.disconnect();clearInterval(timer);"
    "root.removeAttribute('data-ebw-shell');"
    "s.style.opacity='0';setTimeout(function(){s.remove()},170)}"
    "function check(){if(gone)return;var now=Date.now(),title=q('.stApp h1'),app=q('.stApp');"
    "if(title&&!t1)t1=now;"
    # the app has its connection to the server: from then on it draws, or says why not
    "var on=!!app&&app.getAttribute('data-test-connection-state')==='CONNECTED';"
    "if(on&&!tc)tc=now;"
    'var menu=q(\'[data-testid="stTopNavLink"],[data-testid="stExpandSidebarButton"]\');'
    "if((title&&((menu&&!bars())||now-t1>1500))"
    '||(on&&(now-tc>12000||q(\'[data-testid="stException"],[role="dialog"]\'))))'
    "{requestAnimationFrame(function(){requestAnimationFrame(drop)});return}"
    # No connection after eight seconds: the server is restarting (an update of the site, a
    # minute) or can't be reached. The screen stays and says so; taken away, it left an empty
    # white window for as long as that lasted. Streamlit keeps trying by itself.
    "if(!on&&!said&&now-t0>8000){said=true;var p=s.querySelector('main p');"
    "if(p&&p.firstChild)p.firstChild.nodeValue='Still loading. If the site is restarting, "
    "this page will appear by itself, usually within a minute. '}}"
    "var seen=new MutationObserver(check);"
    "seen.observe(document.documentElement,{childList:true,subtree:true});"
    "var timer=setInterval(check,250)})();"
)
NOSCRIPT = (
    "<noscript><style>#ebw-shell{display:none}</style>"
    f"<h1>{escape(TITLE)}</h1><p>{escape(DESCRIPTION)}</p>"
    "<p>This site needs JavaScript. Plain report pages for every route and stop: "
    '<a href="/reports/">/reports/</a></p></noscript>'
)


def shell() -> str:
    """The site's header and the outline of a page, shown the moment the HTML arrives. It lies
    on top of the app's root element, not inside it: React empties the root when it starts,
    well before Streamlit has anything to draw, and the window went blank in between."""
    wordmark = (APP_STATIC / "wordmark.svg").read_text().strip()
    menu = "".join(f'<a href="{href}">{label}</a>' for href, label in MENU)
    cards = "".join(
        f'<div class="c" style="height:{h}px"><div class="b"></div></div>' for h in (420, 300)
    )
    # The site's styles go in the body, after the root element: Streamlit adds its own styles
    # to the end of the head as it runs, and of two rules of equal weight the later one wins.
    css = (APP_STATIC / "site.css").read_text()
    return (
        f'<div id="root"></div><style>{css}</style><style>{SHELL_CSS}</style><div id="ebw-shell">'
        f"<header><div>{wordmark}<nav>{menu}</nav></div></header>"
        '<main><div class="t b"></div><p>Loading the latest data&hellip; '
        # a plain link a crawler can follow to the report pages (static_site.py)
        '<a href="/reports/">Every route and stop on one page</a></p>'
        f"{cards}</main></div>"
        # which of a section's placeholder and content shows (static/hold.js): in the page so
        # it is running before the first section arrives
        f"<script>{(APP_STATIC / 'hold.js').read_text()}</script>"
        f"<script>{SHELL_JS}</script>"
        # links between the site's pages, and the countdown (static/site.js): in the page so
        # it sees every change Streamlit makes to the address, from the first
        f"<script>{(APP_STATIC / 'site.js').read_text()}</script>"
        # what this browser showed, reported once per page view (static/seen.js)
        f"<script>{(APP_STATIC / 'seen.js').read_text()}</script>"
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
    """Scripts for the page's head that run the NOW files and fetch the SOON and LATER files
    (above)."""
    js_dir = static / "static" / "js"
    already = set(re.findall(r'href="\./static/js/([^"]+)"', html))

    def files(names: list[str], skip: set[str]) -> list[str]:
        out: list[str] = []
        for name in names:
            start = chunk(js_dir, name)
            if start is not None:
                out += [f for f in with_imports(js_dir, start, skip) if f not in out]
        return out

    now = [c.name for c in (chunk(js_dir, name) for name in NOW) if c is not None]
    soon = files(SOON, already)
    later = files(LATER, already | set(soon))
    fonts = [
        f.name
        for name in LATER_FONTS
        for f in sorted((static / "static" / "media").glob(f"{name}.*.woff2"))[:1]
    ]
    if not now and not soon and not later and not fonts:
        return ""
    # NOW runs when the app has put its first element in the page. A script of its own: a
    # browser too old for import() stops reading it there, and the one below still works.
    run_now = (
        "\n    <script>(function(){var done=false,seen=new MutationObserver(go);"
        "function go(){if(done||!document.querySelector('#root>*'))return;done=true;"
        f"seen.disconnect();{json.dumps(now)}.forEach(function(f){{"
        "import('./static/js/'+f).catch(function(){})})}"
        "seen.observe(document.documentElement,{childList:true,subtree:true});"
        "})();</script>"
        if now
        else ""
    )
    # SOON starts when the page's title has been drawn (or 6 s after the page loaded, should
    # there be none); LATER a few seconds after that, and not for a visitor who has asked their
    # browser to save data.
    return run_now + (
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
    # Streamlit's own page is kept beside it, so that running this again (a newer version of
    # this script on a computer that has run an older one) starts from the original
    original = static / "index.streamlit.html"
    if MARK not in index.read_text():
        shutil.copyfile(index, original)
    elif not original.exists():
        print(f"{index}: already set by an earlier version; reinstall streamlit to set it again")
        return
    html = original.read_text()
    # the site's icon at an address of its own, for the HTML below and for search engines
    shutil.copyfile(APP_STATIC / "favicon.svg", static / "favicon.svg")
    html = html.replace('<link rel="shortcut icon" href="./favicon.png" />', ICON)
    script = preload_script(static, html)
    html = html.replace("<title>Streamlit</title>", f"{MARK}\n    {HEAD}{script}")
    html = html.replace(
        "<noscript>You need to enable JavaScript to run this app.</noscript>", NOSCRIPT
    )
    html = html.replace('<div id="root"></div>', shell())
    # a newer Streamlit whose page is laid out differently must not go out half set
    missing = [
        what
        for what, text in (
            ("title", MARK),
            ("loading shell", 'id="ebw-shell"'),
            ("styles", "</div><style>/* Eugene Bus Watch"),
        )
        if text not in html
    ]
    if missing:
        raise SystemExit(
            f"{index}: could not set {', '.join(missing)}: Streamlit's page has changed "
            "(app/seo_index.py replaces fixed pieces of it)"
        )
    index.write_text(html)
    print(f"{index}: title, description, icon, styles, loading shell and early downloads set")


if __name__ == "__main__":
    main()
