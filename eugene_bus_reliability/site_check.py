"""An hourly look at the site from outside, and an email when something is wrong.

Until this existed, a site, app or update that stopped told nobody. GitHub runs this file
once an hour (.github/workflows/site-check.yml) and emails the repository's owner when a
run fails, as it does for the tests. So this fails when there is something to say:

  * the site's page or the app behind it does not answer (four tries over three minutes);
  * the server's own report (health.py, /reports/health.json) is old, or says that bus
    positions have stopped arriving, that the updates of the numbers have stopped or keep
    ending with errors, or that the disk is nearly full;
  * the site's check of its own pages (app/ready.py, /static/health.json) has stopped, or
    a page has been failing it for half an hour;
  * GitHub is about to pause this check itself: in a public repository it switches
    scheduled checks off after 60 days without a push, and says little or nothing first.

One email per problem, not one per hour: the first failing run opens an issue in the
repository, and the issue is the check's memory that it has spoken. While the issue is open
the hourly runs pass quietly; one fails again (a reminder) after a day, or a week for what
can wait (the disk, GitHub's pause), and at once when something new goes wrong. When all is
fine again the issue is closed. Without that memory (issues switched off for the repository)
every failing run fails, and GitHub emails every hour.

Nothing here keeps GitHub from pausing the check by re-enabling it from a script: GitHub
has taken down the best-known tool that did that. `make keep-site-check` is the owner's own
push, which is what the 60 days count from.

`make alert-status` (the `status` command below) shows, from a laptop, what the check finds
right now and what GitHub has been running. `make alert-test` has the check send its email
once, to see that it arrives: a push whose message the workflow knows, on which this
reports one made-up problem; the next hourly run takes it back. Only Python's standard
library is used: GitHub runs this with the Python its machines come with, nothing installed.
"""

from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

SITE = "https://eugenebuswatch.com"
REPO = "blemberger/eugene-bus-reliability"
WORKFLOW = "site-check.yml"
API = "https://api.github.com"
# "monitor" keeps these requests out of the dump's list of visits (visitors.BOTS)
AGENT = f"EugeneBusWatch-monitor/1 (+https://github.com/{REPO})"
LOCAL_TZ = ZoneInfo("America/Los_Angeles")
# (not datetime.UTC: `make alert-status` also runs on a laptop whose Python may be older)
UTC = timezone.utc  # noqa: UP017

# seconds to wait before each try of the site's page and of the app: a restart during a
# deploy, or a hiccup of the network between GitHub and the server, is over within these
TRIES = (0, 30, 60, 90)
# the scheduler writes its report every 2 minutes; the site's page check writes after every
# draw, 4 minutes apart, except while it waits up to a quarter of an hour for an update to
# be over before its six-hourly pass
REPORT_OLD_S = 15 * 60
PAGES_OLD_S = 45 * 60
# positions are stored every 30 seconds, day and night
POSITIONS_OLD_S = 30 * 60
# an update starts every 15 minutes and takes 3 to 7; one that recomputes every day (asked
# for by hand) takes hours and says so
UPDATE_OLD_S = 90 * 60
FULL_UPDATE_MAX_S = 24 * 3600
ERRORS_IN_A_ROW = 3
# the disk: worth saying at 85% (months of room left at the rate it fills), pressing at 95%.
# Once said, it counts as full until it is under 82%, or a disk that hovers at the mark
# would open and close the alert every day.
DISK_PCT, DISK_URGENT_PCT, DISK_CLEAR_PCT = 85.0, 95.0, 82.0
# a page drawn every 4 minutes (the Overview) or every 24 (the others) has failed at least
# twice running by then
PAGE_FAILING_S = 30 * 60
# GitHub's pause, and how long before it this speaks up
PAUSE_DAYS, PAUSE_WARN_DAYS = 60, 45
# after a push, the server runs the old version until `make deploy`: for this long a report
# that isn't there yet is not a fault
DEPLOY_GRACE_S = 2 * 3600
REMIND_S, REMIND_SLOW_S = 24 * 3600, 7 * 24 * 3600

TITLE = "Site check: "
MEMORY = "<!-- site-check "  # the check's memory, in the issue's text: see remember()
DUMP = (
    "In the project folder run `make fetch-dump` and upload dump.txt to Claude. If that "
    "command can't reach the server, the server itself is down: DigitalOcean's control "
    "panel shows it, and can restart it."
)


@dataclass(frozen=True)
class Problem:
    key: str  # what kind, for the memory: a new kind is said at once
    title: str  # a few words, for the issue's title
    text: str  # the finding, in a sentence, with its figures
    do: str = DUMP
    urgent: bool = True


# what `make alert-test` has the check report (SITE_CHECK_TEST, set by the workflow)
TEST = Problem(
    "test",
    "a test of the email (nothing is wrong)",
    "This is a test of the hourly check's email, asked for with `make alert-test`. Nothing "
    "is wrong with the site.",
    "Nothing. The next hourly run closes this issue by itself.",
    False,
)


def ago(seconds: float) -> str:
    """'12 s', '47 min', '2 h 10 min', '3 days'."""
    s = int(seconds)
    if s < 120:
        return f"{s} s"
    if s < 2 * 3600:
        return f"{s // 60} min"
    if s < 48 * 3600:
        return f"{s // 3600} h {s % 3600 // 60} min"
    return f"{s // 86400} days"


def clock(ts: datetime) -> str:
    """'7:23 PM on Dec 23', Eugene time."""
    return ts.astimezone(LOCAL_TZ).strftime("%-I:%M %p on %b %-d")


def parse_time(text: str | None) -> datetime | None:
    try:
        ts = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


# ---- asking the site -------------------------------------------------------------------


def get(url: str, timeout: float = 20.0) -> tuple[int, bytes]:
    """(status, body). Status 0 when there was no answer at all; the body then says why
    (no connection, a timeout, a certificate that has run out)."""
    request = urllib.request.Request(
        url, headers={"User-Agent": AGENT, "Cache-Control": "no-cache"}
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as answer:
            return answer.status, answer.read(2_000_000)
    except urllib.error.HTTPError as exc:
        return exc.code, b""
    except Exception as exc:  # noqa: BLE001 — whatever kept the answer away is the finding
        return 0, f"{type(exc).__name__}: {exc}".encode()[:160]


Fetch = Callable[[str], tuple[int, bytes]]


def answers(
    url: str,
    good: Callable[[int, bytes], bool],
    tries: tuple[int, ...],
    fetch: Fetch | None = None,
    sleep: Callable[[float], None] | None = None,
) -> str | None:
    """None when `url` gives a good answer on one of the tries; otherwise what the last
    try got instead."""
    fetch, sleep = fetch or get, sleep or time.sleep
    said = ""
    for wait in tries:
        sleep(wait)
        status, body = fetch(url)
        if good(status, body):
            return None
        said = f"HTTP {status}" if status else body.decode(errors="replace")
    return said


def read_json(url: str, fetch: Fetch | None = None) -> tuple[dict | None, str]:
    """(the file, ""), or (None, why not): "missing" when it isn't there, else what was got.
    For a file under /static that isn't there, the app answers with the site's page (it
    answers every address it doesn't know that way), so a page counts as missing too."""
    status, body = (fetch or get)(f"{url}?t={int(time.time())}")
    if status == 404 or (status == 200 and body.lstrip()[:1] == b"<"):
        return None, "missing"
    if status != 200:
        return None, f"HTTP {status}" if status else body.decode(errors="replace")
    try:
        data = json.loads(body)
    except ValueError:
        return None, "not readable"
    return (data, "") if isinstance(data, dict) else (None, "not readable")


# ---- judging what was read (no network below this line until the GitHub part) -----------


def judge_data(d: dict, now: datetime, said: frozenset[str] = frozenset()) -> list[Problem]:
    """The server's own report (health.facts). `said`: the kinds of problem already told."""
    out: list[Problem] = []
    written = parse_time(d.get("written"))
    age = (now - written).total_seconds() if written else None
    if age is None or age > REPORT_OLD_S:
        how_old = f"{ago(age)} old" if age is not None else "undated"
        return [
            Problem(
                "report",
                "the server's updates have stopped",
                f"The server's report on itself is {how_old}. The scheduler writes it every "
                "2 minutes, so the scheduler, which also runs the updates, has stopped.",
            )
        ]
    if d.get("database") != "ok":
        return [
            Problem(
                "database",
                "the database can't be reached",
                f"The server's scheduler can't reach its database ({d.get('database')}).",
            )
        ]
    positions = d.get("positions_age_s")
    if positions is not None and positions > POSITIONS_OLD_S:
        out.append(
            Problem(
                "positions",
                "bus positions have stopped arriving",
                f"No bus positions have been stored for {ago(positions)}: the collector has "
                "stopped, or LTD's feed can't be reached.",
            )
        )
    errors = d.get("update_errors_in_a_row") or 0
    finished, running = d.get("update_finished_age_s"), d.get("update_running_s")
    full_one = bool(d.get("update_full")) and running is not None and running < FULL_UPDATE_MAX_S
    if errors >= ERRORS_IN_A_ROW:
        out.append(
            Problem(
                "update_errors",
                "the updates end with errors",
                f"The last {errors} updates of the numbers ended with errors.",
            )
        )
    elif finished is not None and finished > UPDATE_OLD_S and not full_one:
        now_running = f"; one has been running for {ago(running)}" if running is not None else ""
        out.append(
            Problem(
                "updates",
                "the updates have stopped",
                f"No update of the numbers has finished for {ago(finished)} (one starts "
                f"every 15 minutes){now_running}.",
            )
        )
    pct, free = d.get("disk_used_pct"), d.get("disk_free_gb")
    if pct is not None and pct >= (DISK_CLEAR_PCT if "disk" in said else DISK_PCT):
        urgent = pct >= DISK_URGENT_PCT
        out.append(
            Problem(
                "disk_full" if urgent else "disk",
                "the server's disk is nearly full",
                f"The server's disk is {pct:.0f}% full ({free} GB free)."
                + ("" if urgent else " Nothing is broken yet; it fills slowly."),
                "In the project folder run `make fetch-dump` and upload dump.txt to Claude, "
                "to make room.",
                urgent,
            )
        )
    return out


def judge_pages(d: dict, now: datetime) -> list[Problem]:
    """The site's check of its own pages (app/ready.py)."""
    written = parse_time(d.get("written"))
    age = (now - written).total_seconds() if written else None
    if age is None or age > PAGES_OLD_S:
        how_old = f"for {ago(age)}" if age is not None else "at all"
        return [
            Problem(
                "pages_report",
                "the site has stopped checking its pages",
                f"The site has not drawn its own pages {how_old}; it does every 4 minutes "
                "while it is working.",
            )
        ]
    failing = []
    for name, page in (d.get("pages") or {}).items():
        since = parse_time(page.get("since")) if page.get("ok") is False else None
        if since and (now - since).total_seconds() >= PAGE_FAILING_S:
            failing.append(f"{name} ({page.get('why', 'failed')}, since {clock(since)})")
    if not failing:
        return []
    return [
        Problem(
            "pages",
            "a page of the site is failing",
            "The site's own check finds these pages failing: " + "; ".join(sorted(failing)) + ".",
        )
    ]


def judge_push(last_push: datetime | None, private: bool, now: datetime) -> list[Problem]:
    """GitHub's pause of scheduled checks: public repositories, 60 days without a push."""
    if private or last_push is None:
        return []
    days = (now - last_push).days
    if days < PAUSE_WARN_DAYS:
        return []
    stops = (last_push + timedelta(days=PAUSE_DAYS)).astimezone(LOCAL_TZ)
    return [
        Problem(
            "pause",
            "GitHub is about to pause this check",
            f"The last push to the repository was {days} days ago. GitHub switches the "
            f"scheduled checks of a public repository off after {PAUSE_DAYS} days without "
            f"one: this check stops on about {stops:%b %-d}, and nothing would say so.",
            "In the project folder run `make keep-site-check` (an empty commit, pushed). "
            "Any other push does the same.",
            False,
        )
    ]


def look(
    site: str,
    now: datetime,
    said: frozenset[str] = frozenset(),
    last_push: datetime | None = None,
    tries: tuple[int, ...] | None = None,
    fetch: Fetch | None = None,
    sleep: Callable[[float], None] | None = None,
) -> tuple[list[Problem], list[str]]:
    """Ask the site everything: (what is wrong, what is fine, each in a few words)."""
    tries = TRIES if tries is None else tries
    problems: list[Problem] = []
    fine: list[str] = []
    no_page = answers(
        f"{site}/", lambda s, b: s == 200 and b"Eugene Bus Watch" in b, tries, fetch, sleep
    )
    if no_page:
        # nothing else can be read either
        return [
            Problem(
                "site",
                "the site does not answer",
                f"{site}/ did not answer on {len(tries)} tries over {ago(sum(tries))}: {no_page}.",
            )
        ], fine
    fine.append("the site answers")
    no_app = answers(
        f"{site}/_stcore/health", lambda s, b: s == 200 and b.strip() == b"ok", tries, fetch, sleep
    )
    if no_app:
        problems.append(
            Problem(
                "app",
                "the app behind the site does not answer",
                f"The site's page arrives, but the app that fills it in did not answer on "
                f"{len(tries)} tries over {ago(sum(tries))}: {no_app}. Visitors see the "
                "loading screen and nothing more.",
            )
        )
    else:
        fine.append("the app answers")
    # a push newer than DEPLOY_GRACE_S: the server may still run the version before it
    just_pushed = last_push is not None and (now - last_push).total_seconds() < DEPLOY_GRACE_S
    for path, judge, what in (
        ("/reports/health.json", lambda d: judge_data(d, now, said), "the server's report"),
        ("/static/health.json", lambda d: judge_pages(d, now), "the pages' report"),
    ):
        data, why = read_json(site + path, fetch)
        if data is None and why == "missing" and just_pushed:
            fine.append(
                f"{what} is not there yet (the server has not been deployed since the push)"
            )
        elif data is None:
            problems.append(
                Problem(
                    "no_" + path.split("/")[1],
                    f"{what} can't be read",
                    f"{what.capitalize()} ({site}{path}) can't be read: {why}."
                    + (" Was `make deploy` run after the last push?" if why == "missing" else ""),
                )
            )
        else:
            found = judge(data)
            problems += found
            if not found:
                fine.append(describe(path, data))
    return problems, fine


def describe(path: str, d: dict) -> str:
    """The figures behind 'fine', for the line every run leaves."""
    if path.startswith("/static"):
        return f"{len(d.get('pages') or {})} pages pass the site's own check"
    parts = []
    if d.get("positions_age_s") is not None:
        parts.append(f"bus positions {ago(d['positions_age_s'])} old")
    if d.get("update_finished_age_s") is not None:
        parts.append(f"last update finished {ago(d['update_finished_age_s'])} ago")
    if d.get("disk_used_pct") is not None:
        parts.append(f"disk {d['disk_used_pct']:.0f}% full")
    return ", ".join(parts) or "the server's report is there"


# ---- GitHub: the repository's facts, and the issue that is the check's memory -----------


def github(
    path: str, token: str | None = None, method: str = "GET", body: dict | None = None
) -> tuple[int, object]:
    """One call of GitHub's API: (status, the answer's JSON or None). Status 0: no answer."""
    headers = {
        "User-Agent": AGENT,
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(API + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=20) as answer:
            text = answer.read()
            return answer.status, (json.loads(text) if text else None)
    except urllib.error.HTTPError as exc:
        return exc.code, None
    except Exception:  # noqa: BLE001
        return 0, None


Api = Callable[..., tuple[int, object]]


def last_push(repo: str, token: str | None, api: Api | None = None) -> tuple[datetime | None, bool]:
    """(when the main branch last got a commit, whether the repository is private); None
    when GitHub doesn't say. A commit made earlier and pushed later counts from when it was
    made: the warning then comes early, never late."""
    api = api or github
    status, info = api(f"/repos/{repo}", token)
    private = bool(info.get("private")) if status == 200 and isinstance(info, dict) else False
    status, commits = api(f"/repos/{repo}/commits?per_page=1", token)
    if status != 200 or not isinstance(commits, list) or not commits:
        return None, private
    try:
        return parse_time(commits[0]["commit"]["committer"]["date"]), private
    except (KeyError, TypeError):
        return None, private


@dataclass
class Memory:
    number: int
    keys: frozenset[str]
    spoke: datetime
    text: str  # the issue's text without the memory line


def remember(keys: frozenset[str], spoke: datetime) -> str:
    """The memory line that ends an issue's text: which kinds of problem have been told,
    and when the check last spoke (an email went out)."""
    state = {"keys": sorted(keys), "spoke": spoke.isoformat(timespec="seconds")}
    return f"{MEMORY}{json.dumps(state)} -->"


def recall(issue: dict) -> Memory | None:
    """An issue of this check's as its memory; None for anything else (an issue someone
    wrote, a pull request)."""
    text = issue.get("body") or ""
    if "pull_request" in issue or not str(issue.get("title", "")).startswith(TITLE):
        return None
    if MEMORY not in text:
        return None
    head, _, tail = text.rpartition(MEMORY)
    try:
        state = json.loads(tail.split(" -->")[0])
        spoke = parse_time(state["spoke"])
        keys = frozenset(state["keys"])
    except (ValueError, KeyError, TypeError):
        return None
    if spoke is None:
        return None
    return Memory(int(issue["number"]), keys, spoke, head.rstrip())


def open_memory(repo: str, token: str | None, api: Api | None = None) -> tuple[Memory | None, bool]:
    """(the open issue of this check's, whether GitHub could be asked at all)."""
    api = api or github
    status, issues = api(f"/repos/{repo}/issues?state=open&per_page=100", token)
    if status != 200 or not isinstance(issues, list):
        return None, False
    for issue in issues:
        memory = recall(issue)
        if memory:
            return memory, True
    return None, True


def decide(
    problems: list[Problem], memory: Memory | None, can_remember: bool, now: datetime
) -> str:
    """What this run does: "fine", "close" (fine again), "open" (a new problem: speak),
    "remind" (speak again), "quiet" (already told), or "every time" (no memory: speak)."""
    if not problems:
        return "close" if memory else "fine"
    if not can_remember:
        return "every time"
    if memory is None:
        return "open"
    new = {p.key for p in problems} - memory.keys
    wait = REMIND_S if any(p.urgent for p in problems) else REMIND_SLOW_S
    if new or (now - memory.spoke).total_seconds() >= wait:
        return "remind"
    return "quiet"


def listing(problems: list[Problem]) -> str:
    """The findings and what to do about them, as the issue and the run's summary show them."""
    lines = [f"- {p.text}" for p in problems]
    todo = list(dict.fromkeys(p.do for p in problems))
    return "\n".join(lines) + "\n\n**What to do:** " + " ".join(todo)


def act(
    what: str,
    problems: list[Problem],
    fine: list[str],
    memory: Memory | None,
    repo: str,
    token: str | None,
    now: datetime,
    api: Api | None = None,
) -> list[str]:
    """Keep the issue in step with `what` (decide); returns lines for the run's log. A call
    that fails is said, never raised: the run's own failure is what sends the email."""
    api = api or github
    said: list[str] = []
    keys = frozenset(p.key for p in problems) | (memory.keys if memory else frozenset())
    if what == "open":
        text = (
            f"The hourly check of the site found, at {clock(now)} (Eugene time):\n\n"
            f"{listing(problems)}\n\n"
            "This issue is how the check remembers that it has emailed about this. It adds "
            "a line while the problem lasts (once a day; once a week for what can wait), "
            "and closes the issue when all is fine again."
        )
        status, made = api(
            f"/repos/{repo}/issues",
            token,
            "POST",
            {"title": TITLE + problems[0].title, "body": f"{text}\n\n{remember(keys, now)}"},
        )
        number = made.get("number") if status == 201 and isinstance(made, dict) else None
        said.append(
            f"issue #{number} opened"
            if number
            else f"the issue could not be opened (HTTP {status}): every failing run will email"
        )
    elif what == "remind" and memory:
        status, _ = api(
            f"/repos/{repo}/issues/{memory.number}/comments",
            token,
            "POST",
            {"body": f"Still wrong at {clock(now)}:\n\n{listing(problems)}"},
        )
        api(
            f"/repos/{repo}/issues/{memory.number}",
            token,
            "PATCH",
            {"body": f"{memory.text}\n\n{remember(keys, now)}"},
        )
        said.append(f"reminder added to issue #{memory.number} (HTTP {status})")
    elif what == "close" and memory:
        api(
            f"/repos/{repo}/issues/{memory.number}/comments",
            token,
            "POST",
            {"body": f"Fine again at {clock(now)}: {'; '.join(fine)}."},
        )
        status, _ = api(
            f"/repos/{repo}/issues/{memory.number}", token, "PATCH", {"state": "closed"}
        )
        said.append(f"issue #{memory.number} closed (HTTP {status})")
    elif what == "quiet" and memory:
        said.append(
            f"already told in issue #{memory.number} at {clock(memory.spoke)}; no email this time"
        )
    return said


# ---- the two commands -------------------------------------------------------------------


def annotation(level: str, text: str) -> str:
    """A line GitHub shows at the top of the run's page (and `status` reads back)."""
    text = text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::{level} title=Site check::{text}"


def check() -> int:
    """One run: look, decide, keep the issue in step, and fail (GitHub then emails) when
    there is something new to say. Returns the exit status."""
    site = os.environ.get("SITE_CHECK_URL", SITE).rstrip("/")
    repo = os.environ.get("GITHUB_REPOSITORY", REPO)
    token = os.environ.get("GITHUB_TOKEN") or None
    on_github = bool(os.environ.get("GITHUB_ACTIONS"))
    now = datetime.now(tz=UTC)
    pushed, private = last_push(repo, token) if on_github else (None, False)
    memory, can_remember = open_memory(repo, token) if on_github else (None, False)
    problems, fine = look(site, now, memory.keys if memory else frozenset(), pushed)
    paused = judge_push(pushed, private, now)
    problems += paused
    if pushed and not paused:
        fine.append(f"last push {(now - pushed).days} days ago")
    if os.environ.get("SITE_CHECK_TEST") == "true":
        problems.append(TEST)
    what = decide(problems, memory, can_remember, now) if on_github else "local"
    notes = act(what, problems, fine, memory, repo, token, now) if on_github else []

    speak = what in ("open", "remind", "every time") or (what == "local" and bool(problems))
    for p in problems:
        print(f"WRONG: {p.text}\n       {p.do}")
    if fine:
        print("Fine: " + "; ".join(fine) + ".")
    for note in notes:
        print(note)
    if on_github:
        for p in problems:
            if speak:
                print(annotation("error", p.text))
            else:
                print(annotation("notice", f"Already told, no email this time: {p.text}"))
        if not problems:
            print(annotation("notice", "Fine: " + "; ".join(fine) + "."))
        summary = os.environ.get("GITHUB_STEP_SUMMARY")
        if summary:
            with open(summary, "a") as f:
                f.write(f"### Site check, {clock(now)} (Eugene time)\n\n")
                f.write((listing(problems) + "\n\n") if problems else "")
                f.write(("Fine: " + "; ".join(fine) + ".\n\n") if fine else "")
                f.write("\n".join(notes) + "\n")
    return 1 if speak else 0


def status() -> int:
    """`make alert-status`: what the check finds right now, from this computer, and what
    GitHub has been doing with it. Reads only; GitHub answers these without signing in."""
    site = os.environ.get("SITE_CHECK_URL", SITE).rstrip("/")
    now = datetime.now(tz=UTC)
    print(f"================ SITE CHECK: WHERE IT STANDS ({clock(now)}) ================")
    pushed, private = last_push(REPO, None)
    problems, fine = look(site, now, frozenset(), pushed, tries=(0, 5))
    print("RIGHT NOW, asked from this computer:")
    for p in problems:
        print(f"  WRONG: {p.text}")
    if fine:
        print("  Fine: " + "; ".join(fine) + ".")

    print("ON GITHUB:")
    code, workflow = github(f"/repos/{REPO}/actions/workflows/{WORKFLOW}")
    if code == 404:
        print("  The check is not on GitHub yet (it arrives with the push that adds it).")
        return 0
    if code != 200 or not isinstance(workflow, dict):
        print(f"  GitHub did not answer (HTTP {code}); it allows 60 of these questions an hour.")
        return 1
    state = workflow.get("state")
    if state == "active":
        print("  The hourly check is switched on.")
    elif state == "disabled_inactivity":
        print(
            "  SWITCHED OFF BY GITHUB (60 days without a push). To switch it on again: run\n"
            "  make keep-site-check, then on github.com open the repository > Actions >\n"
            "  Site check > Enable workflow."
        )
    else:
        print(f"  SWITCHED OFF ({state}): github.com > the repository > Actions > Site check.")
    if state == "active" and pushed and not private:
        stops = (pushed + timedelta(days=PAUSE_DAYS)).astimezone(LOCAL_TZ)
        print(
            f"  Last push {(now - pushed).days} days ago: GitHub would switch the check off "
            f"on about {stops:%b %-d, %Y}; the check emails you "
            f"{PAUSE_DAYS - PAUSE_WARN_DAYS} days before that."
        )
    code, runs = github(f"/repos/{REPO}/actions/workflows/{WORKFLOW}/runs?per_page=6")
    runs = runs.get("workflow_runs", []) if code == 200 and isinstance(runs, dict) else []
    print(f"  Its latest runs ({'none yet' if not runs else 'newest first'}):")
    for run in runs:
        started = parse_time(run.get("created_at"))
        result = run.get("conclusion") or run.get("status")
        why = {"schedule": "hourly", "push": "after a push", "workflow_dispatch": "by hand"}
        event = str(run.get("event"))
        print(f"    {clock(started) if started else '?':<20} {why.get(event, event):<13} {result}")
    if runs:
        for line in run_said(runs[0]):
            print(f"    the newest said: {line}")
    code, issues = github(f"/repos/{REPO}/issues?state=open&per_page=100")
    mine = [i for i in issues if recall(i)] if code == 200 and isinstance(issues, list) else []
    if mine:
        for issue in mine:
            print(f"  OPEN ALERT: #{issue['number']} {issue['title']}  {issue.get('html_url')}")
    else:
        print("  No alert is open.")
    return 0


def run_said(run: dict) -> list[str]:
    """What a run's check put at the top of its page (the ::notice / ::error lines)."""
    code, jobs = github(f"/repos/{REPO}/actions/runs/{run.get('id')}/jobs")
    out: list[str] = []
    for job in jobs.get("jobs", []) if code == 200 and isinstance(jobs, dict) else []:
        check_run = str(job.get("check_run_url", "")).replace(API, "")
        code, notes = github(f"{check_run}/annotations") if check_run else (0, None)
        for note in notes if code == 200 and isinstance(notes, list) else []:
            if note.get("title") == "Site check":
                out.append(str(note.get("message", "")).strip())
    return out


if __name__ == "__main__":
    sys.exit(status() if sys.argv[1:] == ["status"] else check())
