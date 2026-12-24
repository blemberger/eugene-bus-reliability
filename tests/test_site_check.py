"""The hourly check that emails when the site stops (eugene_bus_reliability/site_check.py),
without the network: the site and GitHub are stand-ins here."""

from __future__ import annotations

import ast
import json
import re
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from eugene_bus_reliability import health
from eugene_bus_reliability import site_check as sc

ROOT = Path(__file__).resolve().parents[1]
MAKEFILE = (ROOT / "Makefile").read_text()
NOW = datetime(2026, 12, 24, 4, 0, tzinfo=UTC)


def iso(minutes_ago: float) -> str:
    return (NOW - timedelta(minutes=minutes_ago)).isoformat(timespec="seconds")


def report(**changed) -> dict:
    """The server's report as health.gather writes it when all is well."""
    d = {
        "written": iso(1),
        "database": "ok",
        "positions_age_s": 14,
        "update_finished_age_s": 240,
        "update_running_s": None,
        "update_errors_in_a_row": 0,
        "update_full": False,
        "db_gb": 15.0,
        "disk_used_pct": 59.0,
        "disk_free_gb": 20.1,
    }
    d.update(changed)
    return d


def pages(**failing) -> dict:
    d = {"written": iso(2), "pages": {name: {"ok": True} for name in ("overview", "routes")}}
    d["pages"].update(failing)
    return d


def kinds(problems) -> list[str]:
    return [p.key for p in problems]


# ---- the pieces fit together -----------------------------------------------------------


def test_the_check_needs_nothing_installed():
    # GitHub runs it with the Python its machines come with (the workflow installs nothing)
    tree = ast.parse((ROOT / "eugene_bus_reliability" / "site_check.py").read_text())
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            imported |= {name.name.split(".")[0] for name in node.names}
        elif isinstance(node, ast.ImportFrom):
            imported.add((node.module or "").split(".")[0])
    assert imported - {"__future__"} <= set(sys.stdlib_module_names), imported


def test_the_workflow_runs_this_check_hourly_and_may_write_its_issue():
    text = (ROOT / ".github" / "workflows" / sc.WORKFLOW).read_text()
    assert "python3 -m eugene_bus_reliability.site_check" in text
    assert re.search(r'cron: "\d+ \* \* \* \*"', text)
    assert "issues: write" in text


def test_the_email_can_be_tried_out():
    # `make alert-test` pushes an empty commit; the workflow knows it by its message
    said = re.search(
        r'alert-test:.*\n\tgit commit --allow-empty -m "([^"]+)" && git push', MAKEFILE
    )[1]
    workflow = (ROOT / ".github" / "workflows" / sc.WORKFLOW).read_text()
    marker = re.search(r"contains\(github\.event\.head_commit\.message, '([^']+)'\)", workflow)[1]
    assert marker in said
    # and the commit that only keeps the check running must not set the test off
    kept = re.search(r'keep-site-check:.*\n\tgit commit --allow-empty -m "([^"]+)"', MAKEFILE)[1]
    assert marker not in kept


def test_the_two_reports_are_written_where_the_check_reads_them():
    # the scheduler's under the folder Caddy serves /reports from, the site's under the one
    # it serves /static from: nothing in the web server had to change for them
    source = (ROOT / "eugene_bus_reliability" / "site_check.py").read_text()
    assert health.FILE == "reports/health.json" and f'"/{health.FILE}"' in source
    assert 'HEALTH_FILE = "static/health.json"' in (ROOT / "app" / "ready.py").read_text()
    assert '"/static/health.json"' in source
    caddy = (ROOT / "Caddyfile").read_text()
    assert re.search(r"@pages path [^\n]*/reports/\*", caddy) and "path /static/*" in caddy


def test_its_requests_stay_out_of_the_list_of_visits():
    from eugene_bus_reliability.visitors import BOTS

    assert BOTS.search(sc.AGENT)


# ---- what counts as wrong --------------------------------------------------------------


def test_a_healthy_server_is_fine():
    assert sc.judge_data(report(), NOW) == []
    assert sc.judge_pages(pages(), NOW) == []


@pytest.mark.parametrize(
    ("changed", "kind"),
    [
        ({"positions_age_s": 29 * 60}, None),
        ({"positions_age_s": 31 * 60}, "positions"),
        ({"update_finished_age_s": 80 * 60}, None),
        ({"update_finished_age_s": 100 * 60}, "updates"),
        ({"update_finished_age_s": 100 * 60, "update_running_s": 95 * 60}, "updates"),
        # one that recomputes every day takes hours, and was asked for
        (
            {"update_finished_age_s": 5 * 3600, "update_running_s": 5 * 3600, "update_full": True},
            None,
        ),
        (
            {
                "update_finished_age_s": 30 * 3600,
                "update_running_s": 30 * 3600,
                "update_full": True,
            },
            "updates",
        ),
        ({"update_errors_in_a_row": 2}, None),
        ({"update_errors_in_a_row": 3}, "update_errors"),
        ({"database": "unreachable: OperationalError"}, "database"),
        ({"written": iso(20)}, "report"),
        ({"written": None}, "report"),
        ({"disk_used_pct": 84.9}, None),
        ({"disk_used_pct": 85.0}, "disk"),
        ({"disk_used_pct": 95.0}, "disk_full"),
        # a new database has nothing to be late with
        ({"positions_age_s": None, "update_finished_age_s": None}, None),
    ],
)
def test_the_servers_report_is_judged(changed, kind):
    assert kinds(sc.judge_data(report(**changed), NOW)) == ([kind] if kind else [])


def test_a_disk_that_was_called_full_stays_so_until_well_under_the_mark():
    # hovering at 85% it would open and close the alert, and email, every day
    assert kinds(sc.judge_data(report(disk_used_pct=83.0), NOW, frozenset({"disk"}))) == ["disk"]
    assert sc.judge_data(report(disk_used_pct=81.9), NOW, frozenset({"disk"})) == []
    assert not sc.judge_data(report(disk_used_pct=86.0), NOW)[0].urgent
    assert sc.judge_data(report(disk_used_pct=96.0), NOW)[0].urgent


def test_a_page_counts_as_failing_after_half_an_hour():
    blip = {"ok": False, "since": iso(10), "why": "took too long to draw"}
    assert sc.judge_pages(pages(routes=blip), NOW) == []
    down = {"ok": False, "since": iso(50), "why": "showed an error where a section should be"}
    (found,) = sc.judge_pages(pages(routes=down), NOW)
    assert found.key == "pages" and "routes (showed an error" in found.text
    stopped = pages()
    stopped["written"] = iso(60)
    assert kinds(sc.judge_pages(stopped, NOW)) == ["pages_report"]


def test_githubs_pause_is_announced_fifteen_days_ahead_for_a_public_repository():
    assert sc.judge_push(NOW - timedelta(days=44), False, NOW) == []
    (found,) = sc.judge_push(NOW - timedelta(days=45), False, NOW)
    assert found.key == "pause" and not found.urgent
    assert "45 days ago" in found.text and "about Jan 7" in found.text  # Nov 8 + 60 days
    assert "make keep-site-check" in found.do
    assert sc.judge_push(NOW - timedelta(days=50), True, NOW) == []  # private: no such rule
    assert sc.judge_push(None, False, NOW) == []


# ---- asking the site -------------------------------------------------------------------


def site(answers: dict[str, tuple[int, bytes]]):
    """A stand-in for the site: path -> (status, body); anything else is a 404."""
    asked: list[str] = []

    def fetch(url: str) -> tuple[int, bytes]:
        path = url.split("//", 1)[1].split("/", 1)[1].split("?")[0]
        asked.append(path)
        return answers.get(path, (404, b""))

    return fetch, asked


ALL_WELL = {
    "": (200, b"<title>Eugene Bus Watch</title>"),
    "_stcore/health": (200, b"ok"),
    "reports/health.json": (200, json.dumps(report()).encode()),
    "static/health.json": (200, json.dumps(pages()).encode()),
}


def look(answers, **more):
    fetch, asked = site(answers)
    waits: list[float] = []
    found = sc.look("https://site", NOW, fetch=fetch, sleep=waits.append, **more)
    return found, asked, waits


def test_all_well_reads_everything_once():
    (problems, fine), asked, waits = look(ALL_WELL)
    assert problems == [] and waits == [0, 0]
    assert asked == ["", "_stcore/health", "reports/health.json", "static/health.json"]
    assert "bus positions 14 s old" in "; ".join(fine)


def test_a_site_that_does_not_answer_is_tried_four_times_and_nothing_else_is_asked():
    (problems, _), asked, waits = look({**ALL_WELL, "": (0, b"URLError: timed out")})
    assert (
        kinds(problems) == ["site"]
        and "4 tries over 3 min: URLError: timed out" in problems[0].text
    )
    assert asked == [""] * 4 and waits == list(sc.TRIES)


def test_a_page_without_its_app_is_the_app_not_answering():
    (problems, _), _, _ = look({**ALL_WELL, "_stcore/health": (502, b"")})
    assert kinds(problems) == ["app"] and "HTTP 502" in problems[0].text


def test_a_report_that_is_not_there():
    gone = {k: v for k, v in ALL_WELL.items() if not k.endswith(".json")}
    # (for a missing file under /static the app answers with the site's page)
    gone["static/health.json"] = (200, b"<!DOCTYPE html><html>")
    # in the hours after a push the server may still run the version before it
    (problems, fine), _, _ = look(gone, last_push=NOW - timedelta(minutes=5))
    assert problems == [] and sum("not there yet" in line for line in fine) == 2
    (problems, _), _, _ = look(gone, last_push=NOW - timedelta(hours=3))
    assert kinds(problems) == ["no_reports", "no_static"] and "make deploy" in problems[0].text
    (problems, _), _, _ = look({**ALL_WELL, "reports/health.json": (200, b"{not json")})
    assert kinds(problems) == ["no_reports"] and "not readable" in problems[0].text


# ---- one email per problem: the issue as memory ----------------------------------------


def memory(keys=("positions",), hours_ago=1.0) -> sc.Memory:
    return sc.Memory(7, frozenset(keys), NOW - timedelta(hours=hours_ago), "text")


POSITIONS = sc.Problem("positions", "bus positions have stopped arriving", "No bus positions.")
DISK = sc.Problem("disk", "the server's disk is nearly full", "86% full.", "make room", False)


@pytest.mark.parametrize(
    ("problems", "remembered", "can", "does"),
    [
        ([], None, True, "fine"),
        ([], memory(), True, "close"),
        ([POSITIONS], None, True, "open"),
        ([POSITIONS], memory(), True, "quiet"),
        ([POSITIONS], memory(hours_ago=25), True, "remind"),
        ([POSITIONS, DISK], memory(), True, "remind"),  # a new kind is said at once
        ([DISK], memory(("disk",), hours_ago=25), True, "quiet"),  # what can wait: weekly
        ([DISK], memory(("disk",), hours_ago=7 * 24 + 1), True, "remind"),
        ([POSITIONS], None, False, "every time"),  # no memory: say it every time
        ([], None, False, "fine"),
    ],
)
def test_what_a_run_does(problems, remembered, can, does):
    assert sc.decide(problems, remembered, can, NOW) == does


def test_the_memory_survives_the_issue():
    keys = frozenset({"positions", "app"})
    issue = {
        "number": 7,
        "title": sc.TITLE + "x",
        "body": "what was found\n\n" + sc.remember(keys, NOW),
    }
    kept = sc.recall(issue)
    assert (kept.number, kept.keys, kept.spoke, kept.text) == (7, keys, NOW, "what was found")
    assert sc.recall({"number": 8, "title": "A visitor's question", "body": "hello"}) is None
    assert sc.recall({**issue, "pull_request": {}}) is None
    assert sc.recall({**issue, "body": "edited by hand, the memory line gone"}) is None


class GitHub:
    """A stand-in for GitHub's API that keeps issues."""

    def __init__(self, works: bool = True):
        self.issues: list[dict] = []
        self.calls: list[str] = []
        self.works = works

    def __call__(self, path, token=None, method="GET", body=None):
        self.calls.append(f"{method} {path}")
        if not self.works:
            return 410, None
        if method == "GET":
            return 200, [i for i in self.issues if i["state"] == "open"]
        if method == "POST" and path.endswith("/issues"):
            issue = {"number": len(self.issues) + 1, "state": "open", "comments": [], **body}
            self.issues.append(issue)
            return 201, issue
        issue = self.issues[int(re.search(r"/issues/(\d+)", path)[1]) - 1]
        if method == "POST":
            issue["comments"].append(body["body"])
            return 201, {}
        issue.update(body)
        return 200, issue


def test_an_issue_is_opened_reminded_and_closed():
    gh = GitHub()
    said = sc.act("open", [POSITIONS], [], None, "o/r", "t", NOW, gh)
    (issue,) = gh.issues
    assert said == ["issue #1 opened"] and issue["title"] == sc.TITLE + POSITIONS.title
    assert "No bus positions." in issue["body"] and "make fetch-dump" in issue["body"]
    kept, can = sc.open_memory("o/r", "t", gh)
    assert can and kept.keys == {"positions"} and kept.spoke == NOW

    later = NOW + timedelta(hours=25)
    sc.act("remind", [POSITIONS, DISK], [], kept, "o/r", "t", later, gh)
    assert "Still wrong" in issue["comments"][0] and "86% full." in issue["comments"][0]
    kept, _ = sc.open_memory("o/r", "t", gh)
    assert kept.keys == {"positions", "disk"} and kept.spoke == later
    assert kept.text.startswith("The hourly check of the site found")  # the text is kept

    sc.act("close", [], ["the site answers"], kept, "o/r", "t", later, gh)
    assert issue["state"] == "closed" and "Fine again" in issue["comments"][-1]
    assert sc.open_memory("o/r", "t", gh) == (None, True)


def test_without_issues_the_check_still_speaks():
    gh = GitHub(works=False)
    assert sc.open_memory("o/r", "t", gh) == (None, False)
    said = sc.act("open", [POSITIONS], [], None, "o/r", "t", NOW, gh)  # never raises
    assert "could not be opened" in said[0]


def test_a_whole_run_as_github_makes_it(monkeypatch, tmp_path, capsys):
    gh = GitHub()
    answers = dict(ALL_WELL)

    def api(path, token=None, method="GET", body=None):
        if path == "/repos/o/r":
            return 200, {"private": False}
        if path.startswith("/repos/o/r/commits"):
            return 200, [{"commit": {"committer": {"date": "2026-12-20T00:00:00Z"}}}]
        return gh(path, token, method, body)

    monkeypatch.setattr(sc, "github", api)
    monkeypatch.setattr(sc, "get", lambda url: site(answers)[0](url))
    monkeypatch.setattr(sc.time, "sleep", lambda s: None)
    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    monkeypatch.setenv("GITHUB_REPOSITORY", "o/r")
    monkeypatch.setenv("GITHUB_TOKEN", "t")
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    monkeypatch.delenv("SITE_CHECK_URL", raising=False)

    def fresh(**changed) -> bytes:  # written now: check() reads the real clock
        now = datetime.now(tz=UTC).isoformat(timespec="seconds")
        return json.dumps(report(written=now, **changed)).encode()

    answers["reports/health.json"] = (200, fresh())
    answers["static/health.json"] = (
        200,
        json.dumps({"written": json.loads(fresh())["written"], "pages": {}}).encode(),
    )
    assert sc.check() == 0 and gh.issues == []
    assert "::notice title=Site check::Fine:" in capsys.readouterr().out

    answers["reports/health.json"] = (200, fresh(disk_used_pct=91.0))
    assert sc.check() == 1 and len(gh.issues) == 1  # GitHub emails
    out = capsys.readouterr().out
    assert "::error title=Site check::The server's disk is 91%25 full" in out  # % escaped
    assert sc.check() == 0 and len(gh.issues) == 1  # an hour later: told already
    assert "Already told, no email this time" in capsys.readouterr().out

    answers["reports/health.json"] = (200, fresh())
    assert sc.check() == 0 and gh.issues[0]["state"] == "closed"
    assert "Site check" in (tmp_path / "summary.md").read_text()

    # `make alert-test`: one made-up problem, an email, and the next hourly run takes it back
    monkeypatch.setenv("SITE_CHECK_TEST", "true")
    assert sc.check() == 1 and gh.issues[1]["title"] == sc.TITLE + sc.TEST.title
    monkeypatch.setenv("SITE_CHECK_TEST", "false")
    assert sc.check() == 0 and gh.issues[1]["state"] == "closed"
