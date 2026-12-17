#!/usr/bin/python3
"""prcool - the GitHub pull requests that need you, in the terminal.

Only the Python standard library is used. GitHub is reached through the
official `gh` client, so this program never sees or stores an access token.

Layout of this file:
    1. text helpers        4. saved state on disk
    2. data model          5. grouping and dates
    3. GitHub sync         6. colours, 7. interface, 8. command line
"""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import queue
import select
import signal
import subprocess
import sys
import tempfile
import termios
import threading
import time
import tty
import unicodedata
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path

VERSION = "0.1.0"


# --------------------------------------------------------------- 1. text

def clean(text) -> str:
    """Make text from GitHub safe to print.

    Pull request titles are written by other people. Removing control and
    format characters stops a title from sending escape sequences to the
    terminal. Variation selectors go too, as their width is unpredictable.
    """
    kept = []
    for char in str(text or ""):
        if char.isspace():
            kept.append(" ")
        elif unicodedata.category(char) in ("Cc", "Cf", "Cs", "Co"):
            continue
        elif "\ufe00" <= char <= "\ufe0f":
            continue
        else:
            kept.append(char)
    return " ".join("".join(kept).split())


def char_width(char: str) -> int:
    if unicodedata.category(char) in ("Mn", "Me"):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def text_width(text: str) -> int:
    return sum(char_width(char) for char in text)


def clip(text: str, width: int) -> str:
    """Shorten text to at most `width` terminal cells."""
    if width <= 0:
        return ""
    if text_width(text) <= width:
        return text
    kept, used = [], 0
    for char in text:
        if used + char_width(char) > width - 1:
            break
        kept.append(char)
        used += char_width(char)
    return "".join(kept) + "…"


def fit(text: str, width: int) -> str:
    """Shorten or pad text to exactly `width` terminal cells."""
    text = clip(text, width)
    return text + " " * max(0, width - text_width(text))


# --------------------------------------------------------- 2. data model

# What you have to do: key -> (short label, group heading, place in kCool).
# The order is the order in which the groups are shown.
ACTIONS = {
    "review": ("review", "Review requested", 0.00),
    "rereview": ("re-review", "Re-review: new commits after you requested changes", 0.12),
    "changes": ("changes requested", "Changes requested", 1.00),
    "comments": ("open comments", "Unanswered review comments", 0.62),
    "conflict": ("merge conflict", "Merge conflicts", 0.88),
    "checks": ("failing checks", "Failing checks", 0.75),
    "merge": ("ready to merge", "Ready to merge", 0.22),
    "mention": ("mentioned", "Mentioned, no reply yet", 0.50),
    "assigned": ("assigned", "Assigned", 0.36),
}
ACTION_ORDER = list(ACTIONS)

# Why it is you who has to do it. A trailing space means a team name follows.
OWNER = "code owner"
OWNER_VIA = "code owner via "
PERSONAL = "requested personally"
TEAM_VIA = "requested via "
HIDDEN = "requested, source not visible"
REVIEWER = "earlier reviewer"
AUTHOR = "author"
ASSIGNEE = "assignee"
MENTIONED = "mentioned"
REASONS = (OWNER, OWNER_VIA, PERSONAL, TEAM_VIA, HIDDEN,
           REVIEWER, AUTHOR, ASSIGNEE, MENTIONED)


def reason_rank(reason: str) -> int:
    for rank, known in enumerate(REASONS):
        if reason == known or (known.endswith(" ") and reason.startswith(known)):
            return rank
    return len(REASONS)


@dataclass(frozen=True)
class Entry:
    """One action that one pull request needs from you."""
    repo: str
    number: int
    title: str
    url: str
    author: str
    draft: bool
    action: str                # a key of ACTIONS
    reasons: tuple[str, ...]   # one or more texts built from REASONS
    since: str                 # ISO 8601, UTC, as GitHub sends it
    detail: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return (self.url, self.action)


@dataclass(frozen=True)
class Snapshot:
    """The result of one synchronisation."""
    login: str
    synced_at: str
    entries: tuple[Entry, ...]
    warnings: tuple[str, ...] = ()


# -------------------------------------------------------- 3. GitHub sync

class SyncError(Exception):
    """Synchronisation failed; the message is shown to the user."""


COMMON_FIELDS = """
  id number title url isDraft updatedAt headRefOid
  author { login }
  repository { nameWithOwner }
"""
REVIEWER_FIELDS = """
  requestedReviewer {
    __typename
    ... on User { login }
    ... on Team { combinedSlug }
  }
"""
REQUEST_FIELDS = "reviewRequests(first: 100) { nodes { asCodeOwner " + REVIEWER_FIELDS + " } }"
OPINION_FIELDS = """
  latestOpinionatedReviews(first: 100) {
    nodes { state submittedAt author { login } commit { oid } }
  }
"""
HEAD_FIELDS = """
  commits(last: 1) { nodes { commit { committedDate statusCheckRollup { state } } } }
"""
THREAD_FIELDS = """
  pageInfo { hasNextPage endCursor }
  nodes { isResolved comments(last: 1) { nodes { createdAt author { login } } } }
"""

REVIEW_QUERY = COMMON_FIELDS + REQUEST_FIELDS + """
  timelineItems(last: 100, itemTypes: [REVIEW_REQUESTED_EVENT]) {
    nodes { ... on ReviewRequestedEvent { createdAt """ + REVIEWER_FIELDS + """ } }
  }
"""
REREVIEW_QUERY = COMMON_FIELDS + OPINION_FIELDS + HEAD_FIELDS
STATE_QUERY = COMMON_FIELDS + REQUEST_FIELDS + OPINION_FIELDS + HEAD_FIELDS + """
  mergeable isInMergeQueue reviewDecision
  autoMergeRequest { enabledAt }
  reviewThreads(first: 100) { """ + THREAD_FIELDS + """ }
  timelineItems(last: 100, itemTypes: [ASSIGNED_EVENT]) {
    nodes { ... on AssignedEvent { createdAt assignee { ... on User { login } } } }
  }
"""

SEARCH_QUERY = """
query($q: String!, $cursor: String) {
  search(query: $q, type: ISSUE, first: 25, after: $cursor) {
    issueCount
    pageInfo { hasNextPage endCursor }
    nodes { ... on PullRequest { __FIELDS__ } }
  }
}
"""
MORE_THREADS_QUERY = """
query($id: ID!, $cursor: String) {
  node(id: $id) {
    ... on PullRequest { reviewThreads(first: 100, after: $cursor) { """ + THREAD_FIELDS + """ } }
  }
}
"""
SEARCH_LIMIT = 1000  # GitHub returns at most this many results per search


def nodes(parent, name: str) -> list[dict]:
    """The non-null nodes of a GraphQL connection that may itself be null."""
    connection = (parent or {}).get(name) or {}
    return [node for node in connection.get("nodes") or [] if node]


def login_of(item, field: str = "author") -> str:
    """Login stored in a field; GitHub sends null for deleted accounts."""
    return clean(((item or {}).get(field) or {}).get("login")) or "ghost"


class GitHub:
    """Read-only access to GitHub through the `gh` client."""

    def _run(self, arguments: list[str], body: str = "") -> subprocess.CompletedProcess:
        environment = dict(os.environ, GH_PROMPT_DISABLED="1", GH_NO_UPDATE_NOTIFIER="1")
        try:
            # `input` is always given, so gh can never read from our terminal.
            process = subprocess.run(
                ["gh", *arguments], input=body, capture_output=True,
                encoding="utf-8", errors="replace", timeout=90, env=environment)
        except FileNotFoundError:
            raise SyncError("gh is not installed (sudo pacman -S github-cli)") from None
        except subprocess.TimeoutExpired:
            raise SyncError("GitHub did not answer within 90 seconds") from None
        if process.returncode == 4 or "HTTP 401" in process.stderr:
            raise SyncError("not signed in to GitHub: run 'gh auth login' once, then press r")
        return process

    def graphql(self, query: str, variables: dict) -> tuple[dict, list[str]]:
        """Return the data and any warnings about missing parts."""
        process = self._run(["api", "graphql", "--method", "POST", "--input", "-"],
                            json.dumps({"query": query, "variables": variables}))
        try:
            answer = json.loads(process.stdout)
        except ValueError:
            answer = {}
        if not isinstance(answer, dict):
            answer = {}
        errors = [clean(error.get("message")) for error in answer.get("errors") or []]
        data = answer.get("data")
        if not data or (process.returncode != 0 and not errors):
            reason = (errors or [clean(answer.get("message"))])[0]
            first_line = (process.stderr.strip().splitlines() or ["no answer from GitHub"])[0]
            raise SyncError(reason or clean(first_line))
        return data, errors

    def teams(self) -> tuple[set[str], list[str]]:
        """Your teams as lower-case 'organisation/team' names."""
        process = self._run(["api", "--paginate", "user/teams?per_page=100", "--jq",
                             '.[] | .organization.login + "/" + .slug'])
        if process.returncode != 0:
            return set(), ["your team membership could not be read"]
        return {line.strip().lower() for line in process.stdout.splitlines() if line.strip()}, []

    def search(self, terms: str, fields: str) -> tuple[list[dict], list[str]]:
        """All open pull requests that match the search terms."""
        query = SEARCH_QUERY.replace("__FIELDS__", fields)
        terms = "is:pr is:open archived:false sort:updated-desc " + terms
        # By address: a pull request that is updated while we turn the pages
        # can appear on two of them.
        found: dict[str, dict] = {}
        warnings: list[str] = []
        cursor = None
        while True:
            data, errors = self.graphql(query, {"q": terms, "cursor": cursor})
            warnings += errors
            result = data.get("search")
            if not result:
                raise SyncError((errors or ["GitHub returned no search result"])[0])
            for pr in nodes(data, "search"):
                if pr.get("url"):
                    found.setdefault(pr["url"], pr)
            page = result["pageInfo"]
            if not page["hasNextPage"] or page["endCursor"] == cursor:
                break
            cursor = page["endCursor"]
        if result["issueCount"] > SEARCH_LIMIT:
            warnings.append(f"GitHub lists only {SEARCH_LIMIT} of {result['issueCount']} results")
        return list(found.values()), warnings

    def load_all_threads(self, pr: dict) -> list[str]:
        """Add the review threads after the first hundred to `pr`."""
        warnings: list[str] = []
        threads = pr.get("reviewThreads") or {}
        page = threads.get("pageInfo") or {}
        while page.get("hasNextPage"):
            data, errors = self.graphql(
                MORE_THREADS_QUERY, {"id": pr["id"], "cursor": page["endCursor"]})
            warnings += errors
            more = (data.get("node") or {}).get("reviewThreads")
            if not more:
                break
            threads["nodes"] = (threads.get("nodes") or []) + (more.get("nodes") or [])
            page = more["pageInfo"]
        return warnings

    def pause(self, seconds: float) -> None:
        time.sleep(seconds)


def make_entry(pr: dict, action: str, reasons, since: str, detail: str = "") -> Entry:
    url = clean(pr.get("url"))
    return Entry(
        repo=clean((pr.get("repository") or {}).get("nameWithOwner")) or "unknown",
        number=int(pr["number"]),
        title=clean(pr.get("title")) or "(no title)",
        url=url if url.startswith("https://") else "",
        author=login_of(pr),
        draft=bool(pr.get("isDraft")),
        action=action,
        reasons=tuple(sorted(reasons, key=lambda reason: (reason_rank(reason), reason))),
        since=since,
        detail=detail,
    )


def reviewer_key(reviewer) -> str:
    """Comparable name of a requested user or team; '?' if it is hidden."""
    reviewer = reviewer or {}
    if reviewer.get("login"):
        return "user:" + clean(reviewer["login"]).lower()
    if reviewer.get("combinedSlug"):
        return "team:" + clean(reviewer["combinedSlug"]).lower()
    return "?"


def review_entry(pr: dict, me: str, teams: set[str]) -> Entry:
    """Entry for a pull request whose review is requested from you.

    GitHub's search already established that the request concerns you. The
    reasons come from the individual requests, each of which says whether it
    was made because of a CODEOWNERS file.
    """
    mine: dict[str, str] = {}    # reason -> reviewer key
    others: dict[str, str] = {}
    for request in nodes(pr, "reviewRequests"):
        reviewer = request.get("requestedReviewer") or {}
        owner = bool(request.get("asCodeOwner"))
        key = reviewer_key(reviewer)
        kind = reviewer.get("__typename")
        if kind == "User":
            if key == "user:" + me.lower():
                mine[OWNER if owner else PERSONAL] = key
        elif kind == "Team":
            reason = (OWNER_VIA if owner else TEAM_VIA) + "@" + clean(reviewer["combinedSlug"])
            (mine if key.removeprefix("team:") in teams else others)[reason] = key
        elif kind in (None, "EnterpriseTeam"):
            others[(OWNER_VIA if owner else TEAM_VIA) + "a team"] = key
    # Membership inherited from a child team is not in the list of your teams.
    # As the request does concern you, it must then be one of the other teams.
    reasons = mine or others or {HIDDEN: "?"}
    requested = [event["createdAt"] for event in nodes(pr, "timelineItems")
                 if event.get("createdAt")
                 and reviewer_key(event.get("requestedReviewer")) in reasons.values()]
    return make_entry(pr, "review", reasons, max(requested, default=pr["updatedAt"]))


def head_commit(pr: dict) -> dict:
    commits = nodes(pr, "commits")
    return (commits[-1].get("commit") or {}) if commits else {}


def rereview_entry(pr: dict, me: str) -> Entry | None:
    """Entry if your request for changes predates the current head commit."""
    for review in nodes(pr, "latestOpinionatedReviews"):
        if login_of(review).lower() != me.lower() or review["state"] != "CHANGES_REQUESTED":
            continue
        if (review.get("commit") or {}).get("oid") == pr["headRefOid"]:
            return None
        dates = [head_commit(pr).get("committedDate"), review.get("submittedAt")]
        return make_entry(pr, "rereview", [REVIEWER],
                          max([date for date in dates if date], default=pr["updatedAt"]))
    return None


def state_entries(pr: dict, me: str, role: str) -> list[Entry]:
    """What a pull request needs from its author or assignee."""
    entries = []
    draft = bool(pr.get("isDraft"))

    # Somebody who was asked to review again has the ball, not you.
    asked_again = {reviewer_key(request.get("requestedReviewer"))
                   for request in nodes(pr, "reviewRequests")}
    opinions = nodes(pr, "latestOpinionatedReviews")
    objections = [review for review in opinions if review["state"] == "CHANGES_REQUESTED"]
    open_objections = [review for review in objections
                       if "user:" + login_of(review).lower() not in asked_again]
    if open_objections:
        names = sorted({"@" + login_of(review) for review in open_objections})
        dates = [review["submittedAt"] for review in open_objections if review.get("submittedAt")]
        entries.append(make_entry(pr, "changes", [role], max(dates, default=pr["updatedAt"]),
                                  "by " + ", ".join(names)))

    # An unresolved thread waits for you unless you or the author spoke last.
    unresolved = [thread for thread in nodes(pr, "reviewThreads") if not thread["isResolved"]]
    answered_by = {me.lower(), login_of(pr).lower()}
    waiting = []
    for thread in unresolved:
        comments = nodes(thread, "comments")
        if comments and login_of(comments[-1]).lower() not in answered_by:
            waiting.append(comments[-1]["createdAt"])
    if waiting:
        noun = "thread" if len(waiting) == 1 else "threads"
        entries.append(make_entry(pr, "comments", [role], max(waiting), f"{len(waiting)} {noun}"))

    if draft:
        return entries  # conflicts, checks and merging do not matter yet

    if pr["mergeable"] == "CONFLICTING":
        entries.append(make_entry(pr, "conflict", [role], pr["updatedAt"]))

    head = head_commit(pr)
    checks = (head.get("statusCheckRollup") or {}).get("state")
    if checks in ("FAILURE", "ERROR"):
        entries.append(make_entry(pr, "checks", [role], head.get("committedDate") or pr["updatedAt"]))

    approvals = [review for review in opinions if review["state"] == "APPROVED"]
    # Without a required review, GitHub makes no decision: use the approvals.
    decision = pr.get("reviewDecision")
    approved = decision == "APPROVED" or (decision is None and bool(approvals))
    in_progress = pr.get("isInMergeQueue") or pr.get("autoMergeRequest")
    if (approved and not entries and not objections and not unresolved and not in_progress
            and pr["mergeable"] == "MERGEABLE" and checks in (None, "SUCCESS")):
        dates = [review["submittedAt"] for review in approvals if review.get("submittedAt")]
        entries.append(make_entry(pr, "merge", [role], max(dates, default=pr["updatedAt"])))
    return entries


def synchronise(github: GitHub) -> Snapshot:
    """Fetch everything that needs you. Raises SyncError and nothing else."""
    try:
        return fetch_snapshot(github)
    except SyncError:
        raise
    except Exception as error:  # an answer in a shape we do not know
        raise SyncError(f"unexpected answer, {type(error).__name__}: {error}") from error


def fetch_snapshot(github: GitHub) -> Snapshot:
    data, warnings = github.graphql("query { viewer { login } }", {})
    me = data["viewer"]["login"]
    teams, more = github.teams()
    warnings = warnings + more
    entries: list[Entry] = []

    def search(terms: str, fields: str) -> list[dict]:
        found, problems = github.search(terms, fields)
        warnings.extend(problems)
        return found

    for pr in search(f"review-requested:{me}", REVIEW_QUERY):
        entries.append(review_entry(pr, me, teams))
    requested = {entry.url for entry in entries}

    for pr in search(f"reviewed-by:{me} -author:{me}", REREVIEW_QUERY):
        entry = rereview_entry(pr, me)
        if entry and entry.url not in requested:
            entries.append(entry)

    assigned: list[dict] = []
    for role, terms in ((AUTHOR, f"author:{me}"), (ASSIGNEE, f"assignee:{me} -author:{me}")):
        found = search(terms, STATE_QUERY)
        if any(pr["mergeable"] == "UNKNOWN" and not pr["isDraft"] for pr in found):
            # Asking makes GitHub compute this in the background: ask once more.
            github.pause(3)
            found = search(terms, STATE_QUERY)
        for pr in found:
            warnings.extend(github.load_all_threads(pr))
            entries.extend(state_entries(pr, me, role))
        if role == ASSIGNEE:
            assigned = found

    # The two general groups only list what is not listed already.
    covered = {entry.url for entry in entries}
    for pr in assigned:
        if clean(pr["url"]) in covered:
            continue
        dates = [event["createdAt"] for event in nodes(pr, "timelineItems")
                 if login_of(event, "assignee").lower() == me.lower()]
        entries.append(make_entry(pr, "assigned", [ASSIGNEE], max(dates, default=pr["updatedAt"])))
    covered = {entry.url for entry in entries}
    terms = f"mentions:{me} -author:{me} -commenter:{me} -reviewed-by:{me}"
    for pr in search(terms, COMMON_FIELDS):
        if clean(pr["url"]) not in covered:
            entries.append(make_entry(pr, "mention", [MENTIONED], pr["updatedAt"]))

    return Snapshot(
        login=clean(me),
        synced_at=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        entries=tuple(entries),
        warnings=tuple(dict.fromkeys(warning for warning in warnings if warning)),
    )


# ------------------------------------------------- 4. saved state on disk

STATE_FORMAT = 1


def state_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME", "")
    root = Path(base) if os.path.isabs(base) else Path.home() / ".local" / "state"
    return root / "prcool" / "state.json"


def save_state(snapshot: Snapshot, path: Path) -> None:
    """Replace the saved state in one step.

    The new file is complete and on disk before it takes the old one's place,
    so a crash or power cut leaves either the old or the new state. mkstemp
    makes the file readable by its owner only.
    """
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    descriptor, temporary = tempfile.mkstemp(dir=path.parent, prefix=".state-")
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            json.dump({"format": STATE_FORMAT, **asdict(snapshot)}, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temporary)
        raise
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(directory)
    finally:
        os.close(directory)


def load_state(path: Path) -> Snapshot | None:
    """The saved state, or None if there is none that can be used."""
    try:
        with open(path, encoding="utf-8") as stream:
            saved = json.load(stream)
        if saved.pop("format") != STATE_FORMAT:
            return None
        entries = []
        for item in saved.pop("entries"):
            item["reasons"] = tuple(item["reasons"])
            entry = Entry(**item)
            if entry.action not in ACTIONS or not entry.reasons:
                return None
            parse_time(entry.since)
            entries.append(entry)
        saved["warnings"] = tuple(saved["warnings"])
        snapshot = Snapshot(entries=tuple(entries), **saved)
        parse_time(snapshot.synced_at)
        return snapshot
    except (OSError, ValueError, KeyError, TypeError, AttributeError):
        return None


# ------------------------------------------------- 5. grouping and dates

VIEWS = ("date", "repo", "action", "why")


def parse_time(iso: str) -> datetime:
    """GitHub's UTC time as a time in the local time zone."""
    return datetime.fromisoformat(iso.replace("Z", "+00:00")).astimezone()


def age(iso: str, now: datetime) -> str:
    minutes = max(0, int((now - parse_time(iso)).total_seconds() // 60))
    if minutes < 60:
        return f"{minutes}m"
    if minutes < 24 * 60:
        return f"{minutes // 60}h"
    days = minutes // (24 * 60)
    return f"{days}d" if days < 365 else f"{days // 365}y"


def date_heading(iso: str, now: datetime) -> str:
    """Single days for the past week, months before that."""
    day = parse_time(iso).date()
    days = (now.date() - day).days
    if days <= 0:
        return "Today"
    if days == 1:
        return "Yesterday"
    if days < 7:
        return f"{day:%A} {day.day} {day:%B}"
    if (day.year, day.month) == (now.year, now.month):
        return f"Earlier in {day:%B %Y}"
    return f"{day:%B %Y}"


def headings(entry: Entry, view: str, now: datetime) -> list[tuple]:
    """(sort key, heading) of every group the entry belongs to."""
    if view == "date":
        return [(0, date_heading(entry.since, now))]
    if view == "repo":
        return [(entry.repo.lower(), entry.repo)]
    if view == "action":
        return [(ACTION_ORDER.index(entry.action), ACTIONS[entry.action][1])]
    return [(reason_rank(reason), reason[0].upper() + reason[1:]) for reason in entry.reasons]


def grouped(entries, view: str, now: datetime) -> list[tuple[str, list[Entry]]]:
    """Entries by group, newest first inside each group."""
    ordered = sorted(entries, key=lambda entry: (entry.repo.lower(), entry.number))
    ordered.sort(key=lambda entry: entry.since, reverse=True)
    if view == "action":
        ordered.sort(key=lambda entry: reason_rank(entry.reasons[0]))
    elif view == "why":
        ordered.sort(key=lambda entry: ACTION_ORDER.index(entry.action))
    groups: dict[tuple, list[Entry]] = {}
    for entry in ordered:
        for group in headings(entry, view, now):
            groups.setdefault(group, []).append(entry)
    # Dates are in order already: the entries were sorted newest first.
    keys = list(groups) if view == "date" else sorted(groups)
    return [(key[1], groups[key]) for key in keys]


# ------------------------------------------------------------ 6. colours

# CERN ROOT palette 109, kCool: nine evenly spaced colours, taken from
# TColor::SetPalette in core/base/src/TColor.cxx.
KCOOL = ((33, 255, 255), (31, 175, 205), (42, 145, 202), (68, 106, 203), (86, 88, 208),
         (111, 55, 205), (141, 15, 203), (172, 0, 206), (227, 0, 231))
WHITE = (255, 255, 255)
BLACK = (0, 0, 0)
MINIMUM_CONTRAST = 4.5  # WCAG AA for normal text


def mix(first, second, amount: float):
    return tuple(round(a + (b - a) * amount) for a, b in zip(first, second))


def kcool(position: float):
    """Colour at a position from 0 (cyan) to 1 (magenta), as ROOT blends it."""
    place = min(max(position, 0.0), 1.0) * (len(KCOOL) - 1)
    index = min(int(place), len(KCOOL) - 2)
    return mix(KCOOL[index], KCOOL[index + 1], place - index)


def luminance(rgb) -> float:
    linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4
              for c in (value / 255 for value in rgb)]
    return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]


def contrast(first, second) -> float:
    lighter, darker = sorted((luminance(first), luminance(second)), reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


def readable(rgb, background):
    """Blend towards white or black until the text can be read.

    The blue and violet middle of kCool is too dark for text on a dark
    background, and its cyan end too bright for a light one.
    """
    target = WHITE if luminance(background) < 0.18 else BLACK
    for step in range(21):
        blended = mix(rgb, target, step / 20)
        if contrast(blended, background) >= MINIMUM_CONTRAST:
            return blended
    return target


def nearest_256(rgb) -> int:
    levels = (0, 95, 135, 175, 215, 255)
    red, green, blue = (min(range(6), key=lambda i: abs(levels[i] - value)) for value in rgb)
    return 16 + 36 * red + 6 * green + blue


def colour_depth(environment, is_terminal: bool) -> int:
    """24 for true colour, 8 for 256 colours, 0 for none."""
    if not is_terminal or environment.get("NO_COLOR"):
        return 0
    if environment.get("COLORTERM") in ("truecolor", "24bit"):
        return 24
    terminal = environment.get("TERM", "")
    if terminal.endswith("-direct"):
        return 24
    # COLORTERM is usually lost over SSH; 256 colours work nearly everywhere.
    return 0 if terminal in ("", "dumb") else 8


class Painter:
    """Turns text into coloured text."""

    def __init__(self, depth: int, theme: str = "dark"):
        self.depth = depth
        dark = theme == "dark"
        # Real background colours differ; this one is a careful assumption.
        self.background = (30, 30, 36) if dark else WHITE
        self.selection = mix(kcool(0.5), BLACK, 0.6) if dark else mix(kcool(0.2), WHITE, 0.82)
        self.plain = mix(kcool(0.1), WHITE, 0.6) if dark else mix(kcool(0.5), BLACK, 0.55)
        self._cache: dict = {}

    def ink(self, position: float | None, selected: bool):
        """Text colour at a kCool position, or the plain text colour."""
        wanted = (position, selected)
        if wanted not in self._cache:
            base = self.plain if position is None else kcool(position)
            background = self.selection if selected else self.background
            self._cache[wanted] = readable(base, background)
        return self._cache[wanted]

    def _code(self, rgb, layer: int) -> str:
        if self.depth == 24:
            return f"{layer};2;{rgb[0]};{rgb[1]};{rgb[2]}"
        return f"{layer};5;{nearest_256(rgb)}"

    def __call__(self, text: str, position: float | None = None,
                 bold: bool = False, selected: bool = False) -> str:
        if not text:
            return ""
        codes = ["1"] if bold else []
        if self.depth:
            codes.append(self._code(self.ink(position, selected), 38))
            if selected:
                codes.append(self._code(self.selection, 48))
        elif selected:
            codes.append("7")
        return f"\x1b[{';'.join(codes)}m{text}\x1b[0m" if codes else text


class Line:
    """One screen line that never grows wider than the screen."""

    def __init__(self, paint: Painter, width: int, selected: bool = False):
        self.paint, self.width, self.selected = paint, width, selected
        self.used = 0
        self.parts: list[str] = []

    def add(self, text: str, position: float | None = None,
            bold: bool = False, selected: bool = False) -> Line:
        text = clip(text, self.width - self.used)
        self.used += text_width(text)
        self.parts.append(self.paint(text, position, bold, selected or self.selected))
        return self

    def right(self, text: str, position: float | None = None) -> Line:
        """Add text at the right edge, if it fits."""
        gap = self.width - self.used - text_width(text)
        return self.add(" " * gap).add(text, position) if gap >= 2 else self

    def __str__(self) -> str:
        if self.selected:
            self.add(" " * (self.width - self.used))
        return "".join(self.parts)


# ---------------------------------------------------------- 7. interface

TABS = ("Date", "Repo", "Action", "Why")
MINIMUM_SIZE = (40, 12)
RETRY_SECONDS = 60

KEYS = {
    b"\x1b[A": "up", b"\x1bOA": "up", b"k": "up",
    b"\x1b[B": "down", b"\x1bOB": "down", b"j": "down",
    b"\x1b[D": "left", b"\x1bOD": "left", b"h": "left", b"\x1b[Z": "left",
    b"\x1b[C": "right", b"\x1bOC": "right", b"l": "right", b"\t": "right",
    b"\x1b[5~": "page up", b"\x1b[6~": "page down",
    b"\x1b[H": "first", b"\x1bOH": "first", b"\x1b[1~": "first", b"g": "first",
    b"\x1b[F": "last", b"\x1bOF": "last", b"\x1b[4~": "last", b"G": "last",
    b"\r": "open", b"\n": "open", b"r": "sync", b"q": "quit",
    b"1": "view 0", b"2": "view 1", b"3": "view 2", b"4": "view 3",
}


def parse_keys(data: bytes) -> list[str]:
    """Names of the pressed keys; unknown keys are ignored."""
    names, place = [], 0
    while place < len(data):
        for length in (4, 3, 1):
            name = KEYS.get(data[place:place + length])
            if name:
                names.append(name)
                place += length
                break
        else:
            if data[place:place + 2] == b"\x1b[":  # skip an unknown sequence
                place += 2
                while place < len(data) and not 0x40 <= data[place] <= 0x7e:
                    place += 1
            place += 1
    return names


def pr_name(entry: Entry) -> str:
    return f"{entry.repo}#{entry.number}"


def title_of(entry: Entry) -> str:
    return ("[draft] " if entry.draft else "") + entry.title


def plan_columns(entries, view: str, width: int) -> dict[str, int]:
    """Column widths. The column that repeats the group heading is left out."""
    if not entries:
        return {}
    texts = {
        "pr": [f"#{e.number}" if view == "repo" else pr_name(e) for e in entries],
        "action": [ACTIONS[e.action][0] for e in entries],
        "why": [", ".join(e.reasons) for e in entries],
    }
    limits = {"pr": 36, "action": 17, "why": 34}
    widths = {name: min(limits[name], max(map(text_width, column)))
              for name, column in texts.items() if name != view}
    widths = {"age": 4, **widths}

    def title_width() -> int:
        return width - 2 - sum(value + 2 for value in widths.values())

    # On a narrow terminal, the panel below the list still shows these two.
    for name in ("why", "action"):
        if title_width() < 28:
            widths.pop(name, None)
    if title_width() < 10:
        widths["pr"] = max(6, widths["pr"] - (10 - title_width()))
    widths["title"] = max(0, title_width())
    return widths


class App:
    def __init__(self, github: GitHub, path: Path, snapshot: Snapshot | None,
                 paint: Painter, view: str, interval: int):
        self.github, self.path, self.snapshot, self.paint = github, path, snapshot, paint
        self.view = VIEWS.index(view)
        self.interval = interval       # seconds; 0 turns automatic sync off
        self.next_sync = 0.0
        self.syncing = False
        self.results: queue.Queue = queue.Queue()
        self.error = ""
        self.message = ""
        self.cursor = 0                # index of the selected row
        self.top = 0                   # first visible line of the list
        self.page = 10
        self.running = True

    # -- data

    def groups(self, now: datetime) -> list[tuple[str, list[Entry]]]:
        entries = self.snapshot.entries if self.snapshot else ()
        return grouped(entries, VIEWS[self.view], now)

    def rows(self, now: datetime) -> list[Entry]:
        return [entry for _, entries in self.groups(now) for entry in entries]

    def selected(self, now: datetime) -> Entry | None:
        rows = self.rows(now)
        self.cursor = max(0, min(self.cursor, len(rows) - 1))
        return rows[self.cursor] if rows else None

    @contextlib.contextmanager
    def keep_selection(self):
        """Stay on the same entry while the list changes."""
        now = datetime.now().astimezone()
        before = self.selected(now)
        yield
        for index, entry in enumerate(self.rows(now)):
            if before and entry.key == before.key:
                self.cursor = index
                break

    # -- synchronisation, in a thread so that the interface stays responsive

    def start_sync(self) -> None:
        if not self.syncing:
            self.syncing = True
            threading.Thread(target=self._sync, daemon=True).start()

    def _sync(self) -> None:
        try:
            self.results.put(synchronise(self.github))
        except SyncError as error:
            self.results.put(error)

    def collect_sync(self, clock: float) -> None:
        try:
            result = self.results.get_nowait()
        except queue.Empty:
            return
        self.syncing = False
        if isinstance(result, SyncError):
            self.error = clean(result)
            self.next_sync = clock + min(RETRY_SECONDS, self.interval)
            return
        self.error = ""
        self.next_sync = clock + self.interval
        with self.keep_selection():
            self.snapshot = result
        try:
            save_state(result, self.path)
        except OSError as error:
            self.error = clean(f"the list could not be saved: {error}")

    # -- keys

    def handle(self, key: str) -> None:
        self.message = ""
        if key == "quit":
            self.running = False
        elif key == "sync":
            self.start_sync()
        elif key == "open":
            self.open_selected()
        elif key in ("left", "right") or key.startswith("view "):
            with self.keep_selection():
                if key.startswith("view "):
                    self.view = int(key.removeprefix("view "))
                else:
                    self.view = (self.view + (1 if key == "right" else -1)) % len(VIEWS)
        else:
            last = max(0, len(self.rows(datetime.now().astimezone())) - 1)
            target = {"up": self.cursor - 1, "down": self.cursor + 1,
                      "page up": self.cursor - self.page, "page down": self.cursor + self.page,
                      "first": 0, "last": last}[key]
            self.cursor = max(0, min(target, last))

    def open_selected(self) -> None:
        entry = self.selected(datetime.now().astimezone())
        if not entry or not entry.url:
            return
        try:
            subprocess.Popen(["xdg-open", entry.url], stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
            self.message = f"Opening {pr_name(entry)} in your browser"
        except OSError as error:
            self.message = clean(f"The browser could not be opened: {error}")

    # -- drawing

    def status(self, now: datetime) -> str:
        if self.snapshot is None:
            return "syncing…" if self.syncing else ""
        count = len({(entry.repo, entry.number) for entry in self.snapshot.entries})
        synced = parse_time(self.snapshot.synced_at)
        when = f"{synced:%H:%M}" if synced.date() == now.date() else f"{synced:%d %b %H:%M}"
        noun = "PR" if count == 1 else "PRs"
        return f"{count} {noun} · " + ("syncing…" if self.syncing else f"synced {when}")

    def notice(self) -> str:
        if self.message:
            return self.message
        if self.error:
            return f"Sync problem: {self.error}"
        if self.snapshot and self.snapshot.warnings:
            return "List may be incomplete: " + "; ".join(self.snapshot.warnings)
        return ""

    def row(self, entry: Entry, widths: dict[str, int], selected: bool,
            width: int, now: datetime) -> str:
        view = VIEWS[self.view]
        cells = {
            "age": (f"{age(entry.since, now):>4}", 0.12),
            "pr": (f"#{entry.number}" if view == "repo" else pr_name(entry), 0.28),
            "action": (ACTIONS[entry.action][0], ACTIONS[entry.action][2]),
            "why": (", ".join(entry.reasons), 0.55),
        }
        line = Line(self.paint, width, selected).add("▸ " if selected else "  ", 0.0, bold=True)
        for name, (text, position) in cells.items():
            if name in widths:
                line.add(fit(text, widths[name]) + "  ", position, bold=selected)
        return str(line.add(clip(title_of(entry), widths["title"]), None, bold=selected))

    def body(self, width: int, height: int, now: datetime) -> list[str]:
        groups = self.groups(now)
        if not groups:
            if self.snapshot:
                text = "Nothing needs your attention."
            elif self.syncing:
                text = "First synchronisation with GitHub…"
            else:
                text = "No saved list yet. Press r to synchronise."
            return ["", str(Line(self.paint, width).add("  " + text, 0.0))]

        selected = self.selected(now)  # also keeps the cursor inside the list
        widths = plan_columns(self.rows(now), VIEWS[self.view], width)
        lines: list[tuple] = []        # ("gap",), ("heading", ...) or ("row", ...)
        cursor_line = index = 0
        for number, (heading, entries) in enumerate(groups):
            if lines:
                lines.append(("gap",))
            lines.append(("heading", heading, len(entries), number / max(1, len(groups) - 1)))
            for entry in entries:
                if index == self.cursor:
                    cursor_line = len(lines)
                lines.append(("row", entry, index == self.cursor))
                index += 1
        assert selected is not None

        # Scroll as little as needed; keep the heading above a group's first row.
        first = cursor_line - 1 if lines[cursor_line - 1][0] == "heading" else cursor_line
        self.top = min(self.top, first)
        self.top = max(self.top, cursor_line - height + 1)
        self.top = max(0, min(self.top, len(lines) - height))

        drawn = []
        for line in lines[self.top:self.top + height]:
            if line[0] == "gap":
                drawn.append("")
            elif line[0] == "heading":
                _, heading, count, position = line
                drawn.append(str(Line(self.paint, width).add(heading, position, bold=True)
                                 .add(f"  {count}", position)))
            else:
                drawn.append(self.row(line[1], widths, line[2], width, now))
        return drawn

    def frame(self, width: int, height: int, now: datetime) -> list[str]:
        """The whole screen: exactly `height` lines, none wider than `width`."""
        if width < MINIMUM_SIZE[0] or height < MINIMUM_SIZE[1]:
            text = f"Needs {MINIMUM_SIZE[0]}x{MINIMUM_SIZE[1]}; q quits"
            return [clip(text, width)] + [""] * (height - 1)

        header = Line(self.paint, width)
        for place, letter in enumerate("prcool"):
            header.add(letter, place / 5, bold=True)
        header.add(" ")
        for number, tab in enumerate(TABS):
            active = number == self.view
            header.add(f" {number + 1} {tab} ", 0.0 if active else 0.4, bold=active, selected=active)
        header.right(self.status(now), 0.4)

        # header, notice, list, rule, three detail lines, key help
        list_height = height - 7
        self.page = max(1, list_height - 2)
        body = self.body(width, list_height, now)
        body += [""] * (list_height - len(body))

        entry = self.selected(now)
        details = ["", "", ""]
        if entry:
            facts = [pr_name(entry), f"by @{entry.author}", ACTIONS[entry.action][0]]
            if entry.detail:
                facts.append(entry.detail)
            facts += [", ".join(entry.reasons), f"{parse_time(entry.since):%d %b %Y %H:%M}"]
            details = [str(Line(self.paint, width).add(title_of(entry), None, bold=True)),
                       str(Line(self.paint, width).add(" · ".join(facts), 0.28)),
                       str(Line(self.paint, width).add(entry.url, 0.55))]

        keys = Line(self.paint, width)
        for key, meaning in (("↑↓", "move"), ("←→", "view"), ("Enter", "open"),
                             ("r", "sync"), ("q", "quit")):
            keys.add(key, 0.0, bold=True).add(f" {meaning}  ", 0.4)
        if entry:
            keys.right(f"{self.cursor + 1}/{len(self.rows(now))}", 0.4)

        return [str(header), str(Line(self.paint, width).add(self.notice(), 1.0)), *body,
                str(Line(self.paint, width).add("─" * width, 0.45)), *details, str(keys)]

    # -- main loop

    def run(self) -> None:
        shown: tuple = ()
        with Terminal() as terminal:
            while self.running:
                # Unlike a monotonic clock, this one also counts time asleep.
                clock = time.clock_gettime(time.CLOCK_BOOTTIME)
                self.collect_sync(clock)
                if self.interval and clock >= self.next_sync:
                    self.start_sync()
                size = os.get_terminal_size(sys.stdout.fileno())
                lines = self.frame(size.columns, size.lines, datetime.now().astimezone())
                if (size, lines) != shown:
                    terminal.draw(lines)
                    shown = (size, lines)
                data = terminal.read(0.25)
                if data is None:
                    break
                for key in parse_keys(data):
                    self.handle(key)


class Terminal:
    """Full-screen mode that always gives the terminal back as it was."""

    def __enter__(self) -> Terminal:
        self.input = sys.stdin.fileno()
        self.saved = termios.tcgetattr(self.input)
        tty.setcbreak(self.input)
        settings = termios.tcgetattr(self.input)
        settings[6][termios.VSUSP] = b"\x00"  # Ctrl-Z would leave the screen broken
        termios.tcsetattr(self.input, termios.TCSANOW, settings)
        # alternate screen, hidden cursor, no line wrapping
        sys.stdout.write("\x1b[?1049h\x1b[?25l\x1b[?7l")
        sys.stdout.flush()
        return self

    def __exit__(self, *_) -> None:
        with contextlib.suppress(OSError, ValueError):
            sys.stdout.write("\x1b[?7h\x1b[?25h\x1b[?1049l")
            sys.stdout.flush()
        with contextlib.suppress(termios.error):
            termios.tcsetattr(self.input, termios.TCSADRAIN, self.saved)

    def draw(self, lines: list[str]) -> None:
        sys.stdout.write("\x1b[H" + "\r\n".join("\x1b[2K" + line for line in lines))
        sys.stdout.flush()

    def read(self, timeout: float) -> bytes | None:
        """Pressed keys, b'' if there are none, None if the terminal is gone."""
        if not select.select([self.input], [], [], timeout)[0]:
            return b""
        try:
            return os.read(self.input, 4096) or None
        except OSError:
            return None


# ------------------------------------------------------- 8. command line

def print_list(snapshot: Snapshot, view: str, paint: Painter) -> None:
    now = datetime.now().astimezone()
    for heading, entries in grouped(snapshot.entries, view, now):
        print(paint(f"{heading} ({len(entries)})", 0.0, bold=True))
        for entry in entries:
            label, _, position = ACTIONS[entry.action]
            print("  " + "  ".join((paint(f"{age(entry.since, now):>4}", 0.12),
                                    paint(pr_name(entry), 0.28), paint(label, position),
                                    paint(", ".join(entry.reasons), 0.55),
                                    paint(title_of(entry)))))
            print("        " + paint(entry.url, 0.4))
        print()
    if not snapshot.entries:
        print("Nothing needs your attention.")


def run_list(github: GitHub, path: Path, snapshot: Snapshot | None,
             paint: Painter, view: str, offline: bool) -> int:
    status = 0
    if not offline:
        try:
            snapshot = synchronise(github)
            save_state(snapshot, path)
        except (SyncError, OSError) as error:
            print(f"prcool: {clean(error)}", file=sys.stderr)
            status = 1
    if snapshot is None:
        print("prcool: there is no saved list yet", file=sys.stderr)
        return 1
    for warning in snapshot.warnings:
        print(f"prcool: list may be incomplete: {warning}", file=sys.stderr)
    if status or offline:
        print(f"prcool: saved list of {parse_time(snapshot.synced_at):%d %b %Y %H:%M}",
              file=sys.stderr)
    print_list(snapshot, view, paint)
    return status


def minutes(text: str) -> int:
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return value


def main(arguments: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="prcool", description="The GitHub pull requests that need you.")
    parser.add_argument("--by", choices=VIEWS, default="date", help="first view (default: date)")
    parser.add_argument("--list", action="store_true", help="print the list and exit")
    parser.add_argument("--offline", action="store_true",
                        help="start from the saved list and synchronise only on r")
    parser.add_argument("--interval", type=minutes, default=5, metavar="MINUTES",
                        help="time between synchronisations (default: 5)")
    parser.add_argument("--theme", choices=("dark", "light"), default="dark",
                        help="background of your terminal (default: dark)")
    parser.add_argument("--version", action="version", version=f"prcool {VERSION}")
    options = parser.parse_args(arguments)

    path = state_path()
    snapshot = load_state(path)
    github = GitHub()
    paint = Painter(colour_depth(os.environ, sys.stdout.isatty()), options.theme)

    if options.list or not (sys.stdin.isatty() and sys.stdout.isatty()):
        return run_list(github, path, snapshot, paint, options.by, options.offline)

    # Leave through Terminal.__exit__ when killed or when the window closes.
    for number in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(number, lambda received, _frame: sys.exit(128 + received))
    interval = 0 if options.offline else options.interval * 60
    with contextlib.suppress(KeyboardInterrupt):
        App(github, path, snapshot, paint, options.by, interval).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
