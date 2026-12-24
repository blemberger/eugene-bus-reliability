"""The scripts and styles the site puts into the page (app/static): the traps that cost a
round each. None of them shows up as an error anywhere; the page is just wrong in a browser."""

import re
from pathlib import Path

APP = Path(__file__).resolve().parents[1] / "app"
STATIC = APP / "static"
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
    page = (APP / "seo_index.py").read_text()
    for name in IN_THE_PAGE:
        assert page.count(f"(APP_STATIC / '{name}').read_text()") == 1, name
    app = (APP / "streamlit_app.py").read_text()
    for name in SENT_BY_THE_APP:
        assert f"(STATIC / '{name}').read_text()" in app, name


def test_a_mark_a_script_puts_on_the_page_has_its_style():
    # going: a link was clicked and the page hasn't answered; offline: the connection is down
    script, css = (STATIC / "site.js").read_text(), (STATIC / "site.css").read_text()
    for mark in ("data-ebw-going", "data-ebw-offline"):
        assert f"setAttribute('{mark}'" in script and f"removeAttribute('{mark}'" in script
        assert f"html[{mark}]" in css, mark


def test_the_page_is_asked_for_again_when_the_connection_comes_back():
    # the server may not know the visit any more; Streamlit then leaves the sections dead
    assert "if (back) again();" in (STATIC / "site.js").read_text()


def test_a_parameter_the_server_writes_is_not_a_step_in_the_history():
    # each one was, and Back went through them one press at a time with nothing changing
    assert "return history.replaceState(state, title, url);" in (STATIC / "site.js").read_text()


def said(module: str, name: str) -> str:
    """The text a module of the site gives a constant (the site isn't importable here)."""
    found = re.search(rf'^{name} = "(.+)"$', (APP / module).read_text(), flags=re.M)
    assert found, f"{name} not found in {module}"
    return found[1]


def test_a_failed_section_is_known_to_every_check_by_what_it_shows():
    # the visitor's line (common.section_failed), the site's check of its own pages
    # (ready.draw) and the browser's report (seen.js) have to agree on what it looks like
    for line in ("SECTION_FAILED", "PAGE_FAILED"):
        assert said("ready.py", "FAILED_WORDS") in said("common.py", line), line
    assert 'key=f"failed_{name}_' in (APP / "common.py").read_text()
    assert '[class*="st-key-failed_"]' in (STATIC / "seen.js").read_text()


def test_a_visitor_is_not_shown_python_tracebacks():
    config = (APP.parent / ".streamlit" / "config.toml").read_text()
    assert re.search(r'^showErrorDetails = "none"$', config, flags=re.M)
    # app/selfcheck.py wants them, to print what failed
    assert 'set_option("client.showErrorDetails", "full")' in (APP / "selfcheck.py").read_text()
