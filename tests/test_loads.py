import io
import json

from eugene_bus_reliability.loads import browser, problem, requests, seen, seen_text, visits

T0 = 1_797_000_000.0


def line(uri, at=0.0, method="GET", status=200, ua="Mozilla/5.0", took=0.01):
    return json.dumps(
        {
            "ts": T0 + at,
            "duration": took,
            "status": status,
            "size": 100,
            "request": {
                "uri": uri,
                "method": method,
                "client_ip": "10.0.0.1",
                "headers": {"User-Agent": [ua]},
            },
        }
    )


def report(page, why, at, **said):
    fields = {"p": page, "k": "load", "r": why, "t": 0, "f": 0, "a": 0, "n": 0, "w": 0, "e": ""}
    fields |= {"x": 0, "s": 0, "j": 0, "b": 0} | said
    query = "&".join(f"{k}={v}" for k, v in fields.items())
    return line(f"/seen?{query}", at=at, method="POST", status=204)


def read(*lines, bots=False):
    return requests(io.StringIO("\n".join(lines)), bots)


def test_a_browsers_report_is_read_and_is_not_a_visit():
    by_browser = read(
        line("/route?route=96"),
        report("/route?route=96", "done", 3, t=1400, f=1500, a=2600, n=6),
    )
    rows = seen(by_browser)
    assert len(rows) == 1
    v = rows[0]
    assert (v["page"], v["why"], v["loaded"]) == ("/route?route=96", "done", True)
    assert (v["title_s"], v["first_s"], v["all_s"], v["sections"]) == (1.4, 1.5, 2.6, 6)
    assert problem(v) == ""
    # the report itself is no page request, and other POSTs are still left out
    assert [r["path"] for r in visits(by_browser)] == ["/route"]
    assert seen(read(line("/_stcore/upload", method="POST"))) == []


def test_what_counts_as_a_problem():
    def one(*a, **k):
        return seen(read(report(*a, **k)))[0]

    assert "NOT COMPLETE AFTER 30 s: 5 of 6" in problem(one("/route", "slow", 0, a=30000, n=6, w=5))
    assert "complete only after 42 s" in problem(one("/route", "late", 0, a=41800, n=6))
    assert "LEFT after 12.3 s: 4 of 6" in problem(one("/route", "left", 0, a=12300, n=6, w=4))
    # left quickly, or left a page that was complete in all but name: not a problem
    assert problem(one("/route", "left", 0, a=2100, n=6, w=4)) == ""
    assert problem(one("/route", "left", 0, a=9000, n=6, w=0)) == ""
    assert "the loading screen still up" in problem(one("/", "left", 0, a=9000, c=1))
    assert "EMPTY SECTION: stops_find" in problem(one("/stops", "done", 0, a=900, e="stops_find"))
    hidden = one("/", "done", 0, a=900, n=5, h="ov_routes,ov_stops")
    assert "CONTENT THERE BUT NOT VISIBLE: ov_routes, ov_stops" in problem(hidden)
    assert "1 ERROR BOX" in problem(one("/stops", "done", 0, a=900, x=1))
    assert "2 of the site's FILES FAILED" in problem(one("/", "done", 0, a=900, s=2))
    # a script error alone is noted in the list, not counted as a problem
    assert problem(one("/", "done", 0, a=900, j=1)) == ""


def test_the_text_puts_problems_first_and_leaves_bots_out():
    by_browser = read(
        report("/", "done", 1, t=1400, f=1400, a=2000, n=5),
        report("/stops", "done", 2, k="link", t=200, a=1100, n=6),
        report("/route?route=96", "left", 3, k="link", t=300, a=12300, n=6, w=5),
        report("/", "done", 4, t=900, f=900, a=1000, n=5, b=1),
        line("/seen?p=/&k=load&r=slow&a=30000&n=5&w=5", method="POST", ua="Googlebot/2.1"),
    )
    text = seen_text(seen(by_browser))
    assert "4 reports since" in text and "1 with a problem" in text
    assert "loaded the site, complete: 1; every section had its content after 2.0 s" in text
    assert "link in the site, complete: 1; every section had its content after 1.1 s" in text
    assert text.index("PROBLEMS, newest last:") < text.index("THE LATEST")
    assert "/route?route=96 | computer | link in the site | the visitor LEFT after 12.3 s" in text
    assert "tab in the background (times don't count)" in text
    assert "PROBLEMS: none" in seen_text(seen(read(report("/", "done", 1, a=2000, n=5))))
    assert "(no reports in this part of the log)" in seen_text([])


FIREFOX = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:146.0) Gecko/20100101 Firefox/146.0"
CHROME = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/143.0.0.0 Safari/537.36"
)
EDGE = CHROME + " Edg/143.0.0.0"
SAFARI = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 (KHTML, like Gecko) "
    "Version/26.1 Safari/605.1.15"
)
IPHONE = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 26_1 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/26.1 Mobile/15E148 Safari/604.1"
)


def test_each_report_says_which_browser_it_came_from():
    assert [browser(ua) for ua in (FIREFOX, CHROME, EDGE, SAFARI, IPHONE, "curl/8")] == [
        "Firefox 146",
        "Chrome 143",
        "Edge 143",
        "Safari 26",
        "Safari 26",
        "",
    ]
    hidden = report("/", "done", 1, a=2000, n=5, h="ov_routes")
    by_browser = read(
        line("/", ua=FIREFOX),
        hidden.replace("Mozilla/5.0", FIREFOX),
        report("/", "done", 2, a=1500, n=5).replace("Mozilla/5.0", CHROME),
        report("/", "done", 3, a=1500, n=5).replace("Mozilla/5.0", IPHONE),
    )
    text = seen_text(seen(by_browser))
    assert "| / | computer (Firefox 146) | loaded the site | CONTENT THERE BUT NOT VISIBLE" in text
    assert "by browser (reports, with a problem): Chrome 143: 1, 0; Firefox 146: 1, 1" in text
    assert "| / | phone (Safari 26) | loaded the site |" in text
    assert visits(by_browser)[0]["browser"] == "Firefox 146"


def test_a_malformed_report_is_read_as_far_as_it_goes():
    v = seen(read(line("/seen?p=%2Fmap&k=link&r=done&t=abc&a=-5&e=a,b,,c", method="POST")))[0]
    assert (v["page"], v["loaded"], v["title_s"], v["all_s"]) == ("/map", False, 0, 0)
    assert v["empty"] == ["a", "b", "c"]
