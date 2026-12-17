"""Tests for prcool. They need neither a network nor a GitHub account.

Run with: python -m unittest -v test_prcool
"""

import json
import os
import re
import stat
import subprocess
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import prcool

ME = "Octo"
TEAMS = {"acme/core"}
NOW = datetime(2026, 12, 17, 12, 0, tzinfo=timezone.utc)
ESCAPES = re.compile(r"\x1b\[[0-9;]*m")


def setUpModule():
    global old_zone
    old_zone = os.environ.get("TZ")
    os.environ["TZ"] = "UTC"
    time.tzset()


def tearDownModule():
    if old_zone is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = old_zone
    time.tzset()


def user(login):
    return {"__typename": "User", "login": login}


def team(slug):
    return {"__typename": "Team", "combinedSlug": slug}


def request(reviewer, owner=False):
    return {"asCodeOwner": owner, "requestedReviewer": reviewer}


def review(login, state, oid="new", when="2026-12-10T10:00:00Z"):
    return {"state": state, "submittedAt": when, "author": {"login": login},
            "commit": {"oid": oid}}


def thread(login, resolved=False, when="2026-12-11T10:00:00Z"):
    return {"isResolved": resolved,
            "comments": {"nodes": [{"createdAt": when, "author": {"login": login}}]}}


def pull(number=1, author="alice", requests=(), reviews=(), threads=(), events=(),
         checks="SUCCESS", **fields):
    rollup = {"state": checks} if checks else None
    return {
        "id": f"id{number}", "number": number, "title": f"Change {number}",
        "url": f"https://github.com/acme/app/pull/{number}", "isDraft": False,
        "updatedAt": "2026-12-16T10:00:00Z", "headRefOid": "new",
        "author": {"login": author}, "repository": {"nameWithOwner": "acme/app"},
        "reviewRequests": {"nodes": list(requests)},
        "latestOpinionatedReviews": {"nodes": list(reviews)},
        "reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": None},
                          "nodes": list(threads)},
        "timelineItems": {"nodes": list(events)},
        "commits": {"nodes": [{"commit": {"committedDate": "2026-12-12T10:00:00Z",
                                          "statusCheckRollup": rollup}}]},
        "mergeable": "MERGEABLE", "isInMergeQueue": False, "reviewDecision": None,
        "autoMergeRequest": None, **fields,
    }


class FakeGitHub(prcool.GitHub):
    """Answers searches from a table: first search term -> pull requests."""

    def __init__(self, answers):
        self.answers = answers
        self.pauses = 0

    def graphql(self, query, variables):
        return {"viewer": {"login": ME}}, []

    def teams(self):
        return TEAMS, []

    def search(self, terms, fields):
        return self.answers.get(terms.split()[0].split(":")[0], []), []

    def pause(self, seconds):
        self.pauses += 1


def entry(number=1, action="review", reasons=(prcool.PERSONAL,), repo="acme/app",
          since="2026-12-17T09:00:00Z", title="A title"):
    return prcool.Entry(repo, number, title, f"https://github.com/{repo}/pull/{number}",
                        "alice", False, action, tuple(reasons), since)


def snapshot(*entries):
    return prcool.Snapshot(ME, "2026-12-17T11:00:00Z", tuple(entries))


class ReviewReasons(unittest.TestCase):
    def reasons(self, *requests):
        return prcool.review_entry(pull(requests=requests), ME, TEAMS).reasons

    def test_personal_code_owner(self):
        self.assertEqual(self.reasons(request(user("octo"), owner=True)), ("code owner",))

    def test_personal_request(self):
        self.assertEqual(self.reasons(request(user(ME))), ("requested personally",))

    def test_team(self):
        self.assertEqual(self.reasons(request(team("acme/core"), owner=True)),
                         ("code owner via @acme/core",))
        self.assertEqual(self.reasons(request(team("Acme/core"))),
                         ("requested via @Acme/core",))

    def test_both_ways_at_once(self):
        self.assertEqual(
            self.reasons(request(user(ME)), request(team("acme/core"), owner=True)),
            ("code owner via @acme/core", "requested personally"))

    def test_requests_to_others_are_not_reasons(self):
        self.assertEqual(
            self.reasons(request(user(ME)), request(user("bob"), owner=True),
                         request(team("acme/docs"))),
            ("requested personally",))

    def test_inherited_team(self):
        self.assertEqual(self.reasons(request(team("acme/everyone"))),
                         ("requested via @acme/everyone",))

    def test_hidden_source(self):
        self.assertEqual(self.reasons(request(None)), ("requested via a team",))
        self.assertEqual(self.reasons(), (prcool.HIDDEN,))

    def test_date_is_that_of_my_latest_request(self):
        events = [
            {"createdAt": "2026-12-01T10:00:00Z", "requestedReviewer": user(ME)},
            {"createdAt": "2026-12-05T10:00:00Z", "requestedReviewer": user(ME)},
            {"createdAt": "2026-12-09T10:00:00Z", "requestedReviewer": user("bob")}]
        pr = pull(requests=[request(user(ME))], events=events)
        self.assertEqual(prcool.review_entry(pr, ME, TEAMS).since, "2026-12-05T10:00:00Z")


class Rereview(unittest.TestCase):
    def test_new_commits_after_my_objection(self):
        pr = pull(reviews=[review(ME, "CHANGES_REQUESTED", oid="old")])
        found = prcool.rereview_entry(pr, ME)
        self.assertEqual((found.action, found.reasons), ("rereview", ("earlier reviewer",)))
        self.assertEqual(found.since, "2026-12-12T10:00:00Z")

    def test_nothing_new_or_not_mine(self):
        for opinion in (review(ME, "CHANGES_REQUESTED"), review(ME, "APPROVED", oid="old"),
                        review("bob", "CHANGES_REQUESTED", oid="old")):
            self.assertIsNone(prcool.rereview_entry(pull(reviews=[opinion]), ME))


class OwnPullRequests(unittest.TestCase):
    def actions(self, **fields):
        found = prcool.state_entries(pull(author=ME, **fields), ME, prcool.AUTHOR)
        return [item.action for item in found]

    def test_changes_requested(self):
        self.assertEqual(self.actions(reviews=[review("bob", "CHANGES_REQUESTED")]), ["changes"])

    def test_not_my_turn_after_asking_again(self):
        self.assertEqual(self.actions(reviews=[review("bob", "CHANGES_REQUESTED")],
                                      requests=[request(user("Bob"))]), [])

    def test_threads(self):
        self.assertEqual(self.actions(threads=[thread("bob")]), ["comments"])
        self.assertEqual(self.actions(threads=[thread(ME), thread("bob", resolved=True)]), [])

    def test_conflict_and_checks(self):
        self.assertEqual(self.actions(mergeable="CONFLICTING", checks="FAILURE"),
                         ["conflict", "checks"])

    def test_draft_hides_conflict_and_checks(self):
        self.assertEqual(self.actions(mergeable="CONFLICTING", checks="FAILURE", isDraft=True), [])

    def test_ready_to_merge(self):
        approved = [review("bob", "APPROVED")]
        self.assertEqual(self.actions(reviews=approved), ["merge"])
        self.assertEqual(self.actions(reviews=approved, checks=None), ["merge"])

    def test_not_ready_to_merge(self):
        approved = [review("bob", "APPROVED")]
        for fields in ({"checks": "PENDING"}, {"mergeable": "UNKNOWN"}, {"isInMergeQueue": True},
                       {"autoMergeRequest": {"enabledAt": "2026-12-10T10:00:00Z"}},
                       {"reviewDecision": "REVIEW_REQUIRED"}, {"threads": [thread(ME)]},
                       {"isDraft": True}):
            with self.subTest(fields):
                self.assertEqual(self.actions(reviews=approved, **fields), [])


class Synchronise(unittest.TestCase):
    def test_every_source(self):
        github = FakeGitHub({
            "review-requested": [pull(1, requests=[request(user(ME), owner=True)])],
            "reviewed-by": [pull(1, reviews=[review(ME, "CHANGES_REQUESTED", oid="old")]),
                            pull(2, reviews=[review(ME, "CHANGES_REQUESTED", oid="old")])],
            "author": [pull(3, author=ME, checks="ERROR")],
            "assignee": [pull(4), pull(1)],
            "mentions": [pull(5), pull(4)],
        })
        found = prcool.synchronise(github)
        self.assertEqual([(item.number, item.action) for item in found.entries],
                         [(1, "review"), (2, "rereview"), (3, "checks"),
                          (4, "assigned"), (5, "mention")])

    def test_asks_again_while_mergeability_is_unknown(self):
        github = FakeGitHub({"author": [pull(1, author=ME, mergeable="UNKNOWN")]})
        prcool.synchronise(github)
        self.assertEqual(github.pauses, 1)

    def test_unknown_answer_becomes_a_sync_error(self):
        with self.assertRaises(prcool.SyncError):
            prcool.synchronise(FakeGitHub({"author": [{"url": "https://x"}]}))


class GhClient(unittest.TestCase):
    def call(self, stdout="", stderr="", code=0):
        process = subprocess.CompletedProcess([], code, stdout, stderr)
        with mock.patch("prcool.subprocess.run", return_value=process):
            return prcool.GitHub().graphql("query", {})

    def test_partial_answer_gives_a_warning(self):
        answer = {"data": {"search": {}}, "errors": [{"message": "SAML\x1b[31m needed"}]}
        data, warnings = self.call(json.dumps(answer), "gh: SAML", 1)
        self.assertEqual(data, {"search": {}})
        self.assertEqual(warnings, ["SAML[31m needed"])

    def test_failures(self):
        for arguments, text in ((("", "error connecting to api.github.com", 1), "connecting"),
                                (("", "", 4), "gh auth login"),
                                (("", "gh: Bad credentials (HTTP 401)", 1), "gh auth login"),
                                (("not json", "", 0), "no answer")):
            with self.subTest(text), self.assertRaisesRegex(prcool.SyncError, text):
                self.call(*arguments)

    def test_gh_missing(self):
        with mock.patch("prcool.subprocess.run", side_effect=FileNotFoundError):
            with self.assertRaisesRegex(prcool.SyncError, "not installed"):
                prcool.GitHub().graphql("query", {})

    def test_search_reads_all_pages_once(self):
        def page(cursor, more, *numbers):
            return {"search": {"issueCount": 3, "nodes": [pull(n) for n in numbers],
                               "pageInfo": {"hasNextPage": more, "endCursor": cursor}}}, []
        github = prcool.GitHub()
        with mock.patch.object(github, "graphql",
                               side_effect=[page("a", True, 1, 2), page("b", False, 2, 3)]):
            found, _ = github.search("author:octo", "url")
        self.assertEqual([pr["number"] for pr in found], [1, 2, 3])

    def test_threads_beyond_the_first_page(self):
        pr = pull(threads=[thread(ME)])
        pr["reviewThreads"]["pageInfo"] = {"hasNextPage": True, "endCursor": "a"}
        answer = {"node": {"reviewThreads": {"pageInfo": {"hasNextPage": False, "endCursor": "b"},
                                             "nodes": [thread("bob")]}}}
        github = prcool.GitHub()
        with mock.patch.object(github, "graphql", return_value=(answer, [])):
            github.load_all_threads(pr)
        self.assertEqual(len(pr["reviewThreads"]["nodes"]), 2)


class SavedState(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "prcool" / "state.json"

    def test_round_trip(self):
        original = snapshot(entry(title="Größe 漢字"), entry(2, "merge", ("author",)))
        prcool.save_state(original, self.path)
        self.assertEqual(prcool.load_state(self.path), original)
        self.assertEqual(stat.S_IMODE(self.path.stat().st_mode), 0o600)
        self.assertEqual(os.listdir(self.path.parent), ["state.json"])

    def test_unusable_files_are_ignored(self):
        self.assertIsNone(prcool.load_state(self.path))
        self.path.parent.mkdir()
        for text in ("", "{", "[]", "{}", '{"format": 99}', '{"format": 1, "entries": [{}]}'):
            with self.subTest(text):
                self.path.write_text(text, encoding="utf-8")
                self.assertIsNone(prcool.load_state(self.path))

    def test_failed_save_keeps_the_old_state(self):
        original = snapshot(entry())
        prcool.save_state(original, self.path)
        with mock.patch("prcool.os.replace", side_effect=OSError):
            with self.assertRaises(OSError):
                prcool.save_state(snapshot(), self.path)
        self.assertEqual(prcool.load_state(self.path), original)
        self.assertEqual(os.listdir(self.path.parent), ["state.json"])


class Grouping(unittest.TestCase):
    def groups(self, view, *entries):
        return [(heading, [item.number for item in items])
                for heading, items in prcool.grouped(entries, view, NOW)]

    def test_date(self):
        dates = ("2026-11-20", "2026-12-17", "2026-12-16", "2026-12-14", "2026-12-02")
        entries = [entry(n, since=f"{day}T08:00:00Z") for n, day in enumerate(dates)]
        self.assertEqual(self.groups("date", *entries), [
            ("Today", [1]), ("Yesterday", [2]), ("Monday 14 December", [3]),
            ("Earlier in December 2026", [4]), ("November 2026", [0])])

    def test_repo(self):
        self.assertEqual(self.groups("repo", entry(1, repo="b/b"), entry(2, repo="A/a")),
                         [("A/a", [2]), ("b/b", [1])])

    def test_action(self):
        self.assertEqual(self.groups("action", entry(1, "merge"), entry(2, "review")),
                         [("Review requested", [2]), ("Ready to merge", [1])])

    def test_why_lists_an_entry_under_each_reason(self):
        both = entry(1, reasons=("code owner via @acme/core", "requested personally"))
        self.assertEqual(self.groups("why", both, entry(2, "merge", ("author",))),
                         [("Code owner via @acme/core", [1]), ("Requested personally", [1]),
                          ("Author", [2])])


class Text(unittest.TestCase):
    def test_titles_cannot_control_the_terminal(self):
        self.assertEqual(prcool.clean("a\x1b]0;x\x07b\u202ec\n d"), "a]0;xbc d")

    def test_only_https_addresses_are_kept(self):
        pr = pull(url="file:///etc/passwd")
        self.assertEqual(prcool.make_entry(pr, "review", ["author"], "").url, "")

    def test_fit_counts_cells(self):
        for text in ("short", "a much longer text", "漢字漢字漢字", "e\u0301" * 12):
            for width in range(0, 12):
                self.assertEqual(prcool.text_width(prcool.fit(text, width)), width)


class Colours(unittest.TestCase):
    def test_palette_ends_and_middle(self):
        self.assertEqual(prcool.kcool(0), (33, 255, 255))
        self.assertEqual(prcool.kcool(0.5), (86, 88, 208))
        self.assertEqual(prcool.kcool(1), (227, 0, 231))

    def test_every_colour_is_readable(self):
        for theme in ("dark", "light"):
            paint = prcool.Painter(24, theme)
            for selected, background in ((False, paint.background), (True, paint.selection)):
                for position in [None, *(step / 20 for step in range(21))]:
                    ink = paint.ink(position, selected)
                    self.assertGreaterEqual(prcool.contrast(ink, background),
                                            prcool.MINIMUM_CONTRAST)

    def test_depth(self):
        self.assertEqual(prcool.colour_depth({"COLORTERM": "truecolor"}, True), 24)
        self.assertEqual(prcool.colour_depth({"TERM": "alacritty"}, True), 8)
        self.assertEqual(prcool.colour_depth({"TERM": "dumb"}, True), 0)
        self.assertEqual(prcool.colour_depth({"COLORTERM": "truecolor"}, False), 0)
        self.assertEqual(
            prcool.colour_depth({"COLORTERM": "truecolor", "NO_COLOR": "1"}, True), 0)


class Interface(unittest.TestCase):
    def app(self, state, depth=24):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return prcool.App(FakeGitHub({}), Path(directory.name) / "state.json", state,
                          prcool.Painter(depth), "date", 300)

    def many(self):
        return snapshot(*(entry(n, action, (prcool.PERSONAL, "code owner via @acme/core"),
                                repo=f"organisation/repository-{n % 3}", title="漢字 title " * 9)
                          for n, action in enumerate(prcool.ACTION_ORDER * 4)))

    def test_every_frame_fits_the_screen(self):
        for state in (None, snapshot(), self.many()):
            app = self.app(state)
            for size in ((10, 3), (40, 12), (57, 20), (80, 24), (200, 60)):
                for view in range(4):
                    app.view = view
                    for cursor in (0, 17, 999):
                        app.cursor = cursor
                        lines = app.frame(*size, NOW)
                        self.assertEqual(len(lines), size[1])
                        for line in lines:
                            self.assertLessEqual(
                                prcool.text_width(ESCAPES.sub("", line)), size[0])

    def test_selected_row_is_visible(self):
        app = self.app(self.many(), depth=0)
        for cursor in (0, 35, 12, 1):
            app.cursor = cursor
            self.assertTrue(any("▸" in line for line in app.frame(80, 14, NOW)))

    def test_selection_survives_a_change_of_view(self):
        app = self.app(self.many())
        app.handle("down")
        app.handle("down")
        now = datetime.now().astimezone()
        before = app.selected(now)
        app.handle("view 1")
        self.assertEqual(app.selected(now), before)

    def test_failed_sync_keeps_the_list(self):
        state = snapshot(entry())
        app = self.app(state)
        app.syncing = True
        app.results.put(prcool.SyncError("offline"))
        app.collect_sync(1000.0)
        self.assertIs(app.snapshot, state)
        self.assertIn("offline", app.notice())
        self.assertEqual(app.next_sync, 1060.0)

    def test_finished_sync_is_saved(self):
        app = self.app(None)
        app.syncing = True
        app.results.put(snapshot(entry()))
        app.collect_sync(1000.0)
        self.assertEqual(prcool.load_state(app.path), app.snapshot)
        self.assertEqual(app.next_sync, 1300.0)

    def test_keys(self):
        self.assertEqual(prcool.parse_keys(b"j\x1b[A\x1b[1;5Cq\x1b[6~\r3"),
                         ["down", "up", "quit", "page down", "open", "view 2"])
        self.assertEqual(prcool.parse_keys(b"\x1b"), [])


if __name__ == "__main__":
    unittest.main()
