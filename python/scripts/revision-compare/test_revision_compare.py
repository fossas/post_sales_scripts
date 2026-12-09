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
    with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
        try:
            rc.main(argv)
        except SystemExit as e:
            return 1 if isinstance(e.code, str) else (e.code or 0)
    return 0


class ArgsMixin:
    def setUp(self):
        rc.args = argparse.Namespace(include_unchanged=False, issues=False, summary=False,
                                     start=None, end=None)
        rc.project_titles.clear()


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

    def path(self, name):
        return os.path.join(self.dir, name)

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


if __name__ == "__main__":
    unittest.main()
