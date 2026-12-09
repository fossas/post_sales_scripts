"""Offline tests for revision_compare.py (no FOSSA token or network needed).

Run from this directory:  python3 -m unittest -v test_revision_compare
"""

import argparse
import contextlib
import csv
import io
import json
import os
import re
import sys
import tempfile
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import revision_compare as rc  # noqa: E402


def dep(locator, licenses=("MIT",), depth=1):
    return {"locator": locator, "licenses": list(licenses), "depth": depth, "title": locator}


def vuln(cve, package, version, severity="high"):
    return {
        "category": "vulnerability", "type": "vulnerability", "cve": cve,
        "vulnId": f"{cve}_{package}", "title": cve, "severity": severity,
        "source": {"id": f"{package}${version}", "name": package, "version": version},
        "depths": {"direct": 1, "deep": 0}, "url": f"https://app.fossa.com/issues/{cve}/{version}",
    }


def revision(locator, created, resolved=True):
    return {"locator": locator, "createdAt": created, "resolved": resolved}


def read_text(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def write_text(path, text):
    with open(path, "w", encoding="utf-8") as f:
        f.write(text)


def read_csv(path):
    with open(path, newline="", encoding="utf-8") as f:
        return list(csv.DictReader(f))


def run_main(argv):
    """Run main() quietly; return its exit code (0 when it returns normally)."""
    return run_main_stderr(argv)[0]


def run_main_stderr(argv):
    """Run main() quietly; return its exit code and what it printed to stderr."""
    err = io.StringIO()
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(err):
        try:
            rc.main(argv)
        except SystemExit as e:
            return (1 if isinstance(e.code, str) else (e.code or 0)), err.getvalue()
    return 0, err.getvalue()


def failing_once(results, error=None):
    """A get_dependencies stub: results maps locator -> list; a locator in `error` raises on its first
    call only (later calls return its entry), so a second fetch would give a different answer."""
    failed = set()

    def fetch(loc):
        if loc in (error or ()) and loc not in failed:
            failed.add(loc)
            raise rc.requests.ConnectionError("down")
        return results[loc]
    return fetch


class ArgsMixin:
    def setUp(self):
        rc.args = argparse.Namespace(include_unchanged=False, issues=False, summary=False,
                                     start=None, end=None)
        rc.project_titles.clear()
        rc.project_branches.clear()


class ComponentDiffTest(ArgsMixin, unittest.TestCase):
    def test_version_change_is_updated(self):
        rows = rc.diff(rc.index([dep("npm+a$1")]), rc.index([dep("npm+a$2")]))
        self.assertEqual([r["change"] for r in rows], ["updated"])

    def test_added_and_removed(self):
        rows = rc.diff(rc.index([dep("npm+a$1")]), rc.index([dep("npm+b$1")]))
        self.assertEqual(sorted((r["change"], r["package"]) for r in rows),
                         [("added", "npm+b"), ("removed", "npm+a")])

    def test_pinned_plus_moving_version_is_updated(self):
        # A lockfile keeping a pinned 1.35.0 next to a moving 1.43.x: the moving one is an update.
        old = rc.index([dep("pip+boto3$1.35.0"), dep("pip+boto3$1.43.15")])
        new = rc.index([dep("pip+boto3$1.35.0"), dep("pip+boto3$1.43.21")])
        rows = rc.diff(old, new)
        self.assertEqual([(r["change"], r["from_version"], r["to_version"]) for r in rows],
                         [("updated", "1.43.15", "1.43.21")])

    def test_extra_co_installed_version_is_added(self):
        old = rc.index([dep("pip+pyjwt$2.13.0")])
        new = rc.index([dep("pip+pyjwt$2.10.1"), dep("pip+pyjwt$2.13.0")])
        rows = rc.diff(old, new)
        self.assertEqual([(r["change"], r["from_version"], r["to_version"]) for r in rows],
                         [("added", "", "2.10.1")])

    def test_component_versions_accounted_for_exactly_once(self):
        rc.args.include_unchanged = True
        cases = [(("1", "2", "10"), ("2", "3")), (("1",), ("1", "2", "3")), (("4", "5"), ())]
        for old_versions, new_versions in cases:
            with self.subTest(old=old_versions, new=new_versions):
                rows = rc.diff(rc.index([dep(f"npm+a${v}") for v in old_versions]),
                               rc.index([dep(f"npm+a${v}") for v in new_versions]))
                self.assertEqual(sorted(r["from_version"] for r in rows if r["from_version"]), sorted(old_versions))
                self.assertEqual(sorted(r["to_version"] for r in rows if r["to_version"]), sorted(new_versions))

    def test_versionless_locator_next_to_a_versioned_one(self):
        # A versionless locator is indexed under the version '': it must match itself, not crash.
        old = rc.index([dep("mvn+g:a"), dep("mvn+g:a$1")])
        new = rc.index([dep("mvn+g:a"), dep("mvn+g:a$2")])
        self.assertEqual([(r["change"], r["from_version"], r["to_version"]) for r in rc.diff(old, new)],
                         [("updated", "1", "2")])
        rc.args.include_unchanged = True
        self.assertEqual(sorted((r["change"], r["from_version"], r["to_version"]) for r in rc.diff(old, new)),
                         [("unchanged", "", ""), ("updated", "1", "2")])
        rows = rc.diff(rc.index([dep("mvn+g:a"), dep("mvn+g:a$1")]), rc.index([dep("mvn+g:a$1")]))
        self.assertEqual([(r["change"], r["from_version"], r["to_version"]) for r in rows if r["change"] != "unchanged"],
                         [("removed", "", "")])

    def test_co_installed_versions_matched_by_version(self):
        old = rc.index([dep("npm+lodash$4.17.20"), dep("npm+lodash$3.10.1", depth=2)])
        new = rc.index([dep("npm+lodash$4.17.20")])
        rows = rc.diff(old, new)
        self.assertEqual([(r["change"], r["from_version"]) for r in rows], [("removed", "3.10.1")])


class IssueDiffTest(ArgsMixin, unittest.TestCase):
    def diff(self, old, new):
        return rc.diff_issues(rc.index_issues(old), rc.index_issues(new))

    def test_new_fixed_and_carried_over(self):
        old = [vuln("CVE-1", "mvn+g:jackson", "2.15.2"), vuln("CVE-2", "mvn+g:guava", "32.1.3")]
        new = [vuln("CVE-1", "mvn+g:jackson", "2.17.2"), vuln("CVE-3", "mvn+g:httpcore", "5.2.4")]
        rows = {r["issue"]: r for r in self.diff(old, new)}
        self.assertEqual(rows["CVE-1"]["change"], "carried_over")
        self.assertEqual((rows["CVE-1"]["from_version"], rows["CVE-1"]["to_version"]), ("2.15.2", "2.17.2"))
        self.assertEqual(rows["CVE-2"]["change"], "fixed")
        self.assertEqual(rows["CVE-3"]["change"], "new")

    def test_same_version_is_unchanged_only_when_requested(self):
        old, new = [vuln("CVE-1", "mvn+g:a", "1")], [vuln("CVE-1", "mvn+g:a", "1")]
        self.assertEqual(self.diff(old, new), [])
        rc.args.include_unchanged = True
        self.assertEqual([r["change"] for r in self.diff(old, new)], ["unchanged"])

    def test_unequal_version_counts(self):
        # Shared versions match first, the rest pair in version order, leftovers are fixed/new.
        rc.args.include_unchanged = True
        old = [vuln("CVE-1", "npm+a", v) for v in ("1", "2", "10")]
        new = [vuln("CVE-1", "npm+a", v) for v in ("2", "3")]
        rows = sorted((r["change"], r["from_version"], r["to_version"]) for r in self.diff(old, new))
        self.assertEqual(rows, [("carried_over", "1", "3"), ("fixed", "10", ""), ("unchanged", "2", "2")])

    def test_same_cve_on_two_packages_is_independent(self):
        old = [vuln("CVE-1", "npm+a", "1"), vuln("CVE-1", "npm+b", "1")]
        new = [vuln("CVE-1", "npm+a", "2")]
        rows = sorted((r["package"], r["change"]) for r in self.diff(old, new))
        self.assertEqual(rows, [("npm+a", "carried_over"), ("npm+b", "fixed")])

    def test_every_version_accounted_for_exactly_once(self):
        rc.args.include_unchanged = True
        cases = [(("1", "2", "10"), ("2", "3")), (("1",), ("1", "2", "3")), (("4", "5"), ()), ((), ("7",))]
        for old_versions, new_versions in cases:
            with self.subTest(old=old_versions, new=new_versions):
                rows = self.diff([vuln("CVE-1", "npm+a", v) for v in old_versions],
                                 [vuln("CVE-1", "npm+a", v) for v in new_versions])
                self.assertEqual(sorted(r["from_version"] for r in rows if r["from_version"]), sorted(old_versions))
                self.assertEqual(sorted(r["to_version"] for r in rows if r["to_version"]), sorted(new_versions))

    def test_versions_pair_in_natural_order(self):
        old = [vuln("CVE-1", "npm+a", v) for v in ("9", "10")]
        new = [vuln("CVE-1", "npm+a", "11")]
        rows = sorted((r["change"], r["from_version"], r["to_version"]) for r in self.diff(old, new))
        self.assertEqual(rows, [("carried_over", "9", "11"), ("fixed", "10", "")])

    def test_version_key_is_stable_and_ascii_only(self):
        self.assertEqual(sorted(["10", "9", "2.10.0", "2.9.1"], key=rc.version_key),
                         ["2.9.1", "2.10.0", "9", "10"])
        self.assertEqual(sorted(["1.00", "1.0"], key=rc.version_key), ["1.0", "1.00"])
        self.assertEqual(sorted(["1²", "1a"], key=rc.version_key), ["1a", "1²"])  # no crash on "²"

    def test_rows_sorted_by_change_then_severity(self):
        new = [vuln("CVE-L", "npm+a", "1", "low"), vuln("CVE-C", "npm+b", "1", "critical")]
        self.assertEqual([r["issue"] for r in self.diff([], new)], ["CVE-C", "CVE-L"])


class OncePerProjectKeyTest(ArgsMixin, unittest.TestCase):
    def test_different_license_transitions_stay_apart(self):
        row = {"project": "custom+1/p", "package": "npm+a", "change": "license_changed",
               "from_version": "1", "to_version": "1", "from_licenses": "MIT"}
        rows = [{**row, "branch": "main", "to_licenses": "Apache-2.0"},
                {**row, "branch": "dev", "to_licenses": "GPL-3.0"},
                {**row, "branch": "rel", "to_licenses": "Apache-2.0"}]
        once = rc.once_per_project(rows, rc.COMPONENT_ONCE_KEY)
        self.assertEqual([(r["to_licenses"], r["branches"]) for r in once],
                         [("Apache-2.0", ["main", "rel"]), ("GPL-3.0", ["dev"])])

    def test_licensing_issues_for_different_licenses_stay_apart(self):
        row = {"project": "custom+1/p", "category": "licensing", "issue": "policy_conflict", "package": "npm+a",
               "change": "new", "from_version": "", "to_version": "1"}
        rows = [{**row, "branch": "main", "title": "GPL-3.0"}, {**row, "branch": "main", "title": "AGPL-3.0"},
                {**row, "branch": "dev", "title": "GPL-3.0"}]
        once = rc.once_per_project(rows, rc.ISSUE_ONCE_KEY)
        self.assertEqual([(r["title"], r["branches"]) for r in once],
                         [("GPL-3.0", ["main", "dev"]), ("AGPL-3.0", ["main"])])


class FetchTest(ArgsMixin, unittest.TestCase):
    def test_http_202_raises_not_ready(self):
        resp = mock.Mock(status_code=202, text="{}")
        resp.json.return_value = {"issues": [], "message": "Build in progress"}
        with mock.patch.object(rc._session, "get", return_value=resp):
            with self.assertRaises(rc.NotReady):
                rc.fossa_get("/v2/issues")

    def test_short_dependency_list_is_rejected(self):
        with mock.patch.object(rc, "fetch_dependencies", return_value=([dep("npm+a$1")], 5)), \
                mock.patch.object(rc.time, "sleep"), \
                contextlib.redirect_stderr(io.StringIO()):
            self.assertIsNone(rc.get_dependencies("p$x"))

    def test_empty_dependency_list_accepted_after_retries(self):
        with mock.patch.object(rc, "fetch_dependencies", return_value=([], 0)) as fetch, \
                mock.patch.object(rc.time, "sleep"):
            self.assertEqual(rc.get_dependencies("p$x"), [])
        self.assertEqual(fetch.call_count, 3)


class EscapingTest(ArgsMixin, unittest.TestCase):
    def test_csv_safe(self):
        self.assertEqual([rc.csv_safe(v) for v in ("=cmd", "+1", "-2", "@scope/p", "main", 3)],
                         ["'=cmd", "'+1", "'-2", "'@scope/p", "main", 3])

    def test_markdown_link_text(self):
        self.assertEqual(rc.md_link_text("Payments API"), "Payments API")
        escaped = rc.md_link_text("a ] b [x](https://evil) <b>")
        self.assertNotIn("](", escaped.replace("\\]", "").replace("\\(", ""))
        self.assertEqual(escaped, r"a \] b \[x\]\(https://evil\) \<b\>")

    def test_html_payload_cannot_close_the_script(self):
        rc.project_titles["custom+1/p"] = "</script><!--<script>alert(1)</script>"
        comparison = {"project": "custom+1/p", "branch": "main", "from_revision": "custom+1/p$a",
                      "to_revision": "custom+1/p$b", "from_date": "2026-12-01T00:00:00Z",
                      "to_date": "2026-12-02T00:00:00Z", "rows": [], "counts": {}}
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "r.html")
            rc.write_html(path, [comparison], [], [])
            html = read_text(path)
        script = html.split("const DATA = ", 1)[1].split("\n", 1)[0]
        self.assertNotIn("<", script)
        data = json.loads(script.rstrip(";"))
        self.assertEqual(data["projects"][0]["title"], "</script><!--<script>alert(1)</script>")


class MainOutputTest(ArgsMixin, unittest.TestCase):
    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        revs = {"branch:main": [revision("custom+1/p$a", "2026-12-01T00:00:00Z"),
                                revision("custom+1/p$b", "2026-12-02T00:00:00Z")]}
        deps = {"custom+1/p$a": [dep("npm+a$1")], "custom+1/p$b": [dep("npm+a$2")]}
        self.patches = [
            mock.patch.object(rc, "load_api_key", return_value="k"),
            mock.patch.object(rc, "lookup_project_title", return_value=None),
            mock.patch.object(rc, "get_revisions", return_value=revs),
            mock.patch.object(rc, "get_dependencies", side_effect=lambda loc: deps[loc]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def path(self, *parts):
        return os.path.join(self.dir, *parts)

    def test_unresolved_revision_is_bridged(self):
        revs = {"branch:main": [revision("custom+1/p$a", "2026-12-01T00:00:00Z"),
                                revision("custom+1/p$x", "2026-12-01T12:00:00Z", resolved=False),
                                revision("custom+1/p$b", "2026-12-02T00:00:00Z")]}
        with mock.patch.object(rc, "get_revisions", return_value=revs):
            self.assertEqual(run_main(["--project", "custom+1/p", "--csv", self.path("o.csv")]), 0)
        rows = read_csv(self.path("o.csv"))
        self.assertEqual([(r["from_revision"], r["to_revision"]) for r in rows],
                         [("custom+1/p$a", "custom+1/p$b")])

    def test_all_failures_keep_existing_reports(self):
        write_text(self.path("o.csv"), "EXISTING")
        with mock.patch.object(rc, "get_revisions", side_effect=rc.requests.ConnectionError("down")):
            code = run_main(["--project", "custom+1/p", "--csv", self.path("o.csv")])
        self.assertNotEqual(code, 0)
        self.assertEqual(read_text(self.path("o.csv")), "EXISTING")

    def test_issue_csv_kept_when_every_issue_fetch_fails(self):
        write_text(self.path("i.csv"), "EXISTING")
        with mock.patch.object(rc, "get_issues", side_effect=rc.NotReady("building")):
            code = run_main(["--project", "custom+1/p", "--csv", self.path("o.csv"),
                             "--issues-csv", self.path("i.csv")])
        self.assertNotEqual(code, 0)
        self.assertEqual(read_text(self.path("i.csv")), "EXISTING")
        self.assertEqual(len(read_csv(self.path("o.csv"))), 1)  # components still written

    def test_issue_csv_written_when_issues_fetched(self):
        issues = {"custom+1/p$a": [vuln("CVE-1", "npm+a", "1")], "custom+1/p$b": []}
        with mock.patch.object(rc, "get_issues", side_effect=lambda loc: issues[loc]):
            code = run_main(["--project", "custom+1/p", "--issues-csv", self.path("i.csv")])
        self.assertEqual(code, 0)
        rows = read_csv(self.path("i.csv"))
        self.assertEqual([(r["issue"], r["change"]) for r in rows], [("CVE-1", "fixed")])

    def test_default_branch_only_compares_that_branch(self):
        # Real get_revisions over a stubbed API response with two branches; only "main" is compared.
        data = {"branch": {"main": [revision("custom+1/p$a", "2026-12-01T00:00:00Z"),
                                    revision("custom+1/p$b", "2026-12-02T00:00:00Z")],
                           "feature/x": [revision("custom+1/p$a", "2026-12-01T00:00:00Z"),
                                         revision("custom+1/p$c", "2026-12-03T00:00:00Z")]}}
        deps = {"custom+1/p$a": [dep("npm+a$1")], "custom+1/p$b": [dep("npm+a$2")], "custom+1/p$c": [dep("npm+a$3")]}
        self.patches[2].stop()  # un-stub get_revisions
        try:
            with mock.patch.object(rc, "fossa_get", return_value=data), \
                    mock.patch.object(rc, "get_dependencies", side_effect=lambda loc: deps[loc]), \
                    mock.patch.object(rc, "lookup_project_branch", return_value="main"):
                code = run_main(["--project", "custom+1/p", "--default-branch", "--csv", self.path("o.csv")])
        finally:
            self.patches[2].start()
        self.assertEqual(code, 0)
        rows = read_csv(self.path("o.csv"))
        self.assertEqual({(r["branch"], r["to_revision"]) for r in rows}, {("main", "custom+1/p$b")})

    def test_default_branch_unknown_is_listed_not_compared(self):
        with mock.patch.object(rc, "lookup_project_branch", return_value=None):
            code = run_main(["--project", "custom+1/p", "--default-branch", "--markdown", self.path("r.md")])
        self.assertEqual(code, 0)
        self.assertIn("default branch unknown", read_text(self.path("r.md")))

    def test_failed_default_branch_lookup_is_a_failure(self):
        # A failed request is not "no default branch": nothing compared because of it, so nothing written.
        write_text(self.path("o.csv"), "EXISTING")
        for option in (["--default-branch"], ["--max-branches", "2"]):
            with self.subTest(option=option), \
                    mock.patch.object(rc, "fossa_get", side_effect=rc.requests.ConnectionError("timeout")), \
                    mock.patch.object(rc, "get_revisions") as get_revs:
                code, err = run_main_stderr(["--project", "custom+1/p", *option, "--csv", self.path("o.csv")])
                self.assertNotEqual(code, 0)
                self.assertEqual(get_revs.call_count, 0)
                self.assertIn("could not look up the default branch", err)
                self.assertEqual(read_text(self.path("o.csv")), "EXISTING")

    def test_default_branch_and_branch_are_exclusive(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            rc.parse_args(["--project", "p", "--csv", "x", "--default-branch", "--branch", "main"])

    def test_uncertain_issue_baseline_is_reported_and_flagged(self):
        # Same component version on both sides, no issues before, issues now: the older scan may have
        # no issue data in FOSSA, or it was clean. The issues are reported, the comparison flagged.
        issues = {"custom+1/p$a": [], "custom+1/p$b": [vuln("CVE-1", "npm+a", "1"), vuln("CVE-2", "npm+b", "1")]}
        deps = {"custom+1/p$a": [dep("npm+a$1")], "custom+1/p$b": [dep("npm+a$1"), dep("npm+b$1")]}
        with mock.patch.object(rc, "get_issues", side_effect=lambda loc: issues[loc]), \
                mock.patch.object(rc, "get_dependencies", side_effect=lambda loc: deps[loc]):
            code = run_main(["--project", "custom+1/p", "--issues-csv", self.path("i.csv"),
                             "--markdown", self.path("r.md"), "--html", self.path("r.html"),
                             "--output-dir", self.path("out")])
        self.assertEqual(code, 0)
        self.assertEqual(sorted((r["issue"], r["change"]) for r in read_csv(self.path("i.csv"))),
                         [("CVE-1", "new"), ("CVE-2", "new")])
        md = read_text(self.path("r.md"))
        self.assertIn("a → b: issue baseline uncertain: older scan a has no issues in FOSSA; "
                      "'new' issues may already have existed", md.split("## Notes")[1])
        self.assertNotIn("## Not compared", md)
        self.assertIn("_Issue baseline uncertain: the older scan `a` has no issues in FOSSA", md)
        self.assertIn("· issues +2 new · issue baseline uncertain", md)
        _, data = html_data(self.path("r.html"))
        self.assertEqual([c.get("issue_baseline_uncertain") for c in data["comparisons"]], [True])
        self.assertEqual(data["meta"]["issue_totals"]["new"], 2)
        _, index = html_data(self.path("out", "index.html"))
        self.assertEqual([p.get("issue_baseline_uncertain") for p in index["projects"]], [1])
        self.assertIn("issue baseline uncertain in 1 comparison(s)", read_text(self.path("out", "index.md")))

    def test_issue_baseline_not_flagged_when_older_scan_has_issues(self):
        issues = {"custom+1/p$a": [vuln("CVE-0", "npm+a", "1")], "custom+1/p$b": [vuln("CVE-1", "npm+a", "1")]}
        deps = {"custom+1/p$a": [dep("npm+a$1")], "custom+1/p$b": [dep("npm+a$1")]}
        with mock.patch.object(rc, "get_issues", side_effect=lambda loc: issues[loc]), \
                mock.patch.object(rc, "get_dependencies", side_effect=lambda loc: deps[loc]):
            run_main(["--project", "custom+1/p", "--html", self.path("r.html"), "--issues"])
        _, data = html_data(self.path("r.html"))
        self.assertNotIn("issue_baseline_uncertain", data["comparisons"][0])
        self.assertEqual(data["skipped"], [])

    def test_partial_issue_failure_writes_outputs_and_exits_1(self):
        revs = {f"branch:{b}": [revision(f"custom+1/p$a{b}", "2026-12-01T00:00:00Z"),
                                revision(f"custom+1/p$b{b}", "2026-12-02T00:00:00Z")] for b in ("main", "dev")}
        deps = lambda loc: [dep("npm+a$1")] if "$a" in loc else [dep("npm+a$2")]  # noqa: E731

        def issues(loc):
            if loc.endswith("dev"):
                raise rc.NotReady("building")
            return [vuln("CVE-1", "npm+a", "2")] if "$b" in loc else []

        with mock.patch.object(rc, "get_revisions", return_value=revs), \
                mock.patch.object(rc, "get_dependencies", side_effect=deps), \
                mock.patch.object(rc, "get_issues", side_effect=issues):
            code, err = run_main_stderr(["--project", "custom+1/p", "--csv", self.path("o.csv"),
                                         "--issues-csv", self.path("i.csv"), "--output-dir", self.path("out")])
        self.assertEqual(code, 1)
        self.assertIn("issue results are incomplete: 1 comparison(s) failed", err)
        self.assertEqual(len(read_csv(self.path("o.csv"))), 2)
        self.assertEqual([(r["branch"], r["issue"]) for r in read_csv(self.path("i.csv"))], [("main", "CVE-1")])
        self.assertEqual(len(read_csv(self.path("out", "issues.csv"))), 1)

    def test_issue_on_added_component_is_new_even_without_prior_issues(self):
        issues = {"custom+1/p$a": [], "custom+1/p$b": [vuln("CVE-1", "npm+b", "1")]}
        deps = {"custom+1/p$a": [dep("npm+a$1")], "custom+1/p$b": [dep("npm+a$1"), dep("npm+b$1")]}
        with mock.patch.object(rc, "get_issues", side_effect=lambda loc: issues[loc]), \
                mock.patch.object(rc, "get_dependencies", side_effect=lambda loc: deps[loc]):
            run_main(["--project", "custom+1/p", "--issues-csv", self.path("i.csv"), "--html", self.path("r.html")])
        self.assertEqual([(r["issue"], r["change"]) for r in read_csv(self.path("i.csv"))], [("CVE-1", "new")])
        _, data = html_data(self.path("r.html"))
        self.assertNotIn("issue_baseline_uncertain", data["comparisons"][0])

    def test_json_dir_writes_only_revisions_compared(self):
        # main: a's fetch fails, so a → b is skipped and b is not written although it was fetched.
        # dev: an empty scan e is bridged (fetched, not compared, not written); c → d is compared.
        revs = {"branch:main": [revision("custom+1/p$a", "2026-12-01T00:00:00Z"),
                                revision("custom+1/p$b", "2026-12-02T00:00:00Z")],
                "branch:dev": [revision("custom+1/p$c", "2026-12-01T00:00:00Z"),
                               revision("custom+1/p$e", "2026-12-01T12:00:00Z"),
                               revision("custom+1/p$d", "2026-12-02T00:00:00Z")]}
        deps = {"custom+1/p$a": [], "custom+1/p$b": [dep("npm+a$2")], "custom+1/p$c": [dep("npm+a$1")],
                "custom+1/p$e": [], "custom+1/p$d": [dep("npm+a$3")]}
        with mock.patch.object(rc, "get_revisions", return_value=revs), \
                mock.patch.object(rc, "get_dependencies", side_effect=failing_once(deps, {"custom+1/p$a"})) as fetch:
            code = run_main(["--project", "custom+1/p", "--csv", self.path("o.csv"), "--json-dir", self.path("j")])
        self.assertEqual(code, 0)
        self.assertIn("custom+1/p$b", [c.args[0] for c in fetch.call_args_list])
        written = sorted(name.split("-")[0] for name in os.listdir(self.path("j")))
        self.assertEqual(written, ["custom_1_p_c", "custom_1_p_d"])

    def test_skip_project_by_locator_glob_and_title(self):
        with mock.patch.object(rc, "get_revisions") as get_revs:
            code = run_main(["--project", "custom+1/p", "--skip-project", "custom+1/*",
                             "--markdown", self.path("r.md")])
            self.assertEqual(get_revs.call_count, 0)  # never fetched
        self.assertEqual(code, 0)
        self.assertIn("skipped by --skip-project", read_text(self.path("r.md")))
        with mock.patch.object(rc, "lookup_project_title", return_value="Slow Service"), \
                mock.patch.object(rc, "get_revisions") as get_revs:
            run_main(["--project", "custom+1/p", "--skip-project", "Slow *", "--markdown", self.path("r2.md")])
            self.assertEqual(get_revs.call_count, 0)

    def test_skip_project_leaves_others(self):
        # The skipped project comes first: the run must go on to the next one.
        with mock.patch.object(rc, "get_revisions", side_effect=lambda loc: {
                "branch:main": [revision(f"{loc}$a", "2026-12-01T00:00:00Z"),
                                revision(f"{loc}$b", "2026-12-02T00:00:00Z")]}) as get_revs, \
                mock.patch.object(rc, "get_dependencies",
                                  side_effect=lambda loc: [dep("npm+a$1" if loc.endswith("$a") else "npm+a$2")]):
            code = run_main(["--project", "custom+1/other", "--project", "custom+1/p",
                             "--skip-project", "custom+1/other", "--csv", self.path("o.csv")])
        self.assertEqual(code, 0)
        self.assertEqual([c.args[0] for c in get_revs.call_args_list], ["custom+1/p"])
        self.assertEqual([r["project"] for r in read_csv(self.path("o.csv"))], ["custom+1/p"])

    def test_skip_project_title_pattern_on_csv_only_run(self):
        titles = {"custom+1/p": "Legacy Service", "custom+1/q": "Payments"}
        with mock.patch.object(rc, "lookup_project_title", side_effect=lambda loc: titles[loc]) as lookup, \
                mock.patch.object(rc, "get_revisions", side_effect=lambda loc: {}) as get_revs:
            code = run_main(["--project", "custom+1/p", "--project", "custom+1/q", "--project", "custom+1/x",
                             "--skip-project", "Legacy *", "--skip-project", "custom+1/x", "--csv", self.path("o.csv")])
        self.assertEqual(code, 0)
        # One lookup per project whose locator doesn't already match a pattern.
        self.assertEqual([c.args[0] for c in lookup.call_args_list], ["custom+1/p", "custom+1/q"])
        self.assertEqual([c.args[0] for c in get_revs.call_args_list], ["custom+1/q"])

    def test_unique_count_shown_when_changes_repeat_across_branches(self):
        revs = {f"branch:{b}": [revision("custom+1/p$a", "2026-12-01T00:00:00Z"),
                                revision(f"custom+1/p$b{b}", "2026-12-02T00:00:00Z")] for b in ("main", "dev")}
        deps = lambda loc: [dep("npm+a$1")] if loc.endswith("$a") else [dep("npm+a$2")]
        with mock.patch.object(rc, "get_revisions", return_value=revs), \
                mock.patch.object(rc, "get_dependencies", side_effect=deps):
            run_main(["--project", "custom+1/p", "--markdown", self.path("r.md")])
        self.assertIn("2 change rows across 2 branches · 1 unique (1 updated)", read_text(self.path("r.md")))

    def test_unique_count_shown_when_only_issues_repeat(self):
        # No component changes; the same new issue on two branches.
        revs = {f"branch:{b}": [revision("custom+1/p$a", "2026-12-01T00:00:00Z"),
                                revision(f"custom+1/p$b{b}", "2026-12-02T00:00:00Z")] for b in ("main", "dev")}
        new = [vuln("CVE-0", "npm+a", "1"), vuln("CVE-1", "npm+a", "1")]
        with mock.patch.object(rc, "get_revisions", return_value=revs), \
                mock.patch.object(rc, "get_dependencies", side_effect=lambda loc: [dep("npm+a$1")]), \
                mock.patch.object(rc, "get_issues", side_effect=lambda loc: [] if loc.endswith("$a") else new):
            run_main(["--project", "custom+1/p", "--issues", "--markdown", self.path("r.md"),
                      "--html", self.path("r.html")])
        self.assertIn("_4 issue rows across 2 branches · 2 unique (2 new). The same change", read_text(self.path("r.md")))
        _, data = html_data(self.path("r.html"))
        self.assertEqual(data["meta"]["unique"], {"branches": 2, "issue_rows": 4, "issue_count": 2,
                                                  "issue_totals": {"new": 2}})

    def test_no_unique_note_for_a_single_branch(self):
        run_main(["--project", "custom+1/p", "--markdown", self.path("r.md")])
        self.assertNotIn("unique", read_text(self.path("r.md")))

    def test_csv_only_run_skips_title_lookup(self):
        with mock.patch.object(rc, "lookup_project_title", return_value="T") as lookup:
            run_main(["--project", "custom+1/p", "--csv", self.path("o.csv")])
            self.assertEqual(lookup.call_count, 0)
            run_main(["--project", "custom+1/p", "--html", self.path("r.html")])
            self.assertEqual(lookup.call_count, 1)

    def test_markdown_project_link_is_escaped(self):
        with mock.patch.object(rc, "lookup_project_title", return_value="Pay ] API"):
            run_main(["--project", "custom+1/p", "--markdown", self.path("r.md")])
        md = read_text(self.path("r.md"))
        self.assertIn(r"[Pay \] API](https://app.fossa.com/projects/custom%2B1%2Fp)", md)
        self.assertTrue(re.search(r"^## \[Pay \\\] API\]", md, re.M))


def html_data(path):
    """The JSON payload embedded in a generated HTML report."""
    script = read_text(path).split("const DATA = ", 1)[1].split("\n", 1)[0]
    return script, json.loads(script.rstrip(";"))


class SlugTest(ArgsMixin, unittest.TestCase):
    def test_stable_and_unique_for_clashing_titles(self):
        rc.project_titles.update({"custom+1/a": "Payments API", "custom+1/b": "Payments API"})
        a, b = rc.project_slug("custom+1/a"), rc.project_slug("custom+1/b")
        self.assertEqual(a, rc.project_slug("custom+1/a"))
        self.assertNotEqual(a, b)
        self.assertTrue(a.startswith("payments-api-"))

    def test_safe_chars_and_length(self):
        rc.project_titles["custom+1/x"] = "../../Ünïcode <b> " + "x" * 200
        slug = rc.project_slug("custom+1/x")
        self.assertRegex(slug, r"^[a-z0-9][a-z0-9._-]*-[0-9a-f]{8}$")
        self.assertLessEqual(len(slug), 60 + 9)
        self.assertNotIn("..", slug.split("-")[0])

    def test_falls_back_to_locator(self):
        self.assertRegex(rc.project_slug("custom+1/my-project"), r"^custom-1-my-project-[0-9a-f]{8}$")
        self.assertRegex(rc.project_slug("+++"), r"^project-[0-9a-f]{8}$")


class OutputDirTest(ArgsMixin, unittest.TestCase):
    """--output-dir with three stubbed projects: two with changes, one with no revisions in range."""

    TITLES = {"custom+1/a": "Alpha", "custom+1/b": "Beta", "custom+1/c": "Gamma <script>"}

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "reports")
        revs = {
            "custom+1/a": {"branch:main": [revision("custom+1/a$1", "2026-12-01T00:00:00Z"),
                                           revision("custom+1/a$2", "2026-12-02T00:00:00Z")]},
            "custom+1/b": {"branch:main": [revision("custom+1/b$1", "2026-11-01T00:00:00Z")]},
            "custom+1/c": {"branch:main": [revision("custom+1/c$1", "2026-12-03T00:00:00Z"),
                                           revision("custom+1/c$2", "2026-12-04T00:00:00Z")]},
        }
        deps = {"custom+1/a$1": [dep("npm+shared$1"), dep("npm+a-only$1")],
                "custom+1/a$2": [dep("npm+shared$2"), dep("npm+a-only$1", ("GPL-3.0",))],
                "custom+1/c$1": [dep("npm+shared$1")],
                "custom+1/c$2": [dep("npm+shared$2"), dep("npm+c-new$1")]}
        self.issues = {"custom+1/a$1": [], "custom+1/a$2": [vuln("CVE-1", "npm+shared", "2", "critical")],
                       "custom+1/c$1": [], "custom+1/c$2": []}
        self.patches = [
            mock.patch.object(rc, "load_api_key", return_value="k"),
            mock.patch.object(rc, "lookup_project_title", side_effect=lambda loc: self.TITLES[loc]),
            mock.patch.object(rc, "get_revisions", side_effect=lambda loc: revs[loc]),
            mock.patch.object(rc, "get_dependencies", side_effect=lambda loc: deps[loc]),
            mock.patch.object(rc, "get_issues", side_effect=lambda loc: self.issues[loc]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def run_dir(self, *extra):
        return run_main(["--start", "2026-12-01", "--project", "custom+1/a", "--project", "custom+1/b",
                         "--project", "custom+1/c", "--output-dir", self.out, *extra])

    def path(self, *parts):
        return os.path.join(self.out, *parts)

    def test_writes_index_csv_and_per_project_reports(self):
        self.assertEqual(self.run_dir(), 0)
        slug = {loc: rc.project_slug(loc) for loc in self.TITLES}
        self.assertEqual(sorted(os.listdir(self.out)), ["changes.csv", "index.html", "index.md", "projects"])
        self.assertEqual(sorted(os.listdir(self.path("projects"))),
                         sorted(f"{slug[loc]}.{ext}" for loc in ("custom+1/a", "custom+1/c") for ext in ("html", "md")))

        _, index = html_data(self.path("index.html"))
        listed = {p["id"]: p for p in index["projects"]}
        self.assertEqual(set(listed), set(self.TITLES))
        self.assertEqual(listed["custom+1/b"]["status"], "no changes in range")
        self.assertIsNone(listed["custom+1/b"]["slug"])
        self.assertEqual(listed["custom+1/a"]["slug"], slug["custom+1/a"])
        self.assertEqual(index["meta"]["checked"], 3)
        self.assertEqual(index["meta"]["with_changes"], 2)
        shared = next(g for g in index["across"] if g["package"] == "npm+shared")
        self.assertEqual((shared["change"], shared["projects"], shared["versions"]), ("updated", 2, "1 → 2"))
        self.assertEqual(index["across"][0], shared)  # groups affecting most projects first

        per_project = []
        for loc in ("custom+1/a", "custom+1/c"):
            _, data = html_data(self.path("projects", f"{slug[loc]}.html"))
            self.assertEqual([p["id"] for p in data["projects"]], [loc])
            self.assertEqual({c["project"] for c in data["comparisons"]}, {loc})
            self.assertIn('href="../index.html"', read_text(self.path("projects", f"{slug[loc]}.html")))
            per_project += [r for c in data["comparisons"] for r in c["rows"]]
        self.assertEqual(len(read_csv(self.path("changes.csv"))), len(per_project))

        md = read_text(self.path("index.md"))
        self.assertIn(f"[Alpha](projects/{slug['custom+1/a']}.md)", md)
        self.assertIn(r"Gamma \<script\>", md)
        self.assertIn("no changes in range", md)

    def test_index_payload_has_no_raw_angle_brackets(self):
        self.run_dir()
        script, data = html_data(self.path("index.html"))
        self.assertNotIn("<", script)
        self.assertIn("Gamma <script>", {p["title"] for p in data["projects"]})

    def test_output_dir_alone_is_an_output(self):
        with contextlib.redirect_stderr(io.StringIO()):
            rc.parse_args(["--all-projects", "--output-dir", self.out])
            with self.assertRaises(SystemExit):
                rc.parse_args(["--all-projects"])

    def test_all_failures_write_nothing(self):
        with mock.patch.object(rc, "get_revisions", side_effect=rc.requests.ConnectionError("down")):
            self.assertNotEqual(self.run_dir(), 0)
        self.assertFalse(os.path.exists(self.out))

    def test_issues_csv_written(self):
        self.assertEqual(self.run_dir("--issues"), 0)
        rows = read_csv(self.path("issues.csv"))
        self.assertEqual([(r["project"], r["issue"], r["change"]) for r in rows], [("custom+1/a", "CVE-1", "new")])
        _, index = html_data(self.path("index.html"))
        self.assertEqual([r["issue"] for r in index["new_issues"]], ["CVE-1"])

    def test_issues_csv_kept_when_every_issue_fetch_fails(self):
        os.makedirs(self.out)
        write_text(self.path("issues.csv"), "EXISTING")
        with mock.patch.object(rc, "get_issues", side_effect=rc.NotReady("building")):
            self.assertNotEqual(self.run_dir("--issues"), 0)
        self.assertEqual(read_text(self.path("issues.csv")), "EXISTING")
        self.assertTrue(os.path.exists(self.path("index.html")))


class StubbedRunTest(ArgsMixin, unittest.TestCase):
    """main() over stubbed revisions, dependencies and issues; subclasses set REVS / DEPS / ISSUES."""

    REVS = {}
    DEPS = {}
    ISSUES = {}

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = self.tmp.name
        self.patches = [
            mock.patch.object(rc, "load_api_key", return_value="k"),
            mock.patch.object(rc, "lookup_project_title", return_value=None),
            mock.patch.object(rc, "lookup_project_branch", return_value="main"),
            mock.patch.object(rc, "get_revisions", side_effect=lambda loc: self.REVS[loc]),
            mock.patch.object(rc, "get_dependencies", side_effect=lambda loc: self.DEPS[loc]),
            mock.patch.object(rc, "get_issues", side_effect=lambda loc: self.ISSUES[loc]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def path(self, *parts):
        return os.path.join(self.dir, *parts)


class BaselineTest(StubbedRunTest):
    REVS = {
        "custom+1/p": {"branch:main": [revision("custom+1/p$a", "2026-12-01T00:00:00Z"),
                                       revision("custom+1/p$b", "2026-12-02T00:00:00Z")],
                       "branch:=single": [revision("custom+1/p$s", "2026-12-03T00:00:00Z"),
                                          revision("custom+1/p$u", "2026-12-04T00:00:00Z", resolved=False)]},
    }
    DEPS = {"custom+1/p$a": [dep("npm+a$1")], "custom+1/p$b": [dep("npm+a$2")],
            "custom+1/p$s": [dep("npm+a$1", ("MIT", "Apache-2.0")), dep("npm+a$3", depth=2), dep("pip+=evil$1")]}
    ISSUES = {"custom+1/p$a": [], "custom+1/p$b": [vuln("CVE-9", "npm+a", "2")],
              "custom+1/p$s": [vuln("CVE-1", "npm+a", "3", "critical"), vuln("CVE-2", "npm+a", "1", "low")]}

    def run_csv(self, *extra):
        return run_main(["--project", "custom+1/p", "--csv", self.path("o.csv"),
                         "--issues-csv", self.path("i.csv"), *extra])

    def test_single_revision_branch_yields_baseline_rows(self):
        self.assertEqual(self.run_csv("--baseline"), 0)
        rows = [r for r in read_csv(self.path("o.csv")) if r["branch"] == "'=single"]
        self.assertEqual([(r["change"], r["package"], r["to_version"]) for r in rows],
                         [("baseline", "npm+a", "1"), ("baseline", "npm+a", "3"), ("baseline", "pip+=evil", "1")])
        for r in rows:
            self.assertEqual((r["from_revision"], r["from_date"], r["from_version"], r["from_licenses"], r["from_depth"]),
                             ("", "", "", "", ""))
            self.assertEqual(r["to_revision"], "custom+1/p$s")
        self.assertEqual((rows[0]["to_licenses"], rows[0]["to_depth"], rows[1]["to_depth"]),
                         ("Apache-2.0;MIT", "direct", "transitive"))
        issues = [r for r in read_csv(self.path("i.csv")) if r["branch"] == "'=single"]
        self.assertEqual([(r["change"], r["issue"], r["from_version"], r["to_version"]) for r in issues],
                         [("baseline", "CVE-1", "", "3"), ("baseline", "CVE-2", "", "1")])

    def test_two_revision_branch_is_diffed_not_baselined(self):
        self.run_csv("--baseline")
        main = [r for r in read_csv(self.path("o.csv")) if r["branch"] == "main"]
        self.assertEqual([(r["change"], r["from_version"], r["to_version"]) for r in main], [("updated", "1", "2")])
        issues = [r for r in read_csv(self.path("i.csv")) if r["branch"] == "main"]
        self.assertEqual([(r["change"], r["issue"]) for r in issues], [("new", "CVE-9")])

    def test_without_flag_single_revision_branch_gives_nothing(self):
        self.assertEqual(self.run_csv(), 0)
        self.assertEqual({r["branch"] for r in read_csv(self.path("o.csv"))}, {"main"})
        self.assertEqual({r["branch"] for r in read_csv(self.path("i.csv"))}, {"main"})

    def test_reports_label_baseline_comparison(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(io.StringIO()):
            rc.main(["--project", "custom+1/p", "--baseline", "--issues", "--markdown", self.path("r.md"),
                     "--html", self.path("r.html")])
        self.assertIn("custom+1/p [branch:=single] baseline s: 3 components · 2 issues", out.getvalue())
        md = read_text(self.path("r.md"))
        self.assertIn("- baseline (single scan): `s`: baseline 3 · issues baseline 2", md)
        self.assertIn("### baseline (single scan): `s`", md)
        self.assertIn("| baseline | npm+a$1 | `pkg:npm/a@1` | 1 | Apache-2.0, MIT | direct |", md)
        script, data = html_data(self.path("r.html"))
        self.assertNotIn("<", script)
        self.assertEqual(data["meta"]["totals"]["baseline"], 3)
        self.assertEqual(data["meta"]["issue_totals"]["baseline"], 2)
        single = next(c for c in data["comparisons"] if c["branch"] == "=single")
        self.assertTrue(single["baseline"])
        self.assertEqual(single["summary"], "baseline 3")

    def test_baseline_not_in_totals_without_flag(self):
        run_main(["--project", "custom+1/p", "--issues", "--html", self.path("r.html")])
        _, data = html_data(self.path("r.html"))
        self.assertNotIn("baseline", data["meta"]["totals"])
        self.assertNotIn("baseline", data["meta"]["issue_totals"])

    def test_dependency_failure_on_baseline_writes_nothing(self):
        write_text(self.path("o.csv"), "EXISTING")
        revs = {"branch:main": [revision("custom+1/p$s", "2026-12-03T00:00:00Z")]}
        with mock.patch.object(rc, "get_revisions", return_value=revs), \
                mock.patch.object(rc, "get_dependencies", return_value=None):
            code = run_main(["--project", "custom+1/p", "--baseline", "--csv", self.path("o.csv")])
        self.assertNotEqual(code, 0)
        self.assertEqual(read_text(self.path("o.csv")), "EXISTING")

    def test_issue_failure_on_baseline_keeps_existing_issue_csv(self):
        write_text(self.path("i.csv"), "EXISTING")
        revs = {"branch:main": [revision("custom+1/p$s", "2026-12-03T00:00:00Z")]}
        with mock.patch.object(rc, "get_revisions", return_value=revs), \
                mock.patch.object(rc, "get_issues", side_effect=rc.NotReady("building")):
            code = self.run_csv("--baseline")
        self.assertNotEqual(code, 0)
        self.assertEqual(read_text(self.path("i.csv")), "EXISTING")
        self.assertEqual(len(read_csv(self.path("o.csv"))), 3)


def branch_api(branches, tags=None):
    """A /revisions response: each branch name maps to the createdAt dates of its revisions."""
    data = {"branch": {name: [revision(f"custom+1/p${name}@{i}", created) for i, created in enumerate(dates)]
                       for name, dates in branches.items()}}
    if tags:
        data["tag"] = tags
    return data


class MaxBranchesTest(ArgsMixin, unittest.TestCase):
    """--max-branches over the real get_revisions with a stubbed API response."""

    BRANCHES = {
        "main": ["2026-12-01T00:00:00Z", "2026-12-02T00:00:00Z"],
        "feature/new": ["2026-12-01T00:00:00Z", "2026-12-09T00:00:00Z"],
        "feature/mid": ["2026-12-01T00:00:00Z", "2026-12-05T00:00:00Z"],
        "feature/single": ["2026-12-10T00:00:00Z"],  # newest, but nothing to diff
        "dependabot/npm/x": ["2026-12-01T00:00:00Z", "2026-12-11T00:00:00Z"],
        "copilot/task-1": ["2026-12-01T00:00:00Z", "2026-12-12T00:00:00Z"],
        "renovate/foo": ["2026-12-01T00:00:00Z", "2026-12-12T00:00:00Z"],
    }

    def setUp(self):
        super().setUp()
        self.tmp = tempfile.TemporaryDirectory()
        self.csv = os.path.join(self.tmp.name, "o.csv")
        self.md = os.path.join(self.tmp.name, "r.md")
        self.default = "main"
        self.data = branch_api(self.BRANCHES, tags={"v1": [revision("custom+1/p$v1@0", "2026-12-01T00:00:00Z"),
                                                           revision("custom+1/p$v1@1", "2026-12-12T00:00:00Z")]})
        self.patches = [
            mock.patch.object(rc, "load_api_key", return_value="k"),
            mock.patch.object(rc, "lookup_project_title", return_value=None),
            mock.patch.object(rc, "lookup_project_branch", side_effect=lambda loc: self.default),
            mock.patch.object(rc, "fossa_get", side_effect=lambda path, params=None: self.data),
            # Every revision has a different version of one package, so every comparison has a row.
            mock.patch.object(rc, "get_dependencies", side_effect=lambda loc: [dep(f"npm+a${loc.rpartition('$')[2]}")]),
        ]
        for p in self.patches:
            p.start()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def branches(self, *extra):
        self.assertEqual(run_main(["--project", "custom+1/p", "--csv", self.csv, *extra]), 0)
        return {r["branch"] for r in read_csv(self.csv)}

    def test_default_plus_most_recent_usable(self):
        # Bots are excluded by default and feature/single (one revision) takes no slot.
        self.assertEqual(self.branches("--max-branches", "3"), {"main", "feature/new", "feature/mid"})

    def test_single_revision_branch_takes_a_slot_with_baseline(self):
        self.assertEqual(self.branches("--max-branches", "3", "--baseline"), {"main", "feature/single", "feature/new"})

    def test_no_default_excludes(self):
        # copilot/ and renovate/ tie on date: name order breaks the tie.
        self.assertEqual(self.branches("--max-branches", "3", "--no-default-excludes"),
                         {"main", "copilot/task-1", "renovate/foo"})

    def test_custom_excludes_replace_the_defaults(self):
        self.assertEqual(self.branches("--max-branches", "10", "--exclude-branch", "feature/*",
                                       "--exclude-branch", "copilot/*"),
                         {"main", "dependabot/npm/x", "renovate/foo"})

    def test_matching_is_case_sensitive_and_never_excludes_default(self):
        self.default = "Feature/new"
        self.data = branch_api({"Feature/new": self.BRANCHES["feature/new"], "main": self.BRANCHES["main"]})
        self.assertEqual(self.branches("--max-branches", "5", "--exclude-branch", "feature/*",
                                       "--exclude-branch", "Feature/*", "--exclude-branch", "MAIN"),
                         {"Feature/new", "main"})

    def test_one_is_default_branch_only(self):
        self.assertEqual(self.branches("--max-branches", "1"), {"main"})
        self.assertEqual(self.branches("--default-branch"), {"main"})

    def test_unusable_default_branch_is_still_compared_first(self):
        self.data = branch_api({**self.BRANCHES, "main": ["2026-12-01T00:00:00Z"]})
        self.assertEqual(self.branches("--max-branches", "2", "--baseline"), {"main", "feature/single"})
        self.assertEqual(self.branches("--max-branches", "2"), {"feature/new"})  # main has nothing to diff

    def test_unknown_default_takes_most_recent_and_says_so(self):
        self.default = None
        self.assertEqual(run_main(["--project", "custom+1/p", "--max-branches", "2", "--csv", self.csv,
                                   "--markdown", self.md]), 0)
        self.assertEqual({r["branch"] for r in read_csv(self.csv)}, {"feature/new", "feature/mid"})
        self.assertIn("default branch unknown; using the 2 most recent branches", read_text(self.md))

    def test_tags_are_ignored(self):
        self.assertNotIn("tag:v1", self.branches("--max-branches", "10", "--include-tags"))
        self.assertIn("tag:v1", self.branches("--include-tags"))

    def test_invalid_combinations(self):
        base = ["--project", "p", "--csv", "x"]
        for extra in (["--max-branches", "0"], ["--max-branches", "2", "--branch", "main"],
                      ["--max-branches", "2", "--default-branch"], ["--exclude-branch", "x/*"],
                      ["--no-default-excludes"]):
            with self.subTest(extra=extra), self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                rc.parse_args(base + extra)


class OncePerProjectTest(StubbedRunTest):
    """Org totals count a change once per project; per-project reports and CSVs keep every branch."""

    REVS = {
        "custom+1/p": {b: [revision("custom+1/p$1", "2026-12-01T00:00:00Z"),
                           revision(f"custom+1/p${b}-2", "2026-12-02T00:00:00Z")]
                       for b in ("branch:main", "branch:dev")},
        "custom+1/q": {"branch:main": [revision("custom+1/q$1", "2026-12-01T00:00:00Z"),
                                       revision("custom+1/q$2", "2026-12-02T00:00:00Z")]},
        "custom+1/r": {"branch:main": [revision("custom+1/r$1", "2026-12-03T00:00:00Z")]},
    }
    DEPS = {"custom+1/p$1": [dep("npm+a$1"), dep("npm+lic$1")],
            "custom+1/p$branch:main-2": [dep("npm+a$2"), dep("npm+lic$1", ("GPL-3.0",))],
            "custom+1/p$branch:dev-2": [dep("npm+a$2"), dep("npm+lic$1", ("GPL-3.0",))],
            "custom+1/q$1": [dep("npm+a$1")], "custom+1/q$2": [dep("npm+a$2")],
            "custom+1/r$1": [dep("npm+a$2"), dep("npm+x$1")]}
    ISSUES = {"custom+1/p$1": [vuln("CVE-0", "npm+a", "1")],
              "custom+1/p$branch:main-2": [vuln("CVE-0", "npm+a", "2"), vuln("CVE-1", "npm+a", "2")],
              "custom+1/p$branch:dev-2": [vuln("CVE-0", "npm+a", "2"), vuln("CVE-1", "npm+a", "2")],
              "custom+1/q$1": [], "custom+1/q$2": [], "custom+1/r$1": [vuln("CVE-1", "npm+a", "2")]}

    def run_dir(self, *extra):
        return run_main(["--project", "custom+1/p", "--project", "custom+1/q", "--project", "custom+1/r",
                         "--issues", "--output-dir", self.path("out"), *extra])

    def test_change_on_two_branches_counts_once(self):
        self.assertEqual(self.run_dir(), 0)
        csv_rows = read_csv(self.path("out", "changes.csv"))
        self.assertEqual(sum(1 for r in csv_rows if r["project"] == "custom+1/p" and r["change"] == "updated"), 2)
        self.assertEqual(len([r for r in read_csv(self.path("out", "issues.csv")) if r["change"] == "new"]), 2)
        _, index = html_data(self.path("out", "index.html"))
        self.assertEqual(index["meta"]["totals"]["updated"], 2)  # p once, q once
        self.assertEqual(index["meta"]["totals"]["license_changed"], 1)
        self.assertEqual(index["meta"]["issue_totals"], {"new": 1, "fixed": 0, "carried_over": 1})
        p = next(x for x in index["projects"] if x["id"] == "custom+1/p")
        self.assertEqual((p["comparisons"], p["counts"]["updated"], p["issues"]["new"]), (2, 1, 1))
        group = next(g for g in index["across"] if g["package"] == "npm+a")
        self.assertEqual((group["projects"], group["rows"]), (2, 2))
        self.assertEqual([r["branches"] for r in index["license"]], [["main", "dev"]])
        self.assertEqual([r["branches"] for r in index["new_issues"]], [["main", "dev"]])
        self.assertIn("counted once", read_text(self.path("out", "index.html")))
        md = read_text(self.path("out", "index.md"))
        self.assertIn("counted once", md)
        self.assertIn("| main, dev |", md)
        # The project's own report keeps both branches.
        _, report = html_data(self.path("out", "projects", f"{rc.project_slug('custom+1/p')}.html"))
        self.assertEqual(report["meta"]["totals"]["updated"], 2)

    def test_baseline_in_index(self):
        self.assertEqual(self.run_dir("--baseline"), 0)
        script, index = html_data(self.path("out", "index.html"))
        self.assertNotIn("<", script)
        self.assertEqual(index["meta"]["totals"]["baseline"], 2)
        self.assertEqual(index["meta"]["issue_totals"]["baseline"], 1)
        self.assertEqual((index["meta"]["with_changes"], index["meta"]["with_baseline"]), (2, 1))
        r = next(x for x in index["projects"] if x["id"] == "custom+1/r")
        self.assertEqual((r["total"], r["counts"]["baseline"], r["issues"]["baseline"]), (0, 2, 1))
        in_use = next(g for g in index["across"] if g["package"] == "npm+a" and g["change"] == "baseline")
        self.assertEqual((in_use["projects"], in_use["versions"]), (1, "2"))
        md = read_text(self.path("out", "index.md"))
        self.assertIn("### In use (baseline)", md)
        self.assertIn("**Baseline (single scan, 1 project(s)):** 2 component row(s), 1 issue row(s)", md)
        self.assertNotIn("| baseline | 2 |", md.split("## Projects")[0])  # not a change total
        self.assertEqual(len([x for x in read_csv(self.path("out", "changes.csv")) if x["change"] == "baseline"]), 2)


def chain(*deps_per_revision, start_day=1):
    """REVS / DEPS for one branch of custom+1/p: revision i is created on day start_day + i and has
    the given dependencies ([] is an empty scan, None an incomplete list)."""
    revs = [revision(f"custom+1/p$r{i}", f"2026-12-{start_day + i:02d}T00:00:00Z")
            for i in range(len(deps_per_revision))]
    return ({"custom+1/p": {"branch:main": revs}},
            {f"custom+1/p$r{i}": d for i, d in enumerate(deps_per_revision)})


def many(n, version="1"):
    return [dep(f"npm+c{i}${version}") for i in range(n)]


class EmptyScanTest(StubbedRunTest):
    """Resolved revisions with 0 dependencies (failed analyses) are left out and bridged."""

    def run_csv(self, deps, *extra, start_day=1):
        self.REVS, self.DEPS = chain(*deps, start_day=start_day)
        code = run_main(["--project", "custom+1/p", "--csv", self.path("o.csv"),
                         "--markdown", self.path("r.md"), *extra])
        rows = read_csv(self.path("o.csv")) if os.path.exists(self.path("o.csv")) else None
        return code, rows

    def pairs(self, rows):
        return sorted({(r["from_revision"].rpartition("$")[2], r["to_revision"].rpartition("$")[2]) for r in rows})

    def test_consecutive_bridges_an_empty_scan(self):
        code, rows = self.run_csv([[dep("npm+a$1")], [], [dep("npm+a$2")]])
        self.assertEqual(code, 0)
        self.assertEqual(self.pairs(rows), [("r0", "r2")])
        self.assertEqual([r["change"] for r in rows], ["updated"])
        md = read_text(self.path("r.md"))
        self.assertIn("| custom+1/p | main | 1 empty scan(s) (0 dependencies) ignored |", md)
        self.assertIn("## Notes", md)
        self.assertNotIn("## Not compared", md)

    def test_consecutive_all_empty_compares_nothing(self):
        code, rows = self.run_csv([[], [], []])
        self.assertEqual((code, rows), (0, []))
        self.assertIn("3 empty scan(s) (0 dependencies) ignored", read_text(self.path("r.md")))

    def test_summary_endpoints_skip_empty_scans(self):
        cases = {
            "first empty": ([[], [dep("npm+a$1")], [dep("npm+a$2")], [dep("npm+a$3")]], [("r1", "r3")]),
            "last empty": ([[dep("npm+a$1")], [dep("npm+a$2")], [dep("npm+a$3")], []], [("r0", "r2")]),
            "all empty": ([[], [], []], []),
        }
        for name, (deps, expected) in cases.items():
            with self.subTest(name):
                code, rows = self.run_csv(deps, "--summary")
                self.assertEqual(code, 0)
                self.assertEqual(self.pairs(rows), expected)
                self.assertIn("empty scan(s) (0 dependencies) ignored", read_text(self.path("r.md")))

    def test_summary_fetches_only_what_it_walks_past(self):
        deps = [[], [dep("npm+a$1")], [dep("npm+a$2")], [dep("npm+a$3")], [dep("npm+a$4")], []]
        self.REVS, self.DEPS = chain(*deps)
        with mock.patch.object(rc, "get_dependencies", side_effect=lambda loc: self.DEPS[loc]) as fetch:
            self.assertEqual(run_main(["--project", "custom+1/p", "--summary", "--csv", self.path("o.csv")]), 0)
        self.assertEqual(sorted(c.args[0].rpartition("$")[2] for c in fetch.call_args_list), ["r0", "r1", "r4", "r5"])
        self.assertEqual(self.pairs(read_csv(self.path("o.csv"))), [("r1", "r4")])

    def test_empty_baseline_before_start_walks_back(self):
        # r0 (non-empty) and r1 (empty) are before --start; r2 and r3 are in range.
        deps = [[dep("npm+a$0")], [], [dep("npm+a$2")], [dep("npm+a$3")]]
        for mode in ([], ["--summary"]):
            with self.subTest(mode=mode):
                code, rows = self.run_csv(deps, "--start", "2026-12-03", *mode)
                self.assertEqual(code, 0)
                self.assertEqual(self.pairs(rows), [("r0", "r2"), ("r2", "r3")] if not mode else [("r0", "r3")])
        code, rows = self.run_csv(deps, "--start", "2026-12-03", "--no-baseline")
        self.assertEqual(self.pairs(rows), [("r2", "r3")])

    def test_baseline_mode(self):
        code, rows = self.run_csv([[], [dep("npm+a$1"), dep("npm+b$1")], []], "--baseline")
        self.assertEqual(code, 0)
        self.assertEqual([(r["change"], r["to_revision"]) for r in rows],
                         [("baseline", "custom+1/p$r1"), ("baseline", "custom+1/p$r1")])
        code, rows = self.run_csv([[], []], "--baseline")
        self.assertEqual((code, rows), (0, []))

    def test_empty_scan_shapes_give_no_added_or_removed(self):
        # 280 → 0 and 0 → 1,481 dependencies: failed analyses, not real changes.
        for deps in ([many(280), []], [[], many(1481)]):
            for extra in ([], ["--summary"], ["--baseline"]):
                with self.subTest(sizes=[len(d) for d in deps], extra=extra):
                    code, rows = self.run_csv(deps, *extra)
                    self.assertEqual(code, 0)
                    self.assertFalse([r for r in rows if r["change"] in ("added", "removed")])
                    self.assertEqual({r["change"] for r in rows}, {"baseline"} if extra == ["--baseline"] else set())

    def test_incomplete_list_is_still_a_failure(self):
        write_text(self.path("o.csv"), "EXISTING")
        code, _ = self.run_csv([[dep("npm+a$1")], None, [dep("npm+a$2")]])
        self.assertNotEqual(code, 0)  # nothing compared, because of failures: nothing written
        self.assertEqual(read_text(self.path("o.csv")), "EXISTING")

    def test_incomplete_next_to_empty_scan_is_a_failure(self):
        # The empty scan is left out, leaving only the incomplete revision: no pair reaches the
        # comparison loop, yet the failure is recorded and the existing CSV kept.
        for deps in ([None, []], [[], None]):
            with self.subTest(deps=deps):
                write_text(self.path("o.csv"), "EXISTING")
                code, _ = self.run_csv(deps)
                self.assertNotEqual(code, 0)
                self.assertEqual(read_text(self.path("o.csv")), "EXISTING")

    def test_failed_fetch_while_leaving_out_empty_scans_is_recorded(self):
        # --summary walks back from the end past the empty r1 to r0, whose fetch fails: the chain is r0 alone.
        self.REVS, self.DEPS = chain([], [])
        with mock.patch.object(rc, "get_dependencies",
                               side_effect=failing_once(self.DEPS, {"custom+1/p$r0"})):
            code, err = run_main_stderr(["--project", "custom+1/p", "--summary", "--markdown", self.path("r.md")])
        self.assertNotEqual(code, 0)
        self.assertIn("r0: could not fetch dependencies (down)", err)

    def test_failed_fetch_is_settled_once(self):
        # r1's first fetch fails; a second fetch would return an empty list (r0 → r1: everything removed).
        # The failure is settled: selection and comparison both see it, and r1 is never fetched again.
        self.REVS, self.DEPS = chain([dep("npm+a$1")], [], [dep("npm+a$2")], [dep("npm+a$3")])
        with mock.patch.object(rc, "get_dependencies",
                               side_effect=failing_once(self.DEPS, {"custom+1/p$r1"})) as fetch:
            code = run_main(["--project", "custom+1/p", "--csv", self.path("o.csv"), "--markdown", self.path("r.md")])
        self.assertEqual(code, 0)
        self.assertEqual([c.args[0] for c in fetch.call_args_list].count("custom+1/p$r1"), 1)
        rows = read_csv(self.path("o.csv"))
        self.assertEqual(self.pairs(rows), [("r2", "r3")])
        self.assertFalse([r for r in rows if r["change"] in ("added", "removed")])
        not_compared = read_text(self.path("r.md")).split("## Not compared")[1]
        self.assertIn("r0 → r1: could not fetch dependencies (down)", not_compared)
        self.assertIn("r1 → r2: could not fetch dependencies (down)", not_compared)

    def test_keep_empty_scans_reports_removals(self):
        code, rows = self.run_csv([[dep("npm+a$1"), dep("npm+b$1")], []], "--keep-empty-scans")
        self.assertEqual(code, 0)
        self.assertEqual(sorted((r["change"], r["package"]) for r in rows), [("removed", "npm+a"), ("removed", "npm+b")])
        self.assertNotIn("empty scan", read_text(self.path("r.md")))
        code, rows = self.run_csv([[dep("npm+a$1")], [], [dep("npm+a$1")]], "--keep-empty-scans", "--summary")
        self.assertEqual((code, rows), (0, []))  # endpoints r0 → r2 only
        code, rows = self.run_csv([[dep("npm+a$1")], [], [dep("npm+a$1")]], "--keep-empty-scans")
        self.assertEqual([(r["change"], r["from_revision"][-2:]) for r in rows], [("removed", "r0"), ("added", "r1")])

    def test_empty_scan_left_out_of_issue_comparison(self):
        self.ISSUES = {"custom+1/p$r0": [vuln("CVE-1", "npm+a", "1")], "custom+1/p$r1": [],
                       "custom+1/p$r2": [vuln("CVE-1", "npm+a", "1")]}
        with mock.patch.object(rc, "get_issues", side_effect=lambda loc: self.ISSUES[loc]) as fetch:
            code, _ = self.run_csv([[dep("npm+a$1")], [], [dep("npm+a$1")]], "--issues-csv", self.path("i.csv"))
        self.assertEqual(code, 0)
        self.assertEqual(read_csv(self.path("i.csv")), [])  # CVE-1 neither fixed nor new
        self.assertNotIn("custom+1/p$r1", [c.args[0] for c in fetch.call_args_list])


class NotesTest(StubbedRunTest):
    """Informational notes don't make a project "not compared" or give it its own report."""

    REVS = {
        # Only an empty scan besides one revision: nothing compared, one note.
        "custom+1/n": {"branch:main": [revision("custom+1/n$1", "2026-12-01T00:00:00Z"),
                                       revision("custom+1/n$2", "2026-12-02T00:00:00Z")]},
        # Compared, plus a note (an unanalysed revision).
        "custom+1/c": {"branch:main": [revision("custom+1/c$1", "2026-12-01T00:00:00Z"),
                                       revision("custom+1/c$u", "2026-12-01T12:00:00Z", resolved=False),
                                       revision("custom+1/c$2", "2026-12-02T00:00:00Z")]},
    }
    DEPS = {"custom+1/n$1": [dep("npm+a$1")], "custom+1/n$2": [],
            "custom+1/c$1": [dep("npm+a$1")], "custom+1/c$2": [dep("npm+a$2")]}

    def test_index_status_and_project_files(self):
        out = self.path("out")
        self.assertEqual(run_main(["--project", "custom+1/n", "--project", "custom+1/c", "--project", "custom+1/s",
                                   "--skip-project", "custom+1/s", "--output-dir", out]), 0)
        _, index = html_data(os.path.join(out, "index.html"))
        listed = {p["id"]: p for p in index["projects"]}
        self.assertEqual(listed["custom+1/n"]["status"], "no changes in range")
        self.assertIsNone(listed["custom+1/n"]["slug"])
        self.assertEqual(listed["custom+1/s"]["status"], "not compared")
        self.assertIsNotNone(listed["custom+1/s"]["slug"])
        self.assertEqual((listed["custom+1/c"]["status"], listed["custom+1/c"]["skipped"]), (None, 0))
        self.assertEqual(sorted(os.listdir(os.path.join(out, "projects"))),
                         sorted(f"{rc.project_slug(loc)}.{ext}" for loc in ("custom+1/c", "custom+1/s")
                                for ext in ("html", "md")))
        self.assertEqual({(x["project"], x["kind"]) for x in index["skipped"]},
                         {("custom+1/n", "info"), ("custom+1/c", "info"), ("custom+1/s", "skipped")})
        md = read_text(os.path.join(out, "index.md"))
        not_compared, _, notes = md.partition("### Notes")
        self.assertIn("skipped by --skip-project", not_compared)
        self.assertIn("1 empty scan(s) (0 dependencies) ignored", notes)
        self.assertIn("1 unanalysed revision(s) in range ignored", notes)
        # The compared project's own report lists its note under Notes only.
        report = read_text(os.path.join(out, "projects", f"{rc.project_slug('custom+1/c')}.md"))
        self.assertIn("## Notes", report)
        self.assertNotIn("## Not compared", report)


if __name__ == "__main__":
    unittest.main()
