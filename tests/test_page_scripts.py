"""The scripts and styles the site puts into the page (app/static): the traps that cost a
round each. None of them shows up as an error anywhere; the page is just wrong in a browser."""

import re
from pathlib import Path

STATIC = Path(__file__).resolve().parents[1] / "app" / "static"
# also sent through Streamlit's st.html (app/streamlit_app.py), which cleans what it is given
SENT_BY_THE_APP = ("hold.js", "site.js")
IN_THE_PAGE = ("hold.js", "site.js", "seen.js")


def rules(css: str) -> list[tuple[str, str]]:
    """(selector, declarations) of every plain rule, comments left out."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.S)
    return [(m[1].strip(), m[2]) for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", css)]


def test_a_script_sent_by_the_app_survives_streamlits_cleaning():
    # st.html drops, without a word, a script whose text has "<" directly followed by a
    # letter, "/" or "!" (written "a < b" a comparison is fine; "<name>" in a comment is not)
    for name in SENT_BY_THE_APP:
        found = re.search(r"<[/\w!]", (STATIC / name).read_text())
        assert not found, f"{name}: {found.group(0)!r} at character {found.start()}"


def test_a_script_in_the_page_cannot_end_its_own_tag():
    for name in IN_THE_PAGE:
        text = (STATIC / name).read_text().lower()
        assert "</script" not in text and "<!--" not in text, name


def test_no_style_decides_what_a_loading_section_shows_with_has():
    # Firefox doesn't always apply a :has() rule again when the placeholder is taken out of
    # the page: content stayed hidden for good. static/hold.js marks the section instead.
    parts = ("st-key-body_", "st-key-wait_", "st-key-rest_")
    for selector, _ in rules((STATIC / "site.css").read_text()):
        if any(part in selector for part in parts):
            assert ":has(" not in selector, selector
    hold = (STATIC / "hold.js").read_text()
    css = (STATIC / "site.css").read_text()
    for state in ("wait", "rest"):
        assert f"state = '{state}'" in hold and f"[data-ebw='{state}']" in css


def test_content_is_hidden_only_under_a_mark_hold_js_sets():
    # a section without a mark (the script not there, or not yet) shows its content
    for selector, declarations in rules((STATIC / "site.css").read_text()):
        if "st-key-body_" in selector and re.search(
            r"visibility:\s*hidden|opacity:\s*0\b", declarations
        ):
            for one in selector.split(","):
                assert re.search(r"\[data-ebw='(wait|rest)'\]", one), one.strip()


def test_the_page_carries_the_scripts_from_the_first_moment():
    # in the page's own HTML (hold.js before the first section can arrive; site.js so that it
    # sees every change Streamlit makes to the address), and sent by the app as well, for a
    # page loaded without that file
    page = (STATIC.parent / "seo_index.py").read_text()
    for name in IN_THE_PAGE:
        assert page.count(f"(APP_STATIC / '{name}').read_text()") == 1, name
    app = (STATIC.parent / "streamlit_app.py").read_text()
    for name in SENT_BY_THE_APP:
        assert f"(STATIC / '{name}').read_text()" in app, name
