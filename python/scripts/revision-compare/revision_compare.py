#   Prerequisites:
#   - FOSSA API token with read access (a push-only token is rejected with 403)
#
#   Usage:
#   - Provide the token, either:
#     - export FOSSA_API_KEY="<fossa api key>"
#     - or put FOSSA_API_KEY=<fossa api key> in a .env file next to this script
#
#   - Run the script:
#     - python3 revision_compare.py                                   # shows help; a project scope and an output are required
#     - python3 revision_compare.py --start 2026-12-01 --end 2026-12-31 --all-projects --csv changes.csv
#     - python3 revision_compare.py --start 2026-12-01 --project "custom+12345/my-project" --html report.html
#     - python3 revision_compare.py --start 2026-12-01 --title petclinic --branch main --markdown report.md
#     - python3 revision_compare.py --start 2026-12-01 --all-projects --summary --csv changes.csv   # one diff per branch: start vs end
#     - python3 revision_compare.py --start 2026-12-01 --title petclinic --issues --issues-csv issues.csv --html report.html
#     - python3 revision_compare.py --start 2026-12-01 --all-projects --issues --output-dir reports   # org summary + one report per project
#     - python3 revision_compare.py --all-projects --max-branches 3 --baseline --output-dir reports   # default + 2 recent branches; single scans as inventory
#     - python3 revision_compare.py --help
#
#   How it works:
#     For each project, revisions are grouped per branch and filtered on createdAt
#     (the API has no date filter). By default each revision in the range is compared
#     with the previous revision on the same branch; the first revision in the range is
#     compared with the last revision before --start, when there is one (--no-baseline
#     disables that). Components are matched on their locator without the version and
#     reported as added / removed / updated / license_changed / depth_changed.
#     With --issues, each revision's active FOSSA issues are compared the same way, keyed on
#     the issue and the package without version, and reported as new / fixed / carried_over.
#     With --baseline, a branch with a single analysed revision gets its component (and issue)
#     list as change=baseline rows instead of nothing. --max-branches N compares each project's
#     default branch plus the N-1 most recently scanned other branches that have something to compare.

import argparse
import csv
import fnmatch
import hashlib
import json
import os
import re
import sys
import time
from collections import Counter
from datetime import datetime, time as dtime, timezone
from typing import Callable, Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

__version__ = "0.2.0"

FOSSA_API = "https://app.fossa.com/api"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

CSV_FIELDS = [
    "project", "branch",
    "from_revision", "to_revision", "from_date", "to_date",
    "change", "name", "purl", "package",
    "from_version", "to_version", "from_licenses", "to_licenses", "from_depth", "to_depth",
]
UNKNOWN_LICENSE = "unknown"
# Bot branches skipped by --max-branches unless --exclude-branch or --no-default-excludes is given.
DEFAULT_EXCLUDES = ["copilot/*", "dependabot/*", "renovate/*"]
ISSUE_CSV_FIELDS = [
    "project", "branch",
    "from_revision", "to_revision", "from_date", "to_date",
    "category", "change", "issue", "title", "severity", "cvss",
    "package", "name", "purl", "from_version", "to_version", "depth", "fix_version", "url",
]
# Kinds of "Not compared" entries: something left out of the report, or an informational note
# (e.g. ignored unanalysed or empty scans) that leaves nothing out.
SKIPPED, INFO = "skipped", "info"


def split_skipped(skipped: List[Dict]) -> Tuple[List[Dict], List[Dict]]:
    """(entries for things not compared, informational notes)."""
    return ([x for x in skipped if x.get("kind", SKIPPED) != INFO],
            [x for x in skipped if x.get("kind", SKIPPED) == INFO])


def csv_safe(value):
    """Stop spreadsheet apps evaluating API-supplied text (e.g. a branch named '=cmd') as a formula."""
    if isinstance(value, str) and value[:1] in ("=", "+", "-", "@", "\t", "\r"):
        return "'" + value
    return value

# ============================================================
# CLI
# ============================================================


def parse_date(value: str, end_of_day: bool = False) -> datetime:
    """Accept YYYY-MM-DD or a full ISO 8601 timestamp; naive values are treated as UTC."""
    try:
        if re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            d = datetime.strptime(value, "%Y-%m-%d").date()
            return datetime.combine(d, dtime.max if end_of_day else dtime.min, tzinfo=timezone.utc)
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        raise argparse.ArgumentTypeError(f"invalid date: {value!r} (use YYYY-MM-DD or ISO 8601)")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Report component changes between FOSSA project revisions in a date range.")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    parser.add_argument("--start", type=parse_date,
                        help="Only revisions created on/after this date (YYYY-MM-DD or ISO 8601, UTC). Default: no lower bound.")
    parser.add_argument("--end", type=lambda v: parse_date(v, end_of_day=True),
                        help="Only revisions created on/before this date (inclusive). Default: now.")
    parser.add_argument("--project", action="append", default=[],
                        help="Project locator, e.g. 'custom+12345/my-project'. Repeatable.")
    parser.add_argument("--title", help="Projects whose title contains this text.")
    parser.add_argument("--all-projects", action="store_true", help="All projects in the organization.")
    parser.add_argument("--skip-project", action="append", default=[], metavar="PATTERN",
                        help="Skip projects whose locator or title matches this glob (e.g. a project FOSSA "
                             "is slow to answer for). Repeatable. Listed under Not compared.")
    parser.add_argument("--default-branch", action="store_true",
                        help="Only compare each project's default branch (as set in FOSSA). Not with --branch.")
    parser.add_argument("--branch", action="append", default=[],
                        help="Only these branches. Repeatable. Default: all branches.")
    parser.add_argument("--max-branches", type=int, metavar="N",
                        help="Compare each project's default branch plus up to N-1 other branches, most recently "
                             "scanned first. Only branches with something to compare take a slot (2+ analysed "
                             "revisions, or 1 with --baseline). Branches only: --include-tags is ignored. "
                             "Not with --branch or --default-branch.")
    parser.add_argument("--exclude-branch", action="append", default=[], metavar="GLOB",
                        help="With --max-branches: skip non-default branches matching this glob (fnmatch, "
                             "case-sensitive; * also matches /). Repeatable. Replaces the default excludes "
                             f"{', '.join(DEFAULT_EXCLUDES)}.")
    parser.add_argument("--no-default-excludes", action="store_true",
                        help="With --max-branches: do not skip the default excludes "
                             f"({', '.join(DEFAULT_EXCLUDES)}).")
    parser.add_argument("--include-tags", action="store_true",
                        help="Also compare revisions on tags. Ignored with --max-branches.")
    parser.add_argument("--summary", "--boundary", dest="summary", action="store_true",
                        help="One diff per branch: the state at --start (baseline) vs the last revision in range, "
                             "instead of consecutive pairs. --boundary is an alias.")
    parser.add_argument("--no-baseline", action="store_true",
                        help="Do not compare the first revision in range with the last revision before --start. "
                             "(Unrelated to --baseline.)")
    parser.add_argument("--baseline", action="store_true",
                        help="For a branch with a single analysed revision (nothing to diff), report that "
                             "revision's components (and, with --issues, its active issues) as change=baseline "
                             "rows: an inventory, not changes. Default: such branches produce no rows.")
    parser.add_argument("--keep-empty-scans", action="store_true",
                        help="Treat resolved scans with 0 dependencies as real states (e.g. a project that removed "
                             "its last dependency), so changes to and from them are reported. Default: such scans "
                             "are left out and bridged, since they are mostly failed analyses (20 -> 0 -> 20).")
    parser.add_argument("--include-unchanged", action="store_true",
                        help="Also write a row (change=unchanged) for components (and, with --issues, issues) "
                             "present and unchanged in both revisions.")
    parser.add_argument("--issues", action="store_true",
                        help="Also compare the active FOSSA issues (vulnerability, licensing, quality) of the same revisions.")
    parser.add_argument("--csv", help="Write the changes as CSV here.")
    parser.add_argument("--issues-csv", help="Write the issue changes as CSV here. Implies --issues.")
    parser.add_argument("--json-dir", help="Also save each revision's raw dependency list as JSON here.")
    parser.add_argument("--html", help="Also write a self-contained, filterable HTML report here.")
    parser.add_argument("--markdown", help="Also write a Markdown report here.")
    parser.add_argument("--output-dir",
                        help="Write a folder of reports here: an org summary (index.html, index.md), changes.csv, "
                             "issues.csv (with --issues) and an HTML and Markdown report per project.")
    return parser


def parse_args(argv: List[str]) -> argparse.Namespace:
    parser = build_parser()
    if not argv:
        parser.print_help()
        sys.stdout.flush()
        parser.exit(2, "\nerror: specify --project, --title or --all-projects\n")
    parsed = parser.parse_args(argv)
    scopes = sum([bool(parsed.project), bool(parsed.title), parsed.all_projects])
    if scopes == 0:
        parser.error("specify --project, --title or --all-projects")
    if parsed.default_branch and parsed.branch:
        parser.error("--default-branch and --branch are mutually exclusive")
    if parsed.max_branches is not None:
        if parsed.max_branches < 1:
            parser.error("--max-branches must be at least 1")
        if parsed.branch or parsed.default_branch:
            parser.error("--max-branches is mutually exclusive with --branch and --default-branch")
    elif parsed.exclude_branch or parsed.no_default_excludes:
        parser.error("--exclude-branch and --no-default-excludes need --max-branches")
    if scopes > 1:
        parser.error("--project, --title and --all-projects are mutually exclusive")
    if not (parsed.csv or parsed.issues_csv or parsed.html or parsed.markdown or parsed.output_dir):
        parser.error("specify at least one output: --csv, --issues-csv, --html, --markdown or --output-dir")
    if parsed.issues_csv:
        parsed.issues = True
    if parsed.start and parsed.end and parsed.start > parsed.end:
        parser.error("--start must be before --end")
    return parsed


# Parsed options; set by main(), read by the helpers below.
args: argparse.Namespace = argparse.Namespace()

# ============================================================
# HTTP session with retries (429 / 5xx) — GET only
# ============================================================

_session = requests.Session()
_session.mount(
    "https://",
    HTTPAdapter(max_retries=Retry(
        total=4,
        backoff_factor=2,
        status_forcelist=[429, 500, 502, 503, 504],
        allowed_methods=["GET"],
    )),
)


def load_api_key() -> str:
    key = os.environ.get("FOSSA_API_KEY", "").strip()
    env_path = os.path.join(SCRIPT_DIR, ".env")
    if not key and os.path.isfile(env_path):
        with open(env_path, encoding="utf-8") as f:
            for line in f:
                name, sep, value = line.strip().partition("=")
                if sep and name.strip().removeprefix("export ").strip() == "FOSSA_API_KEY":
                    key = value.strip().strip("'\"")
    if not key:
        sys.exit("FOSSA_API_KEY is not set (environment or .env next to this script).")
    return key


class NotReady(ValueError):
    """FOSSA answered 202: the data is still being built, so the (empty) body is not a result."""


def fossa_get(path: str, params: Optional[Dict] = None) -> Dict:
    resp = _session.get(f"{FOSSA_API}{path}", params=params, timeout=120)
    if resp.status_code == 403 and "push-only" in resp.text:
        sys.exit("FOSSA rejected the token: it is push-only. Create a full API token (Push only unchecked).")
    if resp.status_code == 401:
        sys.exit("FOSSA rejected the token (401 Unauthorized). Check FOSSA_API_KEY.")
    resp.raise_for_status()
    if resp.status_code == 202:
        try:
            message = resp.json().get("message")
        except ValueError:
            message = None
        raise NotReady(f"FOSSA is still building this data (HTTP 202{': ' + message if message else ''})")
    return resp.json()


def enc(locator: str) -> str:
    return quote(locator, safe="")

# ============================================================
# FOSSA data
# ============================================================


def get_projects() -> List[Dict]:
    """Projects from /v2/projects (all, or filtered by --title)."""
    projects, page = [], 1
    while True:
        params = {"page": page, "count": 100}
        if args.title:
            params["title"] = args.title
        batch = fossa_get("/v2/projects", params).get("projects") or []
        if not batch:
            return projects
        projects += batch
        page += 1



# Project locator -> title as shown in the FOSSA UI; filled in by main(), used by the reports.
project_titles: Dict[str, str] = {}


# Project locator -> default branch as set in FOSSA; filled in by main() for --default-branch / --max-branches.
project_branches: Dict[str, str] = {}


def skipped_by_option(locator: str) -> bool:
    """Whether --skip-project matches the project's locator or its title."""
    names = [locator] + ([project_titles[locator]] if project_titles.get(locator) else [])
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in args.skip_project for name in names)


def lookup_project_branch(locator: str) -> Optional[str]:
    """The project's default branch in FOSSA, or None when FOSSA has none set for it.
    A failed request raises (requests.RequestException / ValueError), so it isn't taken for "none set"."""
    data = fossa_get("/v2/projects", {"locators[]": locator, "count": 5})
    return next((p.get("branch") for p in data.get("projects") or [] if p.get("id") == locator), None)


def lookup_project_title(locator: str) -> Optional[str]:
    """The project's FOSSA title, or None when it can't be looked up (the reports then show the locator)."""
    try:
        data = fossa_get("/v2/projects", {"locators[]": locator, "count": 5})
    except (requests.RequestException, ValueError):
        return None
    return next((p.get("title") for p in data.get("projects") or [] if p.get("id") == locator), None)


def report_projects(comparisons: List[Dict], skipped: List[Dict]) -> List[Dict]:
    """The projects a report covers, as {id, title}, in first-seen order."""
    seen: Dict[str, None] = {}
    for item in comparisons + skipped:
        seen.setdefault(item["project"], None)
    return [{"id": loc, "title": project_titles.get(loc) or loc, "url": project_url(loc)} for loc in seen]


def project_url(locator: str) -> str:
    """The project's page in the FOSSA app."""
    return f"{FOSSA_API.removesuffix('/api')}/projects/{enc(locator)}"

REVISIONS_PAGE = 1000  # the revisions endpoint's maximum count, applied per ref


def get_revisions(project_locator: str) -> Dict[str, List[Dict]]:
    """Revisions grouped per ref, sorted oldest → newest by createdAt. Keys are 'branch:<ref>' / 'tag:<ref>'.

    The endpoint returns at most REVISIONS_PAGE revisions per ref; `offset` pages further,
    so keep fetching while any ref filled its page.
    """
    kinds = ["branch", "tag"] if args.include_tags and not args.max_branches else ["branch"]
    merged: Dict[str, Dict[str, Dict]] = {}
    offset = 0
    while True:
        data = fossa_get(f"/projects/{enc(project_locator)}/revisions",
                         {"count": REVISIONS_PAGE, "offset": offset})
        full_page = False
        for kind in kinds:
            for ref, revs in (data.get(kind) or {}).items():
                if args.branch and ref not in args.branch:
                    continue
                if args.default_branch and (kind != "branch" or ref != project_branches.get(project_locator)):
                    continue
                full_page |= len(revs or []) >= REVISIONS_PAGE
                bucket = merged.setdefault(f"{kind}:{ref}", {})
                for r in revs or []:
                    bucket[r["locator"]] = r
        if not full_page:
            break
        offset += REVISIONS_PAGE
    return {ref: sorted(revs.values(), key=lambda r: r.get("createdAt") or "")
            for ref, revs in merged.items() if revs}


def fetch_dependencies(revision_locator: str) -> Tuple[List[Dict], int]:
    deps, page, total = [], 1, 0
    while True:
        data = fossa_get(f"/v2/revisions/{enc(revision_locator)}/dependencies", {"page": page, "count": 500})
        batch = data.get("dependencies") or []
        total = data.get("total") or 0
        deps += batch
        if not batch or len(deps) >= total:
            return deps, total
        page += 1


def get_dependencies(revision_locator: str, attempts: int = 3) -> Optional[List[Dict]]:
    """Dependencies of a revision, or None when FOSSA keeps returning an incomplete list.

    The API has been seen to transiently return an empty or short list for a resolved
    revision, which would show up as components removed and then re-added. Short lists
    (fewer than the advertised total) are retried and then rejected, so the caller can
    skip the comparison instead of reporting phantom changes. An empty list with a total
    of 0 uses the full retry budget, then is accepted as a genuinely empty revision.
    """
    for attempt in range(1, attempts + 1):
        deps, total = fetch_dependencies(revision_locator)
        if len(deps) >= total and (deps or attempt == attempts):
            return deps
        if attempt < attempts:
            time.sleep(2 * attempt)
    print(f"  ! {revision_locator}: FOSSA returned {len(deps)} of {total} dependencies after "
          f"{attempts} attempts; skipping comparisons with this revision", file=sys.stderr)
    return None


ISSUE_CATEGORIES = ["vulnerability", "licensing", "quality"]
ISSUES_PAGE = 100


def get_issues(revision_locator: str) -> List[Dict]:
    """Active (not ignored) issues of a revision in every category, each tagged with its `category`.

    `scope[revision]` takes the bare revision id (the part after '$'); the full locator gives 404.
    """
    project, _, revision = revision_locator.rpartition("$")
    issues: List[Dict] = []
    for category in ISSUE_CATEGORIES:
        page = 1
        while True:
            batch = fossa_get("/v2/issues", {
                "category": category, "scope[type]": "project", "scope[id]": project,
                "scope[revision]": revision, "status": "active", "page": page, "count": ISSUES_PAGE,
            }).get("issues") or []
            issues += [{**issue, "category": category} for issue in batch]
            if len(batch) < ISSUES_PAGE:
                break
            page += 1
    return issues


def created_at(revision: Dict) -> datetime:
    return datetime.fromisoformat(revision["createdAt"].replace("Z", "+00:00"))

# ============================================================
# Locators → purls
# ============================================================

PURL_TYPES = {
    "mvn": "maven", "npm": "npm", "pip": "pypi", "gem": "gem", "go": "golang",
    "nuget": "nuget", "cargo": "cargo", "comp": "composer", "pod": "cocoapods",
    "hex": "hex", "pub": "pub", "conda": "conda", "hackage": "hackage", "swift": "swift",
}


def split_locator(locator: str) -> Tuple[str, str, str]:
    """'mvn+org.foo:bar$1.0' → ('mvn', 'org.foo:bar', '1.0')."""
    fetcher, _, rest = locator.partition("+")
    package, _, version = rest.rpartition("$") if "$" in rest else (rest, "", "")
    return fetcher, package, version


def to_purl(locator: str) -> str:
    fetcher, package, version = split_locator(locator)
    at_version = f"@{quote(version, safe='')}" if version else ""
    ptype = PURL_TYPES.get(fetcher)
    if fetcher == "git":
        host, _, path = package.partition("/")
        path = re.sub(r"\.git$", "", path)
        if host == "github.com" and path:
            return f"pkg:github/{path}{at_version}"
        return f"pkg:generic/{quote(package, safe='')}{at_version}?vcs_url={quote('git+https://' + package, safe='')}"
    if not ptype:
        return ""
    if ptype == "maven" and ":" in package:
        group, _, artifact = package.partition(":")
        return f"pkg:maven/{group}/{artifact}{at_version}"
    if ptype == "npm" and package.startswith("@"):
        scope, _, name = package.partition("/")
        return f"pkg:npm/%40{scope[1:]}/{name}{at_version}"
    if ptype == "golang":
        return f"pkg:golang/{package}{at_version}"
    return f"pkg:{ptype}/{quote(package, safe='')}{at_version}"

# ============================================================
# Diff
# ============================================================


def index(deps: Iterable[Dict]) -> Dict[str, Dict[str, Dict]]:
    """Key each dependency by its locator without the version, then by version.

    A package can be present in several versions at once (e.g. npm resolving it through
    different dependency paths), so every version is kept.
    """
    out: Dict[str, Dict[str, Dict]] = {}
    for d in deps:
        fetcher, package, version = split_locator(d["locator"])
        out.setdefault(f"{fetcher}+{package}", {})[version] = d
    return out


def licenses(dep: Optional[Dict]) -> str:
    if dep is None:
        return ""
    return ";".join(sorted(dep.get("licenses") or [])) or UNKNOWN_LICENSE


def depth(dep: Optional[Dict]) -> str:
    if dep is None:
        return ""
    return "direct" if dep.get("depth") == 1 else "transitive"


def compare(key: str, a: Optional[Dict], b: Optional[Dict]) -> List[Dict]:
    """Change rows for one component between two revisions (a: old, b: new)."""
    a_ver = split_locator(a["locator"])[2] if a else ""
    b_ver = split_locator(b["locator"])[2] if b else ""
    changes = []
    if a is None:
        changes.append("added")
    elif b is None:
        changes.append("removed")
    else:
        if a_ver != b_ver:
            changes.append("updated")
        if licenses(a) != licenses(b):
            changes.append("license_changed")
        if depth(a) != depth(b):
            changes.append("depth_changed")
        if not changes and args.include_unchanged:
            changes.append("unchanged")
    return [component_row(key, a, b, change) for change in changes]


def component_row(key: str, a: Optional[Dict], b: Optional[Dict], change: str) -> Dict:
    current = b or a
    return {
        "change": change,
        "name": current.get("title") or split_locator(current["locator"])[1],
        "purl": to_purl(current["locator"]),
        "package": key,
        "from_version": split_locator(a["locator"])[2] if a else "",
        "to_version": split_locator(b["locator"])[2] if b else "",
        "from_licenses": licenses(a),
        "to_licenses": licenses(b),
        "from_depth": depth(a),
        "to_depth": depth(b),
    }


def inventory(deps: Dict[str, Dict[str, Dict]]) -> List[Dict]:
    """change=baseline rows for every component of a single revision (--baseline): one per installed version."""
    return [component_row(key, None, deps[key][version], "baseline")
            for key in sorted(deps) for version in sorted(deps[key], key=version_key)]


def diff(old: Dict[str, Dict[str, Dict]], new: Dict[str, Dict[str, Dict]]) -> List[Dict]:
    rows = []
    for key in sorted(old.keys() | new.keys()):
        a_versions, b_versions = old.get(key, {}), new.get(key, {})
        if len(a_versions) <= 1 and len(b_versions) <= 1:
            # The usual case: one version on each side, so a version change is an update.
            a = next(iter(a_versions.values()), None)
            b = next(iter(b_versions.values()), None)
            rows += compare(key, a, b)
        else:
            # Several versions installed side by side (e.g. a pinned 1.35.0 next to a moving
            # 1.43.x). Identical versions match first; the remaining old and new versions are
            # paired in version order as updates; only what is left over is removed / added.
            both = a_versions.keys() & b_versions.keys()
            a_rest = sorted(a_versions.keys() - both, key=version_key)
            b_rest = sorted(b_versions.keys() - both, key=version_key)
            pairs = [(v, v) for v in sorted(both, key=version_key)] + list(zip(a_rest, b_rest))
            pairs += [(v, None) for v in a_rest[len(b_rest):]] + [(None, v) for v in b_rest[len(a_rest):]]
            # '' is a valid version (a versionless locator), so test for None, not truthiness.
            for a_ver, b_ver in pairs:
                rows += compare(key, a_versions.get(a_ver) if a_ver is not None else None,
                                b_versions.get(b_ver) if b_ver is not None else None)
    return rows

# ============================================================
# Issue diff
# ============================================================
#   FOSSA's own compare endpoints report issues per package version, so a CVE that
#   survives a version bump shows as remediated + new. Here an issue is keyed on what it
#   is and the package without version, so it shows as carried_over instead.

ISSUE_CHANGE_ORDER = ["new", "fixed", "carried_over", "unchanged", "baseline"]
SEVERITY_ORDER = ["critical", "high", "medium", "low", "unknown", ""]

IssueKey = Tuple[str, str, str]


def issue_package(issue: Dict) -> Tuple[str, str]:
    """Package without version and the version, from the issue's source locator."""
    fetcher, package, version = split_locator((issue.get("source") or {}).get("id") or "")
    return f"{fetcher}+{package}", version


def issue_key(issue: Dict) -> IssueKey:
    """(category, what the issue is, package without version)."""
    category = issue["category"]
    if category == "vulnerability":
        what = issue.get("vulnId") or issue.get("cve") or issue.get("title") or ""
    elif category == "licensing":
        what = f"{issue.get('type') or ''}|{issue.get('license') or ''}"
    else:
        what = issue.get("type") or ""
    return category, what, issue_package(issue)[0]


def index_issues(issues: Iterable[Dict]) -> Dict[IssueKey, Dict[str, Dict]]:
    """Key each issue by issue_key(), then by package version (co-installed versions are kept apart)."""
    out: Dict[IssueKey, Dict[str, Dict]] = {}
    for issue in issues:
        out.setdefault(issue_key(issue), {}).setdefault(issue_package(issue)[1], issue)
    return out


def severity_rank(severity: str) -> int:
    return SEVERITY_ORDER.index(severity) if severity in SEVERITY_ORDER else len(SEVERITY_ORDER)


def compare_issue(key: IssueKey, a: Optional[Dict], b: Optional[Dict]) -> Optional[Dict]:
    """Change row for one issue between two revisions (a: old, b: new), or None when unchanged."""
    a_ver = issue_package(a)[1] if a else ""
    b_ver = issue_package(b)[1] if b else ""
    if a is None:
        change = "new"
    elif b is None:
        change = "fixed"
    elif a_ver != b_ver:
        change = "carried_over"
    elif args.include_unchanged:
        change = "unchanged"
    else:
        return None
    return issue_row(key, a, b, change)


def issue_row(key: IssueKey, a: Optional[Dict], b: Optional[Dict], change: str) -> Dict:
    a_ver = issue_package(a)[1] if a else ""
    b_ver = issue_package(b)[1] if b else ""
    current = b or a
    category = key[0]
    vuln = category == "vulnerability"
    source = current.get("source") or {}
    remediation = current.get("remediation") or {}
    if vuln:
        title = current.get("title")
    elif category == "licensing":
        title = current.get("license")
    else:
        title = current.get("title")
    return {
        "category": category,
        "change": change,
        "issue": ((current.get("cve") or current.get("vulnId")) if vuln else current.get("type")) or "",
        "title": title or "",
        "severity": (current.get("severity") or "") if vuln else "",
        "cvss": current.get("cvss") if vuln and current.get("cvss") is not None else "",
        "package": key[2],
        "name": source.get("name") or split_locator(source.get("id") or "")[1],
        "purl": to_purl(source.get("id") or ""),
        "from_version": a_ver,
        "to_version": b_ver,
        "depth": "direct" if ((current.get("depths") or {}).get("direct") or 0) > 0 else "transitive",
        "fix_version": remediation.get("completeFix") or remediation.get("partialFix") or "",
        "url": (b or {}).get("url") or (a or {}).get("url") or "",
    }


def version_key(version: str) -> Tuple[List[Tuple[int, object]], str]:
    """Natural sort key, so "9" sorts before "10" and "2.10.0" after "2.9.1".

    Only ASCII digit runs are compared as numbers (str.isdigit() also accepts e.g. "²"),
    and the original string breaks ties ("1.0" vs "1.00"), so the order is always stable.
    """
    parts = [(0, int(part)) if re.fullmatch(r"[0-9]+", part) else (1, part)
             for part in re.split(r"([0-9]+)", version) if part]
    return parts, version


def diff_issues(old: Dict[IssueKey, Dict[str, Dict]], new: Dict[IssueKey, Dict[str, Dict]]) -> List[Dict]:
    """Issue change rows, sorted by change then severity.

    Per key, versions present on both sides are matched first (unchanged); the remaining
    old and new versions are paired in version order (carried_over), and what is left is
    fixed (old only) or new (new only).
    """
    rows = []
    for key in sorted(old.keys() | new.keys()):
        a_versions, b_versions = old.get(key, {}), new.get(key, {})
        both = a_versions.keys() & b_versions.keys()
        a_rest = [a_versions[v] for v in sorted(a_versions.keys() - both, key=version_key)]
        b_rest = [b_versions[v] for v in sorted(b_versions.keys() - both, key=version_key)]
        matched = [(a_versions[v], b_versions[v]) for v in sorted(both, key=version_key)] + list(zip(a_rest, b_rest))
        matched += [(a, None) for a in a_rest[len(b_rest):]] + [(None, b) for b in b_rest[len(a_rest):]]
        rows += [row for row in (compare_issue(key, a, b) for a, b in matched) if row]
    return sorted(rows, key=issue_row_order)


def issue_row_order(r: Dict) -> Tuple:
    return (ISSUE_CHANGE_ORDER.index(r["change"]), severity_rank(r["severity"]),
            r["package"], r["issue"] or "", r["to_version"] or r["from_version"])


def issue_inventory(issues: Dict[IssueKey, Dict[str, Dict]]) -> List[Dict]:
    """change=baseline rows for every active issue of a single revision (--baseline)."""
    return sorted((issue_row(key, None, issue, "baseline") for key, versions in issues.items()
                   for issue in versions.values()), key=issue_row_order)

# ============================================================
# Reports (HTML / Markdown)
# ============================================================

CHANGE_ORDER = ["license_changed", "added", "removed", "updated", "depth_changed", "unchanged", "baseline"]
# Not changes: only listed in totals when there are any.
OPTIONAL_CHANGES = ("unchanged", "baseline")


def issue_rows_of(comparisons: List[Dict]) -> List[Dict]:
    return [r for c in comparisons for r in c.get("issues") or []]


def report_title() -> str:
    return "Revision component and issue changes" if args.issues else "Revision component changes"


def report_meta(comparisons: List[Dict], rows: List[Dict], issue_rows: Optional[List[Dict]] = None) -> Dict:
    """Run metadata and totals; issue_rows defaults to every issue row of the comparisons."""
    totals = {c: 0 for c in CHANGE_ORDER}
    for row in rows:
        totals[row["change"]] = totals.get(row["change"], 0) + 1
    meta = {
        "version": __version__,
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "start": args.start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if args.start else "(no lower bound)",
        "end": args.end.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if args.end else "(now)",
        "mode": "summary" if args.summary else "consecutive",
        "projects": len({c["project"] for c in comparisons}),
        "comparisons": len(comparisons),
        "totals": {k: v for k, v in totals.items() if v or k not in OPTIONAL_CHANGES},
    }
    if issue_rows is None:
        issue_rows = issue_rows_of(comparisons)
    # When the same change shows up on several branches, the totals above count it per branch;
    # also give the unique count (per project), which is what the org index reports. Component
    # and issue rows are checked apart, with the index's identities.
    unique = counts(once_per_project(rows, COMPONENT_ONCE_KEY))
    unique_issues = counts(once_per_project(issue_rows, ISSUE_ONCE_KEY)) if args.issues else {}
    repeated = rows if sum(unique.values()) < len(rows) else []
    repeated_issues = issue_rows if sum(unique_issues.values()) < len(issue_rows) and args.issues else []
    if repeated or repeated_issues:
        meta["unique"] = {"rows": len(rows)} if repeated else {}
        meta["unique"]["branches"] = len({(r["project"], r["branch"]) for r in repeated + repeated_issues})
        if repeated:
            meta["unique"].update(count=sum(unique.values()),
                                  totals={k: unique[k] for k in CHANGE_ORDER if unique.get(k)})
        if repeated_issues:
            meta["unique"].update(issue_rows=len(issue_rows), issue_count=sum(unique_issues.values()),
                                  issue_totals={k: unique_issues[k] for k in ISSUE_CHANGE_ORDER
                                                if unique_issues.get(k)})
    if args.issues:
        issue_totals = counts(issue_rows)
        meta["issue_totals"] = {k: issue_totals.get(k, 0) for k in ISSUE_CHANGE_ORDER
                                if issue_totals.get(k) or k not in OPTIONAL_CHANGES}
    return meta


def unique_note(u: Dict) -> str:
    """The Markdown text of report_meta()'s unique count (component rows, issue rows or both)."""
    parts = []
    if "count" in u:
        parts.append(f"{u['rows']} change rows across {u['branches']} branches · {u['count']} unique ("
                     + ", ".join(f"{v} {k}" for k, v in u["totals"].items()) + ")")
    if "issue_count" in u:
        across = "" if "count" in u else f" across {u['branches']} branches"
        parts.append(f"{u['issue_rows']} issue rows{across} · {u['issue_count']} unique ("
                     + ", ".join(f"{v} {k}" for k, v in u["issue_totals"].items()) + ")")
    return "; ".join(parts) + ". The same change on several branches is counted once in the org summary."


def counts(rows: List[Dict]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for row in rows:
        out[row["change"]] = out.get(row["change"], 0) + 1
    return out


def fmt_counts(c: Dict[str, int]) -> str:
    sym = {"added": "+", "removed": "−", "updated": "~", "license_changed": "L", "depth_changed": "D"}
    parts = [f"{sym[k]}{c[k]}" for k in sym if c.get(k)]
    if c.get("baseline"):
        parts.append(f"baseline {c['baseline']}")
    return " ".join(parts) or "no changes"


def fmt_issue_counts(c: Optional[Dict[str, int]]) -> str:
    """Issue counts for one comparison; None means its issues could not be fetched."""
    if c is None:
        return "issues not compared"
    labels = {"new": "+{} new", "fixed": "−{} fixed", "carried_over": "~{} carried", "baseline": "baseline {}"}
    parts = [fmt.format(c[k]) for k, fmt in labels.items() if c.get(k)]
    return "issues " + " ".join(parts) if parts else "no issue changes"


def md_cell(value: str) -> str:
    return (value or "").replace("|", "\\|").replace("\n", " ")


def md_link_text(value: str) -> str:
    """Text safe inside a Markdown link label: no nested links, emphasis or HTML from API-supplied titles."""
    return re.sub(r"([\\`*_\[\]<>()!|])", r"\\\1", (value or "").replace("\n", " "))


def md_from_to(a: str, b: str) -> str:
    a, b = md_cell(a).replace(";", ", "), md_cell(b).replace(";", ", ")
    return (a or "—") if a == b else f"{a or '—'} → {b or '—'}"


def md_values(row: Dict, field: str) -> str:
    """from → to of one field; a baseline row (no older revision) shows the current value only."""
    if row["change"] == "baseline":
        return md_cell(row[f"to_{field}"]).replace(";", ", ") or "—"
    return md_from_to(row[f"from_{field}"], row[f"to_{field}"])


def comparison_label(c: Dict) -> str:
    """`a` → `b` for a diff; baseline (single scan): `b` for a --baseline inventory."""
    if c.get("baseline"):
        return f"baseline (single scan): `{short(c['to_revision'])}`"
    return f"`{short(c['from_revision'])}` → `{short(c['to_revision'])}`"


def md_issue(row: Dict) -> str:
    """The issue id, linked to the issue in FOSSA when there is a URL."""
    url = row["url"] or ""
    if not url.startswith("https://"):
        return md_cell(row["issue"])
    return f"[{md_cell(row['issue'])}]({url.replace(' ', '%20').replace('(', '%28').replace(')', '%29').replace('|', '%7C')})"


def issue_sort_key(row: Dict) -> Tuple:
    return severity_rank(row["severity"]), row["package"], row["issue"]


def md_not_compared(skipped: List[Dict], name: Callable[[str], str], where: str) -> List[str]:
    """The "Not compared" section: what was left out, then the informational notes apart."""
    not_compared, notes = split_skipped(skipped)
    row = lambda x: f"| {name(x['project'])} | {md_cell(x['branch'])} | {md_cell(x['reason'])} |"  # noqa: E731
    out = []
    if not_compared:
        out += ["## Not compared", "", f"These were skipped, so the changes {where} may be incomplete.", "",
                "| Project | Branch | Reason |", "|---|---|---|", *map(row, not_compared), ""]
    if notes:
        out += [f"{'###' if not_compared else '##'} Notes", "",
                f"Informational only: they don't make the changes {where} incomplete.", "",
                "| Project | Branch | Note |", "|---|---|---|", *map(row, notes), ""]
    return out


def write_markdown(path: str, comparisons: List[Dict], rows: List[Dict], skipped: List[Dict],
                   index_link: bool = False) -> None:
    """The per-run report; index_link adds a link back to the org summary (--output-dir)."""
    projects = report_projects(comparisons, skipped)
    meta = report_meta(comparisons, rows)
    issue_totals = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in meta.get("issue_totals", {}).items())
    out = [
        *(["[← All projects](../index.md)", ""] if index_link else []),
        f"# {report_title()}",
        "",
        f"- **Range:** {meta['start']} → {meta['end']}",
        f"- **Mode:** {meta['mode']}",
        f"- **Project{'s' if len(projects) != 1 else ''}:** " + (", ".join(
            f"[{md_link_text(p['title'])}]({p['url']})" + (f" (`{md_cell(p['id'])}`)" if p["title"] != p["id"] and len(projects) == 1 else "")
            for p in projects[:5]) + (f" and {len(projects) - 5} more" if len(projects) > 5 else "") or "none"),
        f"- **Projects:** {meta['projects']}, **comparisons:** {meta['comparisons']}",
        *([f"- **Issues:** {issue_totals}"] if args.issues else []),
        f"- **Generated:** {meta['generated']} by revision_compare.py {meta['version']}",
        "",
        "| Change | Count |",
        "|---|---:|",
        *[f"| {k} | {v} |" for k, v in meta["totals"].items()],
        "",
        *([f"_{unique_note(meta['unique'])}_", ""] if meta.get("unique") else []),
    ]
    out += md_not_compared(skipped, md_cell, "below")
    if args.issues:
        new_issues = sorted((r for r in issue_rows_of(comparisons) if r["change"] == "new"), key=issue_sort_key)
        out += ["## New issues", ""]
        if new_issues:
            out += ["| Project | Branch | Issue | Severity | Package | Version | Fix |", "|---|---|---|---|---|---|---|"]
            out += [f"| {md_cell(r['project'])} | {md_cell(r['branch'])} | {md_issue(r)} | {md_cell(r['severity']) or '—'} | "
                    f"`{md_cell(r['package'])}` | {md_cell(r['to_version']) or '—'} | {md_cell(r['fix_version']) or '—'} |"
                    for r in new_issues]
        else:
            out.append("No new issues.")
        out.append("")
    lic = [r for r in rows if r["change"] == "license_changed"]
    if lic:
        out += ["## License changes", "",
                "| Project | Branch | Component | Version | Licenses |", "|---|---|---|---|---|"]
        out += [f"| {md_cell(r['project'])} | {md_cell(r['branch'])} | {md_cell(r['name'])} | "
                f"{md_from_to(r['from_version'], r['to_version'])} | {md_from_to(r['from_licenses'], r['to_licenses'])} |"
                for r in lic]
        out.append("")

    by_ref: Dict[Tuple[str, str], List[Dict]] = {}
    for c in comparisons:
        by_ref.setdefault((c["project"], c["branch"]), []).append(c)
    for (project, branch), comps in by_ref.items():
        title = project_titles.get(project) or project
        heading = f"[{md_link_text(title)}]({project_url(project)})" + (f" (`{md_cell(project)}`)" if title != project else "")
        out += [f"## {heading} — `{branch}`", ""]
        out += [f"- {comparison_label(c)}: {fmt_counts(c['counts'])}"
                + (f" · {fmt_issue_counts(c['issue_counts'])}" if args.issues else "")
                + (" · issue baseline uncertain" if c.get("issue_baseline_uncertain") else "") for c in comps]
        out.append("")
        for c in comps:
            changed = [r for r in c["rows"] if r["change"] != "unchanged"]
            issues = [r for r in c.get("issues") or [] if r["change"] != "unchanged"]
            if not changed and not issues:
                continue
            out += [f"### {comparison_label(c)}", ""]
            if issues:
                out += ["**Issues**", ""]
                if c.get("issue_baseline_uncertain"):
                    out += [f"_Issue baseline uncertain: the older scan `{short(c['from_revision'])}` has no issues "
                            "in FOSSA, so issues shown as new may already have existed._", ""]
                out += ["| Change | Category | Issue | Title | Severity | Package | Version | Fix |",
                        "|---|---|---|---|---|---|---|---|"]
                out += [f"| {r['change']} | {r['category']} | {md_issue(r)} | {md_cell(r['title']) or '—'} | "
                        f"{md_cell(r['severity']) or '—'} | `{md_cell(r['package'])}` | "
                        f"{md_values(r, 'version')} | {md_cell(r['fix_version']) or '—'} |"
                        for r in issues]
                unchanged = len(c["issues"]) - len(issues)
                if unchanged:
                    out.append(f"\n_{unchanged} unchanged issue(s) omitted._")
                out.append("")
            if not changed:
                continue
            if args.issues:
                out += ["**Components**", ""]
            out += ["| Change | Component | purl | Version | Licenses | Depth |", "|---|---|---|---|---|---|"]
            for r in changed:
                out.append(
                    f"| {r['change']} | {md_cell(r['name'])} | `{md_cell(r['purl'])}` | "
                    f"{md_values(r, 'version')} | {md_values(r, 'licenses')} | {md_values(r, 'depth')} |")
            unchanged = len(c["rows"]) - len(changed)
            if unchanged:
                out.append(f"\n_{unchanged} unchanged component(s) omitted._")
            out.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))


# Shared by the per-project report and the org summary (index.html).
REPORT_CSS = """:root {
  --bg: #ffffff; --fg: #1f2328; --muted: #656d76; --border: #d0d7de; --panel: #f6f8fa;
  --added: #1a7f37; --added-bg: #dafbe1; --removed: #cf222e; --removed-bg: #ffebe9;
  --updated: #9a6700; --updated-bg: #fff8c5; --license: #8250df; --license-bg: #fbefff;
  --depth: #0969da; --depth-bg: #ddf4ff; --unchanged: #656d76; --unchanged-bg: #f6f8fa;
  --baseline: #3e5f8a; --baseline-bg: #e6edf6;
  --critical: #a40e26; --critical-bg: #ffdce0; --high: #bc4c00; --high-bg: #fff1e5;
  --medium: #9a6700; --medium-bg: #fff8c5; --low: #0969da; --low-bg: #ddf4ff;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0d1117; --fg: #e6edf3; --muted: #8d96a0; --border: #30363d; --panel: #161b22;
    --added: #3fb950; --added-bg: #12261e; --removed: #f85149; --removed-bg: #2d1214;
    --updated: #d29922; --updated-bg: #2b2111; --license: #bc8cff; --license-bg: #231a35;
    --depth: #58a6ff; --depth-bg: #0c2341; --unchanged: #8d96a0; --unchanged-bg: #161b22;
    --baseline: #9fb6d6; --baseline-bg: #1b2535;
    --critical: #ff7b72; --critical-bg: #3d1116; --high: #ffa657; --high-bg: #3a2410;
    --medium: #d29922; --medium-bg: #2b2111; --low: #58a6ff; --low-bg: #0c2341;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--bg); color: var(--fg);
  font: 14px/1.5 -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif; }
main { max-width: 1200px; margin: 0 auto; padding: 24px 16px 64px; }
h1 { font-size: 24px; margin: 0 0 4px; }
h2 { font-size: 18px; margin: 32px 0 8px; padding-bottom: 6px; border-bottom: 1px solid var(--border); }
.meta { color: var(--muted); margin-bottom: 20px; }
.cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(130px, 1fr)); gap: 10px; }
.card { border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px; background: var(--panel); }
.card .n { font-size: 24px; font-weight: 600; }
.card .l { color: var(--muted); font-size: 12px; }
.filters { position: sticky; top: 0; z-index: 1; background: var(--bg); padding: 12px 0;
  border-bottom: 1px solid var(--border); display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; margin-top: 20px; }
.filters select, .filters input[type=search] { background: var(--panel); color: var(--fg);
  border: 1px solid var(--border); border-radius: 6px; padding: 5px 8px; font: inherit; max-width: 100%; }
.filters label { white-space: nowrap; }
.filters input[type=search] { flex: 1 1 220px; }
.timeline { color: var(--muted); margin: 4px 0 8px; }
details { border: 1px solid var(--border); border-radius: 8px; margin: 8px 0; background: var(--bg); }
summary { cursor: pointer; padding: 8px 12px; background: var(--panel); border-radius: 8px; }
details[open] summary { border-bottom: 1px solid var(--border); border-radius: 8px 8px 0 0; }
.scroll { overflow-x: auto; }
table { width: 100%; min-width: 760px; border-collapse: collapse; font-size: 13px; }
th, td { text-align: left; padding: 6px 10px; border-bottom: 1px solid var(--border); vertical-align: top; }
th { color: var(--muted); font-weight: 600; cursor: pointer; user-select: none; white-space: nowrap; }
td.purl { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; word-break: break-all; }
code { font-family: ui-monospace, SFMono-Regular, Menlo, monospace; font-size: 12px; }
.badge { display: inline-block; padding: 1px 8px; border-radius: 10px; font-size: 12px; font-weight: 600; white-space: nowrap; }
.added { color: var(--added); background: var(--added-bg); }
.removed { color: var(--removed); background: var(--removed-bg); }
.updated { color: var(--updated); background: var(--updated-bg); }
.license_changed { color: var(--license); background: var(--license-bg); }
.depth_changed { color: var(--depth); background: var(--depth-bg); }
.unchanged { color: var(--unchanged); background: var(--unchanged-bg); }
.baseline { color: var(--baseline); background: var(--baseline-bg); }
.new { color: var(--removed); background: var(--removed-bg); }
.fixed { color: var(--added); background: var(--added-bg); }
.carried_over { color: var(--updated); background: var(--updated-bg); }
.sev-critical { color: var(--critical); background: var(--critical-bg); }
.sev-high { color: var(--high); background: var(--high-bg); }
.sev-medium { color: var(--medium); background: var(--medium-bg); }
.sev-low { color: var(--low); background: var(--low-bg); }
.sev-unknown { color: var(--unchanged); background: var(--unchanged-bg); }
.cards-label, .table-label { color: var(--muted); font-size: 12px; font-weight: 600; text-transform: uppercase;
  letter-spacing: .04em; margin: 14px 0 6px; }
.table-label { margin: 10px 12px 4px; }
.sub { color: var(--muted); font-size: 12px; }
a { color: var(--depth); }
.arrow { color: var(--muted); }
.empty { color: var(--muted); padding: 12px; }
.unique-note { margin: 8px 0 0; }
.uncertain { margin: 0 12px 6px; color: var(--updated); }
.project { font-size: 16px; font-weight: 600; margin: 2px 0 4px; }
.sub-inline { color: var(--muted); font-size: 12px; font-weight: 400; font-family: ui-monospace, SFMono-Regular, Menlo, monospace; }
details.skipped { border: 0; background: transparent; margin: 0; }
details.skipped > summary { background: transparent; padding: 0; border-radius: 0; }
details.skipped[open] > summary { border-bottom: 0; }
details.skipped > summary h2 { display: inline-block; border-bottom: 0; margin-bottom: 4px; }
details.skipped > summary .meta { display: block; margin: 0 0 8px; }
@media print {
  .filters { display: none; }
  details { break-inside: avoid; }
  details > summary { list-style: none; }
}
"""


# Shared by both HTML templates: the collapsed "Not compared" section. Informational notes are
# listed after what was skipped, tagged "note", and alone they are titled "Notes".
NOT_COMPARED_JS = """function notCompared(skipped, where, cell) {
  const missed = skipped.filter(x => x.kind !== "info"), notes = skipped.filter(x => x.kind === "info");
  const title = missed.length ? `Not compared (${missed.length})` + (notes.length ? ` · ${notes.length} note(s)` : "")
    : `Notes (${notes.length})`;
  const intro = missed.length ? `These were skipped, so the changes ${where} may be incomplete.`
    : `Informational only: they don't make the changes ${where} incomplete.`;
  const row = (x, tag) => `<tr><td>${cell(x.project)}</td><td>${esc(x.branch)}</td><td>${tag}${esc(x.reason)}</td></tr>`;
  return `<details class="skipped"><summary><h2>${title}</h2>
    <span class="meta">${intro} Click to expand.</span></summary>
    <div class="scroll"><table>
    <tr><th>Project</th><th>Branch</th><th>Reason</th></tr>
    ${missed.map(x => row(x, "")).join("")}${notes.map(x => row(x, `<span class="badge unchanged">note</span> `)).join("")}
  </table></div></details>`;
}
"""


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
__STYLE__</style>
</head>
<body>
<main>
__NAV__<h1>__TITLE__</h1>
<div class="project" id="project"></div>
<div class="meta" id="meta"></div>
<div class="cards-label" id="cards-label" hidden>Components</div>
<div class="cards" id="cards"></div>
<div class="meta unique-note" id="unique-note" hidden></div>
<div id="issue-cards"></div>
<div id="skipped"></div>
<div id="new-issues"></div>
<div id="license"></div>
<div class="filters">
  <select id="f-project" aria-label="Project"><option value="">All projects</option></select>
  <span id="f-changes"></span>
  <input type="search" id="f-search" placeholder="Search component or purl">
</div>
<div id="groups"></div>
</main>
<script>
const DATA = __DATA__;
const LABELS = {added: "added", removed: "removed", updated: "updated", license_changed: "license changed",
  depth_changed: "depth changed", unchanged: "unchanged", new: "new", fixed: "fixed", carried_over: "carried over",
  baseline: "baseline"};
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;","'":"&#39;"}[c]));
const short = loc => loc.slice(loc.lastIndexOf("$") + 1);
const lic = s => (s || "").split(";").join(", ");
const fromTo = (a, b) => a === b ? esc(a || "—") : `${esc(a || "—")} <span class="arrow">→</span> ${esc(b || "—")}`;
const badge = c => `<span class="badge ${c}">${LABELS[c] || c}</span>`;
// A baseline row has no older revision: show the current value only.
const vals = (r, f, fmt = x => x) => r.change === "baseline" ? esc(fmt(r["to_" + f]) || "—")
  : fromTo(fmt(r["from_" + f]), fmt(r["to_" + f]));
const pairLabel = c => c.baseline ? `baseline (single scan): <code>${esc(short(c.to_revision))}</code>`
  : `<code>${esc(short(c.from_revision))}</code> → <code>${esc(short(c.to_revision))}</code>`;
const SEVERITIES = ["critical", "high", "medium", "low", "unknown"];
const sevRank = s => SEVERITIES.includes(s) ? SEVERITIES.indexOf(s) : SEVERITIES.length;
const sevBadge = s => s ? `<span class="badge sev-${SEVERITIES.includes(s) ? s : "unknown"}">${esc(s)}</span>` : "—";
const issueLink = r => (r.url || "").startsWith("https://")
  ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.issue)}</a>` : esc(r.issue);
const pkg = r => `${esc(r.name)}<div class="sub">${esc(r.package)}</div>`;
const m = DATA.meta;
const titles = Object.fromEntries(DATA.projects.map(p => [p.id, p.title]));
const projectName = loc => titles[loc] || loc;
const urls = Object.fromEntries(DATA.projects.map(p => [p.id, p.url]));
const projectLink = (loc, text) => (urls[loc] || "").startsWith("https://")
  ? `<a href="${esc(urls[loc])}" target="_blank" rel="noopener">${text}</a>` : text;
const projectLabel = p => p.title !== p.id
  ? `${projectLink(p.id, esc(p.title))} <span class="sub-inline">${esc(p.id)}</span>` : projectLink(p.id, esc(p.id));
if (DATA.projects.length === 1) {
  document.getElementById("project").innerHTML = `Project: ${projectLabel(DATA.projects[0])}`;
  document.title = `${DATA.projects[0].title} · ${document.title}`;
} else if (DATA.projects.length > 1) {
  const shown = DATA.projects.slice(0, 5).map(p => projectLink(p.id, esc(p.title))).join(", ");
  const more = DATA.projects.length > 5 ? ` and ${DATA.projects.length - 5} more` : "";
  document.getElementById("project").innerHTML = `Projects (${DATA.projects.length}): ${shown}${more}`;
}

document.getElementById("meta").textContent =
  `${m.start} → ${m.end} · ${m.mode} comparisons · ${m.projects} project(s), ${m.comparisons} comparison(s) · generated ${m.generated} by revision_compare.py ${m.version}`;
document.getElementById("cards").innerHTML = Object.entries(m.totals)
  .map(([k, v]) => `<div class="card"><div class="n">${v}</div><div class="l">${badge(k)}</div></div>`).join("");
if (m.unique) {
  const u = m.unique, el = document.getElementById("unique-note");
  const list = totals => Object.entries(totals).map(([k, v]) => `${v} ${LABELS[k] || k}`).join(", ");
  const parts = [];
  if ("count" in u) parts.push(`${u.rows} change rows across ${u.branches} branches · ${u.count} unique (${list(u.totals)})`);
  if ("issue_count" in u) parts.push(`${u.issue_rows} issue rows${"count" in u ? "" : ` across ${u.branches} branches`}`
    + ` · ${u.issue_count} unique (${list(u.issue_totals)})`);
  el.textContent = parts.join("; ") + ". The same change on several branches is counted once in the org summary.";
  el.hidden = false;
}

if (m.issue_totals) {
  document.getElementById("cards-label").hidden = false;
  document.getElementById("issue-cards").innerHTML = `<div class="cards-label">Issues</div><div class="cards">${
    Object.entries(m.issue_totals).map(([k, v]) => `<div class="card"><div class="n">${v}</div><div class="l">${badge(k)}</div></div>`).join("")}</div>`;
  document.getElementById("f-search").placeholder = "Search component, purl, package or CVE";
  const fresh = DATA.comparisons.flatMap(c => (c.issues || []).filter(r => r.change === "new"))
    .sort((a, b) => sevRank(a.severity) - sevRank(b.severity) || a.package.localeCompare(b.package) || a.issue.localeCompare(b.issue));
  document.getElementById("new-issues").innerHTML = `<h2>New issues</h2>` + (fresh.length ? `<div class="scroll"><table>
    <tr><th>Project</th><th>Branch</th><th>Issue</th><th>Severity</th><th>Package</th><th>Version</th><th>Fix</th></tr>
    ${fresh.map(r => `<tr><td>${esc(r.project)}</td><td>${esc(r.branch)}</td><td>${issueLink(r)}<div class="sub">${esc(r.title)}</div></td>
      <td>${sevBadge(r.severity)}</td><td>${pkg(r)}</td><td>${esc(r.to_version || "—")}</td><td>${esc(r.fix_version || "—")}</td></tr>`).join("")}
  </table></div>` : `<p class="meta">No new issues.</p>`);
}
__NOT_COMPARED_JS__if (DATA.skipped.length) {
  // Collapsed by default: it can be long and is context, not the report's main data.
  document.getElementById("skipped").innerHTML = notCompared(DATA.skipped, "below", esc);
}
const licRows = DATA.comparisons.flatMap(c => c.rows.filter(r => r.change === "license_changed"));
if (licRows.length) {
  document.getElementById("license").innerHTML = `<h2>License changes</h2><div class="scroll"><table>
    <tr><th>Project</th><th>Branch</th><th>Component</th><th>Version</th><th>Licenses</th></tr>
    ${licRows.map(r => `<tr><td>${esc(r.project)}</td><td>${esc(r.branch)}</td><td>${esc(r.name)}</td>
      <td>${fromTo(r.from_version, r.to_version)}</td><td>${fromTo(lic(r.from_licenses), lic(r.to_licenses))}</td></tr>`).join("")}
  </table></div>`;
}

const projects = [...new Set(DATA.comparisons.map(c => c.project))];
const fProject = document.getElementById("f-project");
projects.forEach(p => fProject.insertAdjacentHTML("beforeend", `<option value="${esc(p)}">${esc(projectName(p))}</option>`));
const changeTypes = Object.keys(m.totals).filter(k => m.totals[k]);
document.getElementById("f-changes").innerHTML = changeTypes.map(k =>
  `<label><input type="checkbox" value="${k}" ${k === "unchanged" ? "" : "checked"}> ${badge(k)}</label>`).join(" ");

const COLS = [["change", "Change"], ["name", "Component"], ["purl", "purl"], ["from_version", "Version"],
  ["from_licenses", "Licenses"], ["from_depth", "Depth"]];
let sortKey = null, sortDir = 1;

function render() {
  const project = fProject.value;
  const types = new Set([...document.querySelectorAll("#f-changes input:checked")].map(i => i.value));
  const q = document.getElementById("f-search").value.trim().toLowerCase();
  const keep = r => types.has(r.change) && (!q || (r.name + " " + r.purl + " " + r.package).toLowerCase().includes(q));
  // Issues ignore the change-type filter; unchanged issues are counted, not listed.
  const keepIssue = r => r.change !== "unchanged"
    && (!q || [r.issue, r.title, r.name, r.purl, r.package].join(" ").toLowerCase().includes(q));
  const withIssues = c => (c.issue_summary ? ` · ${esc(c.issue_summary)}` : "")
    + (c.issue_baseline_uncertain ? " · issue baseline uncertain" : "");
  const groups = {};
  DATA.comparisons.filter(c => !project || c.project === project)
    .forEach(c => (groups[c.project + "\\u0000" + c.branch] ??= []).push(c));
  const html = Object.entries(groups).map(([key, comps]) => {
    const [proj, branch] = key.split("\\u0000");
    const timeline = comps.map(c => `${pairLabel(c)}: ${esc(c.summary)}${withIssues(c)}`).join("<br>");
    const sections = comps.map(c => {
      let rows = c.rows.filter(keep);
      // "from_*" columns sort on the from value, falling back to "to_*" for added components.
      const val = r => String(r[sortKey] || r[sortKey.replace("from_", "to_")] || "");
      if (sortKey) rows = [...rows].sort((a, b) => val(a).localeCompare(val(b)) * sortDir);
      const body = rows.length ? `<div class="scroll"><table>
        <tr>${COLS.map(([k, l]) => `<th data-k="${k}">${l}${sortKey === k ? (sortDir > 0 ? " ▲" : " ▼") : ""}</th>`).join("")}</tr>
        ${rows.map(r => `<tr><td>${badge(r.change)}</td><td>${esc(r.name)}</td><td class="purl">${esc(r.purl)}</td>
          <td>${vals(r, "version")}</td><td>${vals(r, "licenses", lic)}</td>
          <td>${vals(r, "depth")}</td></tr>`).join("")}
      </table></div>` : `<div class="empty">No matching changes.</div>`;
      const issues = (c.issues || []).filter(keepIssue);
      const hidden = (c.issues || []).filter(r => r.change === "unchanged").length;
      const uncertain = c.issue_baseline_uncertain ? `<div class="meta uncertain">Issue baseline uncertain: the older scan
        <code>${esc(short(c.from_revision))}</code> has no issues in FOSSA, so issues shown as new may already have existed.</div>` : "";
      const issueBody = !m.issue_totals ? "" : `<div class="table-label">Issues</div>${uncertain}` + (issues.length ? `<div class="scroll"><table>
        <tr><th>Change</th><th>Category</th><th>Issue</th><th>Severity</th><th>Package</th><th>Version</th><th>Depth</th><th>Fix</th></tr>
        ${issues.map(r => `<tr><td>${badge(r.change)}</td><td>${esc(r.category)}</td><td>${issueLink(r)}<div class="sub">${esc(r.title)}</div></td>
          <td>${sevBadge(r.severity)}</td><td>${pkg(r)}</td><td>${vals(r, "version")}</td>
          <td>${esc(r.depth)}</td><td>${esc(r.fix_version || "—")}</td></tr>`).join("")}
      </table></div>` : `<div class="empty">${c.issue_counts === null ? "Issues not compared." : "No matching issue changes."}</div>`)
        + (hidden ? `<div class="empty">${hidden} unchanged issue(s) not listed.</div>` : "")
        + `<div class="table-label">Components</div>`;
      const when = d => esc(d.slice(0, 16).replace("T", " "));
      return `<details ${rows.length || issues.length ? "open" : ""}><summary>${pairLabel(c)}
        <span class="arrow">(${c.baseline ? when(c.to_date) : `${when(c.from_date)} → ${when(c.to_date)}`})</span>
        · ${esc(c.summary)}${withIssues(c)} · showing ${rows.length}</summary>${issueBody}${body}</details>`;
    }).join("");
    const projTitle = projectName(proj) !== proj
      ? `${projectLink(proj, esc(projectName(proj)))} <span class="sub-inline">${esc(proj)}</span>`
      : projectLink(proj, esc(proj));
    return `<h2>${projTitle} — <code>${esc(branch)}</code></h2><div class="timeline">${timeline}</div>${sections}`;
  }).join("");
  document.getElementById("groups").innerHTML = html || `<div class="empty">No comparisons in range.</div>`;
  document.querySelectorAll("th[data-k]").forEach(th => th.onclick = () => {
    sortDir = sortKey === th.dataset.k ? -sortDir : 1; sortKey = th.dataset.k; render();
  });
}
fProject.onchange = render;
document.getElementById("f-search").oninput = render;
document.getElementById("f-changes").onchange = render;
window.onbeforeprint = () => document.querySelectorAll("details").forEach(d => d.open = true);
render();
</script>
</body>
</html>
"""


def script_json(data: Dict) -> str:
    """JSON for an inline <script>: <, > and & are escaped so no API-supplied text (titles, names)
    can end or confuse the script."""
    return (json.dumps(data, ensure_ascii=False)
            .replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026"))


def write_html(path: str, comparisons: List[Dict], rows: List[Dict], skipped: List[Dict],
               index_link: bool = False) -> None:
    """The per-run report; index_link adds a link back to the org summary (--output-dir)."""
    data = {
        "meta": report_meta(comparisons, rows),
        "skipped": skipped,
        "projects": report_projects(comparisons, skipped),
        "comparisons": [{**{k: v for k, v in c.items() if k != "counts"},
                         "summary": fmt_counts(c["counts"]),
                         **({"issue_summary": fmt_issue_counts(c["issue_counts"])} if args.issues else {})}
                        for c in comparisons],
    }
    nav = '<p class="sub" style="margin:0 0 8px"><a href="../index.html">← All projects</a></p>' if index_link else ""
    with open(path, "w", encoding="utf-8") as f:
        f.write(HTML_TEMPLATE.replace("__STYLE__", REPORT_CSS).replace("__NOT_COMPARED_JS__", NOT_COMPARED_JS)
                .replace("__NAV__", nav)
                .replace("__TITLE__", report_title()).replace("__DATA__", script_json(data)))


# ============================================================
# Org summary (--output-dir)
# ============================================================

ORG_CHANGE_KEYS = ["added", "removed", "updated", "license_changed", "depth_changed"]
ORG_ISSUE_KEYS = ["new", "fixed", "carried_over"]
ACROSS_MD_LIMIT = 50


def project_slug(locator: str) -> str:
    """File name for a project's reports: readable from its title (else locator), made unique
    and stable by a short hash of the locator, since titles can clash."""
    base = re.sub(r"[^a-z0-9._-]+", "-", (project_titles.get(locator) or locator).lower())
    base = base.strip("-.")[:60].strip("-.") or "project"
    return f"{base}-{hashlib.sha256(locator.encode('utf-8')).hexdigest()[:8]}"


# A change on several branches of one project is counted once in the org summary (index).
# Licenses are part of a component change's identity (MIT → Apache-2.0 and MIT → GPL-3.0 stay apart);
# the title is part of an issue's (for licensing issues it holds the license, as issue_key() does).
COMPONENT_ONCE_KEY = ("package", "change", "from_version", "to_version", "from_licenses", "to_licenses")
ISSUE_ONCE_KEY = ("category", "issue", "title", "package", "change", "from_version", "to_version")
ONCE_PER_PROJECT_NOTE = ("Org counts are per project: a change seen on several branches of a project is counted once. "
                         "Project reports list each branch's changes (and show the unique count); the CSVs list every branch.")


def once_per_project(rows: List[Dict], fields: Tuple[str, ...]) -> List[Dict]:
    """One row per (project, *fields), in first-seen order; `branches` lists every branch it was seen on."""
    out: Dict[Tuple, Dict] = {}
    for r in rows:
        key = (r["project"], *(r[f] for f in fields))
        if key in out:
            if r["branch"] not in out[key]["branches"]:
                out[key]["branches"].append(r["branch"])
        else:
            out[key] = {**r, "branches": [r["branch"]]}
    return list(out.values())


def version_transition(row: Dict) -> str:
    a, b = row["from_version"], row["to_version"]
    if row["change"] == "baseline":
        return b or "—"
    return (a or "—") if a == b else f"{a or '—'} → {b or '—'}"


def summarise_transitions(values: List[str]) -> str:
    """The one transition, else the most common one, else 'several'."""
    ranked = Counter(values).most_common()
    if len(ranked) == 1:
        return ranked[0][0]
    if ranked[0][1] > ranked[1][1]:
        return f"{ranked[0][0]} (most common of {len(ranked)})"
    return f"several ({len(ranked)})"


def org_title() -> str:
    return "Org revision component and issue summary" if args.issues else "Org revision summary"


def org_summary(checked: List[str], comparisons: List[Dict], rows: List[Dict], skipped: List[Dict],
                slugs: Dict[str, str]) -> Dict:
    """Data for index.html / index.md: per-project counts, changes grouped across projects,
    license changes, new issues and what was not compared."""
    # Everything below counts a change once per project (see ONCE_PER_PROJECT_NOTE).
    rows = once_per_project(rows, COMPONENT_ONCE_KEY)
    issue_rows = once_per_project(issue_rows_of(comparisons), ISSUE_ONCE_KEY)
    rows_by_project: Dict[str, List[Dict]] = {}
    for r in rows:
        rows_by_project.setdefault(r["project"], []).append(r)
    issues_by_project: Dict[str, List[Dict]] = {}
    for r in issue_rows:
        issues_by_project.setdefault(r["project"], []).append(r)
    comparison_count = Counter(c["project"] for c in comparisons)
    uncertain = Counter(c["project"] for c in comparisons if c.get("issue_baseline_uncertain"))
    skips = Counter(x["project"] for x in split_skipped(skipped)[0])  # informational notes don't count
    # Baseline rows are an inventory, not changes: counted apart from the total.
    change_keys = ORG_CHANGE_KEYS + (["baseline"] if args.baseline else [])
    issue_keys = ORG_ISSUE_KEYS + (["baseline"] if args.baseline else [])
    projects = []
    for loc in checked:
        component_counts = counts(rows_by_project.get(loc, []))
        entry = {"id": loc, "title": project_titles.get(loc) or loc, "url": project_url(loc),
                 "slug": slugs.get(loc), "comparisons": comparison_count.get(loc, 0), "skipped": skips.get(loc, 0),
                 "counts": {k: component_counts.get(k, 0) for k in change_keys}}
        total = sum(entry["counts"].get(k, 0) for k in ORG_CHANGE_KEYS)
        if args.issues:
            issue_counts = counts(issues_by_project.get(loc, []))
            entry["issues"] = {k: issue_counts.get(k, 0) for k in issue_keys}
            total += sum(entry["issues"].get(k, 0) for k in ORG_ISSUE_KEYS)
            if uncertain.get(loc):
                # Comparisons whose older scan has no issues in FOSSA: their new issues may not be new.
                entry["issue_baseline_uncertain"] = uncertain[loc]
        entry["total"] = total
        entry["status"] = None if entry["comparisons"] else ("not compared" if entry["skipped"] else "no changes in range")
        projects.append(entry)
    projects.sort(key=lambda p: (-p["total"], -p["counts"].get("baseline", 0), not p["comparisons"],
                                 p["title"].lower(), p["id"]))

    groups: Dict[Tuple[str, str], Dict] = {}
    for r in rows:
        if r["change"] == "unchanged":
            continue
        g = groups.setdefault((r["package"], r["change"]), {
            "package": r["package"], "change": r["change"], "name": r["name"],
            # The purl without its version, since the group spans versions.
            "purl": re.sub(r"@[^?#]*", "", r["purl"], count=1), "projects": {}, "transitions": []})
        g["projects"].setdefault(r["project"], None)
        g["transitions"].append(version_transition(r))
    across = [{"package": g["package"], "change": g["change"], "name": g["name"], "purl": g["purl"],
               "projects": len(g["projects"]),
               "project_titles": [project_titles.get(p) or p for p in g["projects"]],
               "rows": len(g["transitions"]), "versions": summarise_transitions(g["transitions"])}
              for g in groups.values()]
    across.sort(key=lambda g: (-g["projects"], -g["rows"], CHANGE_ORDER.index(g["change"]), g["package"]))

    meta = report_meta(comparisons, rows, issue_rows)
    meta.update(checked=len(projects), with_changes=sum(1 for p in projects if p["total"]))
    if args.baseline:
        meta["with_baseline"] = sum(1 for p in projects if p["counts"].get("baseline"))
    data = {
        "meta": meta,
        "projects": projects,
        "across": across,
        "license": [r for r in rows if r["change"] == "license_changed"],
        "skipped": skipped,
    }
    if args.issues:
        data["new_issues"] = sorted((r for r in issue_rows if r["change"] == "new"),
                                    key=lambda r: (*issue_sort_key(r), r["project"]))
    return data


INDEX_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
__STYLE__.toolbar { display: flex; flex-wrap: wrap; gap: 8px 16px; align-items: center; margin: 8px 0; }
.toolbar input[type=search], .toolbar select { flex: 0 1 360px; background: var(--panel); color: var(--fg);
  border: 1px solid var(--border); border-radius: 6px; padding: 5px 8px; font: inherit; max-width: 100%; }
.toolbar select { flex: 0 0 auto; }
#projects td:first-child { min-width: 220px; }
#projects th.num { white-space: normal; }
th.num, td.num { text-align: right; font-variant-numeric: tabular-nums; }
td.zero { color: var(--muted); }
td.status { color: var(--muted); font-style: italic; }
.fossa { font-size: 12px; margin-left: 6px; white-space: nowrap; }
button.more { margin: 8px 0; background: var(--panel); color: var(--fg); border: 1px solid var(--border);
  border-radius: 6px; padding: 5px 10px; font: inherit; cursor: pointer; }
@media print { .toolbar, button.more { display: none; } }
</style>
</head>
<body>
<main>
<h1>__TITLE__</h1>
<div class="meta" id="meta"></div>
<div class="cards-label" id="cards-label" hidden>Components</div>
<div class="cards" id="cards"></div>
<div id="issue-cards"></div>
<div id="baseline-cards"></div>
<p class="sub">__ONCE_NOTE__</p>
<h2>Projects</h2>
<div class="toolbar"><input type="search" id="p-search" placeholder="Search project" aria-label="Search project">
  <span class="sub" id="p-count"></span></div>
<div class="scroll"><table id="projects"></table></div>
<h2>Across projects</h2>
<p class="meta" id="a-intro">Component changes grouped by package and change type, most widespread first.</p>
<div class="toolbar"><input type="search" id="a-search" placeholder="Search component, package or purl" aria-label="Search component">
  <select id="a-change" aria-label="Change type" hidden><option value="">All</option>
    <option value="changes">Changes only</option><option value="baseline">In use (baseline) only</option></select>
  <span class="sub" id="a-count"></span></div>
<div id="across"></div>
<div id="license"></div>
<div id="new-issues"></div>
<div id="skipped"></div>
</main>
<script>
const DATA = __DATA__;
const LABELS = {added: "added", removed: "removed", updated: "updated", license_changed: "license changed",
  depth_changed: "depth changed", unchanged: "unchanged", new: "new", fixed: "fixed", carried_over: "carried over",
  baseline: "in use (baseline)"};
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;","'":"&#39;"}[c]));
const lic = s => (s || "").split(";").join(", ");
const fromTo = (a, b) => a === b ? esc(a || "—") : `${esc(a || "—")} <span class="arrow">→</span> ${esc(b || "—")}`;
const badge = c => `<span class="badge ${c}">${LABELS[c] || c}</span>`;
const SEVERITIES = ["critical", "high", "medium", "low", "unknown"];
const sevBadge = s => s ? `<span class="badge sev-${SEVERITIES.includes(s) ? s : "unknown"}">${esc(s)}</span>` : "—";
const issueLink = r => (r.url || "").startsWith("https://")
  ? `<a href="${esc(r.url)}" target="_blank" rel="noopener">${esc(r.issue)}</a>` : esc(r.issue);
const pkg = r => `${esc(r.name)}<div class="sub">${esc(r.package)}</div>`;
const m = DATA.meta;
const byId = Object.fromEntries(DATA.projects.map(p => [p.id, p]));
// Relative link to the project's own report (when it has one), plus its page in FOSSA.
const reportLink = (p, text) => p.slug ? `<a href="projects/${encodeURIComponent(p.slug)}.html">${text}</a>` : text;
const fossaLink = p => (p.url || "").startsWith("https://")
  ? `<a class="fossa" href="${esc(p.url)}" target="_blank" rel="noopener">FOSSA ↗</a>` : "";
const projectCell = loc => byId[loc] ? reportLink(byId[loc], esc(byId[loc].title)) : esc(loc);
const cards = totals => Object.entries(totals)
  .map(([k, v]) => `<div class="card"><div class="n">${v}</div><div class="l">${badge(k)}</div></div>`).join("");

const withBaseline = "with_baseline" in m ? `${m.with_baseline} with a baseline, ` : "";
document.getElementById("meta").textContent =
  `${m.start} → ${m.end} · ${m.mode} comparisons · ${m.checked} project(s) checked, ${m.with_changes} with changes, ` +
  `${withBaseline}${m.comparisons} comparison(s) · generated ${m.generated} by revision_compare.py ${m.version}`;
// Baseline rows are an inventory of single-scan branches, not changes: shown on their own cards.
const changesOnly = totals => Object.fromEntries(Object.entries(totals).filter(([k]) => k !== "baseline"));
document.getElementById("cards").innerHTML = cards(changesOnly(m.totals));
if (m.issue_totals) {
  document.getElementById("cards-label").hidden = false;
  document.getElementById("issue-cards").innerHTML = `<div class="cards-label">Issues</div><div class="cards">${cards(changesOnly(m.issue_totals))}</div>`;
}
const baselineTotals = [[m.totals.baseline, "components"], [(m.issue_totals || {}).baseline, "issues"]]
  .filter(([n]) => n);
if (baselineTotals.length) {
  document.getElementById("cards-label").hidden = false;
  document.getElementById("baseline-cards").innerHTML = `<div class="cards-label">Baseline (single scan)</div><div class="cards">${
    baselineTotals.map(([n, l]) => `<div class="card"><div class="n">${n}</div><div class="l"><span class="badge baseline">baseline</span> ${l}</div></div>`).join("")}</div>`;
}

const hasBaseline = "with_baseline" in m;
const PCOLS = [["comparisons", "Comparisons"], ["added", "Added"], ["removed", "Removed"], ["updated", "Updated"],
  ["license_changed", "License changed"], ["depth_changed", "Depth changed"]]
  .concat(hasBaseline ? [["baseline", "Baseline"]] : [])
  .concat(m.issue_totals ? [["new", "New issues"], ["fixed", "Fixed issues"], ["carried_over", "Carried over"]] : [])
  .concat(m.issue_totals && hasBaseline ? [["baseline_issues", "Baseline issues"]] : []);
const count = (p, k) => k === "comparisons" ? p.comparisons : k === "baseline_issues" ? (p.issues || {}).baseline || 0
  : k in p.counts ? p.counts[k] : (p.issues || {})[k] || 0;
// Projects without comparisons sort below those with zero changes.
const pval = (p, k) => k === "title" ? p.title.toLowerCase() : p.comparisons ? count(p, k) : -1;
let pSort = null, pDir = -1;

function renderProjects() {
  const q = document.getElementById("p-search").value.trim().toLowerCase();
  let list = DATA.projects.filter(p => !q || p.title.toLowerCase().includes(q) || p.id.toLowerCase().includes(q));
  if (pSort) list = [...list].sort((a, b) => {
    const x = pval(a, pSort), y = pval(b, pSort);
    return (typeof x === "string" ? x.localeCompare(y) : x - y) * pDir;
  });
  const arrow = k => pSort === k ? (pDir > 0 ? " ▲" : " ▼") : "";
  const head = `<tr><th data-k="title">Project${arrow("title")}</th>${
    PCOLS.map(([k, l]) => `<th class="num" data-k="${k}">${l}${arrow(k)}</th>`).join("")}</tr>`;
  const body = list.map(p => {
    const note = (p.skipped && p.comparisons ? `<div class="sub">${p.skipped} not compared</div>` : "")
      + (p.issue_baseline_uncertain ? `<div class="sub">issue baseline uncertain in ${p.issue_baseline_uncertain} comparison(s)</div>` : "");
    const cells = p.status ? `<td class="status" colspan="${PCOLS.length}">${esc(p.status)}</td>`
      : PCOLS.map(([k]) => `<td class="num${count(p, k) ? "" : " zero"}">${count(p, k)}</td>`).join("");
    return `<tr><td>${reportLink(p, esc(p.title))}${fossaLink(p)}${note}</td>${cells}</tr>`;
  }).join("");
  document.getElementById("projects").innerHTML = head + (body
    || `<tr><td class="empty" colspan="${PCOLS.length + 1}">No matching projects.</td></tr>`);
  document.getElementById("p-count").textContent = `${list.length} of ${DATA.projects.length} project(s)`
    + (pSort ? "" : " · sorted by total changes");
  document.querySelectorAll("#projects th[data-k]").forEach(th => th.onclick = () => {
    const k = th.dataset.k;
    pDir = pSort === k ? -pDir : (k === "title" ? 1 : -1); pSort = k; renderProjects();
  });
}

const CAP = 50;
let showAll = false;
const aChange = document.getElementById("a-change");
if (DATA.across.some(g => g.change === "baseline")) {
  aChange.hidden = false;
  document.getElementById("a-intro").textContent = "Component changes grouped by package and change type, most "
    + "widespread first. \u201cIn use (baseline)\u201d groups list the packages of branches with a single analysed scan.";
}
function renderAcross() {
  const q = document.getElementById("a-search").value.trim().toLowerCase();
  const type = aChange.value;
  const list = DATA.across.filter(g => (!type || (type === "baseline") === (g.change === "baseline"))
    && (!q || [g.name, g.package, g.purl, LABELS[g.change]].join(" ").toLowerCase().includes(q)));
  const shown = showAll ? list : list.slice(0, CAP);
  const names = g => g.project_titles.slice(0, 3).map(esc).join(", ")
    + (g.project_titles.length > 3 ? ` and ${g.project_titles.length - 3} more` : "");
  document.getElementById("a-count").textContent = `${shown.length} of ${list.length} group(s)`;
  document.getElementById("across").innerHTML = (shown.length ? `<div class="scroll"><table>
    <tr><th>Change</th><th>Component</th><th class="num">Projects</th><th>Affected</th><th>Versions</th></tr>
    ${shown.map(g => `<tr><td>${badge(g.change)}</td><td>${pkg(g)}<div class="sub purl">${esc(g.purl)}</div></td>
      <td class="num">${g.projects}</td><td>${names(g)}</td><td>${esc(g.versions)}</td></tr>`).join("")}
  </table></div>` : `<div class="empty">${DATA.across.length ? "No matching changes." : "No component changes in range."}</div>`)
    + (list.length > CAP ? `<button class="more" id="a-more">${showAll ? `Show top ${CAP}` : `Show all ${list.length}`}</button>` : "");
  const more = document.getElementById("a-more");
  if (more) more.onclick = () => { showAll = !showAll; renderAcross(); };
}

if (DATA.license.length) {
  document.getElementById("license").innerHTML = `<h2>License changes</h2><div class="scroll"><table>
    <tr><th>Project</th><th>Branch</th><th>Component</th><th>Version</th><th>Licenses</th></tr>
    ${DATA.license.map(r => `<tr><td>${projectCell(r.project)}</td><td>${esc(r.branches.join(", "))}</td><td>${esc(r.name)}</td>
      <td>${fromTo(r.from_version, r.to_version)}</td><td>${fromTo(lic(r.from_licenses), lic(r.to_licenses))}</td></tr>`).join("")}
  </table></div>`;
}
if (DATA.new_issues) {
  document.getElementById("new-issues").innerHTML = `<h2>New issues</h2>` + (DATA.new_issues.length ? `<div class="scroll"><table>
    <tr><th>Project</th><th>Issue</th><th>Severity</th><th>Package</th><th>Version</th><th>Fix</th></tr>
    ${DATA.new_issues.map(r => `<tr><td>${projectCell(r.project)}<div class="sub">${esc(r.branches.join(", "))}</div></td>
      <td>${issueLink(r)}<div class="sub">${esc(r.title)}</div></td><td>${sevBadge(r.severity)}</td><td>${pkg(r)}</td>
      <td>${esc(r.to_version || "—")}</td><td>${esc(r.fix_version || "—")}</td></tr>`).join("")}
  </table></div>` : `<p class="meta">No new issues.</p>`);
}
__NOT_COMPARED_JS__if (DATA.skipped.length) {
  // Collapsed by default, as in the per-project reports.
  document.getElementById("skipped").innerHTML = notCompared(DATA.skipped, "above", projectCell);
}

document.getElementById("p-search").oninput = renderProjects;
document.getElementById("a-search").oninput = () => { renderAcross(); };
aChange.onchange = () => { renderAcross(); };
window.onbeforeprint = () => document.querySelectorAll("details").forEach(d => d.open = true);
renderProjects();
renderAcross();
</script>
</body>
</html>
"""


def write_index_html(path: str, data: Dict) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write(INDEX_TEMPLATE.replace("__STYLE__", REPORT_CSS).replace("__NOT_COMPARED_JS__", NOT_COMPARED_JS)
                .replace("__TITLE__", org_title())
                .replace("__ONCE_NOTE__", ONCE_PER_PROJECT_NOTE).replace("__DATA__", script_json(data)))


def write_index_markdown(path: str, data: Dict) -> None:
    meta = data["meta"]
    titles = {p["id"]: p["title"] for p in data["projects"]}
    name = lambda loc: md_cell(titles.get(loc) or loc)  # noqa: E731
    issue_totals = ", ".join(f"{k.replace('_', ' ')} {v}" for k, v in meta.get("issue_totals", {}).items()
                             if k != "baseline")
    baseline = [f"{n} {what}" for n, what in ((meta["totals"].get("baseline"), "component row(s)"),
                                               (meta.get("issue_totals", {}).get("baseline"), "issue row(s)")) if n]
    out = [
        f"# {org_title()}",
        "",
        f"- **Range:** {meta['start']} → {meta['end']}",
        f"- **Mode:** {meta['mode']}",
        f"- **Projects checked:** {meta['checked']}, **with changes:** {meta['with_changes']}, "
        f"**comparisons:** {meta['comparisons']}",
        *([f"- **Issues:** {issue_totals}"] if args.issues else []),
        *([f"- **Baseline (single scan, {meta['with_baseline']} project(s)):** {', '.join(baseline)}"] if baseline else []),
        f"- **Generated:** {meta['generated']} by revision_compare.py {meta['version']}",
        "",
        "| Change | Count |",
        "|---|---:|",
        *[f"| {k} | {v} |" for k, v in meta["totals"].items() if k != "baseline"],
        "",
        f"_{ONCE_PER_PROJECT_NOTE}_",
        "",
        "## Projects",
        "",
    ]
    # (header, counts key, issues key): a project's count is in p["counts"] or p["issues"].
    cols = [(k.replace("_", " "), k, None) for k in ORG_CHANGE_KEYS]
    cols += [("baseline", "baseline", None)] if args.baseline else []
    cols += [(k.replace("_", " "), None, k) for k in ORG_ISSUE_KEYS] if args.issues else []
    cols += [("baseline issues", None, "baseline")] if args.issues and args.baseline else []
    out += ["| Project | Comparisons | " + " | ".join(c[0] for c in cols) + " |",
            "|---|" + "---:|" * (len(cols) + 1)]
    for p in data["projects"]:
        title = f"[{md_link_text(p['title'])}](projects/{p['slug']}.md)" if p["slug"] else md_cell(p["title"])
        if p["url"].startswith("https://"):
            title += f" ([FOSSA]({p['url']}))"
        if p.get("issue_baseline_uncertain"):
            title += f" · _issue baseline uncertain in {p['issue_baseline_uncertain']} comparison(s)_"
        if p["status"]:
            out.append(f"| {title} | {p['status']} |" + " |" * len(cols))
            continue
        values = [p["counts"].get(ck, 0) if ck else (p.get("issues") or {}).get(ik, 0) for _, ck, ik in cols]
        out.append(f"| {title} | {p['comparisons']} | " + " | ".join(str(v) for v in values) + " |")
    out.append("")

    across = [g for g in data["across"] if g["change"] != "baseline"]
    in_use = [g for g in data["across"] if g["change"] == "baseline"]
    out += ["## Across projects", ""]
    if across:
        out += ["Component changes grouped by package and change type, most widespread first.", "",
                "| Change | Component | Package | Projects | Versions |", "|---|---|---|---:|---|"]
        out += [f"| {g['change']} | {md_cell(g['name'])} | `{md_cell(g['package'])}` | {g['projects']} | "
                f"{md_cell(g['versions'])} |" for g in across[:ACROSS_MD_LIMIT]]
        if len(across) > ACROSS_MD_LIMIT:
            out.append(f"\n_{len(across) - ACROSS_MD_LIMIT} more group(s) in index.html and changes.csv._")
    else:
        out.append("No component changes in range.")
    out.append("")
    if in_use:
        # Kept apart so the inventory of single-scan branches doesn't push the changes out of the top 50.
        out += ["### In use (baseline)", "",
                "Packages of branches with a single analysed scan (--baseline), by number of projects.", "",
                "| Component | Package | Projects | Versions |", "|---|---|---:|---|"]
        out += [f"| {md_cell(g['name'])} | `{md_cell(g['package'])}` | {g['projects']} | {md_cell(g['versions'])} |"
                for g in in_use[:ACROSS_MD_LIMIT]]
        if len(in_use) > ACROSS_MD_LIMIT:
            out.append(f"\n_{len(in_use) - ACROSS_MD_LIMIT} more package(s) in index.html and changes.csv._")
        out.append("")

    if data["license"]:
        out += ["## License changes", "",
                "| Project | Branch | Component | Version | Licenses |", "|---|---|---|---|---|"]
        out += [f"| {name(r['project'])} | {md_cell(', '.join(r['branches']))} | {md_cell(r['name'])} | "
                f"{md_from_to(r['from_version'], r['to_version'])} | {md_from_to(r['from_licenses'], r['to_licenses'])} |"
                for r in data["license"]]
        out.append("")
    if "new_issues" in data:
        out += ["## New issues", ""]
        if data["new_issues"]:
            out += ["| Project | Branch | Issue | Severity | Package | Version | Fix |", "|---|---|---|---|---|---|---|"]
            out += [f"| {name(r['project'])} | {md_cell(', '.join(r['branches']))} | {md_issue(r)} | "
                    f"{md_cell(r['severity']) or '—'} | `{md_cell(r['package'])}` | {md_cell(r['to_version']) or '—'} | "
                    f"{md_cell(r['fix_version']) or '—'} |" for r in data["new_issues"]]
        else:
            out.append("No new issues.")
        out.append("")
    out += md_not_compared(data["skipped"], name, "above")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))


def write_csv(path: str, fields: List[str], rows: List[Dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fields)
        writer.writeheader()
        writer.writerows({k: csv_safe(v) for k, v in row.items() if k in fields} for row in rows)


def write_output_dir(out_dir: str, checked: List[str], comparisons: List[Dict], rows: List[Dict],
                     issue_rows: List[Dict], skipped: List[Dict], issues_failed: bool) -> List[str]:
    """Write the org summary, the combined CSVs and a report per project; return what was written."""
    os.makedirs(out_dir, exist_ok=True)
    by_project: Dict[str, List[Dict]] = {}
    for c in comparisons:
        by_project.setdefault(c["project"], []).append(c)
    slugs: Dict[str, str] = {}
    for loc in checked:
        comps = by_project.get(loc, [])
        skips = [x for x in skipped if x["project"] == loc]
        # A project with only informational notes has nothing to report on its own page.
        if not comps and not split_skipped(skips)[0]:
            continue
        slugs[loc] = slug = project_slug(loc)
        os.makedirs(os.path.join(out_dir, "projects"), exist_ok=True)
        project_rows = [r for c in comps for r in c["rows"]]
        write_html(os.path.join(out_dir, "projects", f"{slug}.html"), comps, project_rows, skips, index_link=True)
        write_markdown(os.path.join(out_dir, "projects", f"{slug}.md"), comps, project_rows, skips, index_link=True)
    data = org_summary(checked, comparisons, rows, skipped, slugs)
    write_index_html(os.path.join(out_dir, "index.html"), data)
    write_index_markdown(os.path.join(out_dir, "index.md"), data)
    write_csv(os.path.join(out_dir, "changes.csv"), CSV_FIELDS, rows)
    written = ["index.html", "index.md", "changes.csv"]
    if args.issues and not issues_failed:
        write_csv(os.path.join(out_dir, "issues.csv"), ISSUE_CSV_FIELDS, issue_rows)
        written.append("issues.csv")
    written.append(f"{len(slugs)} project report{'s' if len(slugs) != 1 else ''}")
    return written


# ============================================================
# Main
# ============================================================


def in_range(revision: Dict) -> bool:
    ts = created_at(revision)
    return (not args.start or ts >= args.start) and (not args.end or ts <= args.end)


def revision_chain(revisions: List[Dict]) -> List[Dict]:
    """The revisions of one ref to compare, oldest first: those in range, preceded by the last
    one before --start (unless --no-baseline). Empty when none is in range."""
    selected = [r for r in revisions if in_range(r)]
    if not selected:
        return []
    before = [r for r in revisions if args.start and created_at(r) < args.start]
    return ([before[-1]] if before and not args.no_baseline else []) + selected


def compared_chain(revisions: List[Dict], is_empty: Callable[[Dict], bool]) -> Tuple[List[Dict], int]:
    """The revisions of one ref to compare, oldest first, without empty scans, and how many empty
    scans were passed over. An empty scan is a resolved revision with no dependencies (typically a
    failed analysis): it is bridged like an unresolved one, so it never shows as everything removed
    or added. As in revision_chain, the newest non-empty revision before --start leads the chain
    unless --no-baseline. With --summary only the two endpoints are returned, found by walking
    inward from each end, so the revisions in between are never fetched."""
    selected = [r for r in revisions if in_range(r)]
    before = [] if args.no_baseline else [r for r in revisions if args.start and created_at(r) < args.start]
    empties = 0

    def first_non_empty(candidates: Iterable[Dict]) -> Optional[Dict]:
        nonlocal empties
        for r in candidates:
            if not is_empty(r):
                return r
            empties += 1
        return None

    if args.summary:
        last = first_non_empty(reversed(selected))
        if last is None:
            return [], empties
        end = next(i for i, r in enumerate(selected) if r is last)
        # The forward walk stops at `last` at the latest, which is non-empty.
        first = first_non_empty(reversed(before)) or first_non_empty(selected[:end + 1])
        return ([last] if first is last else [first, last]), empties
    kept = [r for r in selected if not is_empty(r)]
    empties = len(selected) - len(kept)
    if not kept:
        return [], empties
    base = first_non_empty(reversed(before))
    return ([base] if base else []) + kept, empties


def short(revision_locator: str) -> str:
    return revision_locator.rpartition("$")[2]


def branch_excludes() -> List[str]:
    if args.exclude_branch:
        return args.exclude_branch
    return [] if args.no_default_excludes else DEFAULT_EXCLUDES


def usable(revisions: List[Dict]) -> bool:
    """Whether a ref has something to compare: 2+ analysed revisions in its chain, or 1 with --baseline."""
    return len(revision_chain([r for r in revisions if r.get("resolved")])) >= (1 if args.baseline else 2)


def select_branches(project: str, refs: Dict[str, List[Dict]]) -> Dict[str, List[Dict]]:
    """--max-branches: the default branch (if it has revisions), then the most recently scanned
    usable, non-excluded other branches, up to N in all. Without a known default branch: the N
    most recent usable branches."""
    default = project_branches.get(project)
    default_ref = f"branch:{default}" if default else None
    excludes = branch_excludes()
    others = sorted((ref for ref, revs in refs.items()
                     if ref != default_ref and usable(revs)
                     and not any(fnmatch.fnmatchcase(ref.removeprefix("branch:"), g) for g in excludes)))
    # Newest last revision first; the sort is stable, so ties stay in name order.
    others.sort(key=lambda ref: refs[ref][-1].get("createdAt") or "", reverse=True)
    picked = [default_ref] if default_ref in refs else []
    picked += others[:args.max_branches - 1 if default else args.max_branches]
    return {ref: refs[ref] for ref in picked}


def main(argv: Optional[List[str]] = None):
    global args
    args = parse_args(sys.argv[1:] if argv is None else argv)
    _session.headers["Authorization"] = f"Bearer {load_api_key()}"

    # Project locator -> why its default branch could not be looked up (--project runs only).
    branch_lookup_errors: Dict[str, str] = {}
    if args.project:
        project_locators = args.project
        # Titles are only shown in the HTML/Markdown reports, so CSV-only runs skip the lookup,
        # unless a --skip-project pattern may need the title (the locator alone doesn't match it).
        reports = args.html or args.markdown or args.output_dir
        for loc in project_locators:
            if reports or (args.skip_project and not skipped_by_option(loc)):
                title = lookup_project_title(loc)
                if title:
                    project_titles[loc] = title
        if args.default_branch or args.max_branches:
            for loc in project_locators:
                try:
                    branch = lookup_project_branch(loc)
                except (requests.RequestException, ValueError) as e:
                    branch_lookup_errors[loc] = str(e)
                    continue
                if branch:
                    project_branches[loc] = branch
    else:
        # No pre-filter on lastAnalyzed: it only reflects the project's default branch,
        # so it would hide projects whose other branches have revisions in range.
        projects = get_projects()
        project_titles.update({p["id"]: p["title"] for p in projects if p.get("title")})
        project_branches.update({p["id"]: p["branch"] for p in projects if p.get("branch")})
        project_locators = [p["id"] for p in projects]
        print(f"Checking {len(project_locators)} project(s)")

    # Each revision's dependency fetch is settled once: the indexed list, None (incomplete) or the
    # exception of a failed fetch. Chain selection (empty scans) and the comparisons use that same
    # result, so a fetch that fails during selection is never retried into a different answer.
    dep_cache: Dict[str, object] = {}
    raw_deps: Dict[str, List[Dict]] = {}  # --json-dir: raw lists fetched
    used: Dict[str, None] = {}  # --json-dir: revisions of completed comparisons and inventories, in order

    def deps_for(revision: Dict) -> Optional[Dict[str, Dict[str, Dict]]]:
        """Indexed dependencies of a revision (cached), or None when FOSSA's list is incomplete.
        A failed fetch is cached and raised again."""
        loc = revision["locator"]
        if loc not in dep_cache:
            try:
                deps = get_dependencies(loc)
            except (requests.RequestException, ValueError) as e:
                dep_cache[loc] = e
            else:
                dep_cache[loc] = None if deps is None else index(deps)
                if deps is not None and args.json_dir:
                    raw_deps[loc] = deps
        if isinstance(dep_cache[loc], Exception):
            raise dep_cache[loc]
        return dep_cache[loc]

    def dependency_problem(revision: Dict) -> Optional[str]:
        """Why a revision's (settled) dependencies can't be compared, or None when they can."""
        try:
            return None if deps_for(revision) is not None else "FOSSA returned an incomplete dependency list"
        except (requests.RequestException, ValueError) as e:
            return f"could not fetch dependencies ({e})"

    def is_empty(revision: Dict) -> bool:
        """Whether a revision is an empty scan: FOSSA's complete dependency list for it is empty.
        An incomplete list or a failed fetch is not: it stays in the chain and is reported as a failure.
        With --keep-empty-scans nothing is an empty scan (and nothing is fetched here)."""
        if args.keep_empty_scans:
            return False
        try:
            return deps_for(revision) == {}
        except (requests.RequestException, ValueError):
            return False

    issue_cache: Dict[str, object] = {}

    def issues_for(revision: Dict) -> Dict[IssueKey, Dict[str, Dict]]:
        """Indexed active issues of a revision (cached). A failed fetch is cached and raised again."""
        loc = revision["locator"]
        if loc not in issue_cache:
            try:
                issue_cache[loc] = index_issues(get_issues(loc))
            except (requests.RequestException, ValueError) as e:
                issue_cache[loc] = e
        if isinstance(issue_cache[loc], Exception):
            raise issue_cache[loc]
        return issue_cache[loc]

    rows: List[Dict] = []
    issue_rows: List[Dict] = []
    comparisons: List[Dict] = []
    skipped: List[Dict] = []

    failures = 0

    def skip(project: str, ref: str, reason: str, failure: bool = False, kind: str = SKIPPED) -> None:
        """Record something not compared (kind SKIPPED) or an informational note (kind INFO)."""
        nonlocal failures
        failures += failure
        print(f"  ! {project} [{ref}]: {reason}", file=sys.stderr)
        skipped.append({"project": project, "branch": ref.removeprefix("branch:"), "reason": reason, "kind": kind})

    # One failing project or comparison is reported and skipped, and the results gathered
    # so far are written. If nothing could be compared because of failures, no output is
    # written (so existing reports are not replaced by empty ones) and the exit code is 1.
    for project in project_locators:
        if skipped_by_option(project):
            skip(project, "*", "skipped by --skip-project")
            continue
        if project in branch_lookup_errors:
            # The branch selection (--default-branch / --max-branches) can't be made: a failure, unlike
            # a project that has no default branch set, so the no-output guard below still applies.
            skip(project, "*", f"could not look up the default branch ({branch_lookup_errors[project]})",
                 failure=True)
            continue
        if args.default_branch and not project_branches.get(project):
            skip(project, "*", "default branch unknown in FOSSA; not compared")
            continue
        try:
            refs = get_revisions(project)
        except (requests.RequestException, ValueError) as e:
            skip(project, "*", f"could not list revisions ({e})", failure=True)
            continue
        if args.max_branches:
            listed = len(refs)
            refs = select_branches(project, refs)
            if not project_branches.get(project) and refs:
                skip(project, "*", f"default branch unknown; using the {args.max_branches} most recent branches",
                     kind=INFO)
            print(f"{project}: comparing {len(refs)} of {listed} branch(es) (--max-branches {args.max_branches})")
        for ref, revisions in refs.items():
            # Compare resolved revisions only, so a scan still being analyzed is bridged
            # rather than dropping the comparisons on either side of it.
            resolved = [r for r in revisions if r.get("resolved")]
            pending = [r for r in revisions if not r.get("resolved") and in_range(r)]
            if pending:
                # Typically commits FOSSA recorded but never analysed (no dependencies, no scan),
                # so they are reported as a count rather than listed one by one.
                skip(project, ref, f"{len(pending)} unanalysed revision(s) in range ignored (no scan data in FOSSA)",
                     kind=INFO)
            chain, empties = revision_chain(resolved), 0
            needed = 1 if args.baseline else 2
            if len(chain) >= needed:  # else nothing to compare: fetch nothing
                chain, empties = compared_chain(resolved, is_empty)
                if len(chain) < needed:
                    # Leaving out empty scans left nothing to compare: a revision whose fetch failed or
                    # was incomplete is still in the chain, and is recorded here since no pair reports it.
                    for rev in chain:
                        problem = dependency_problem(rev)
                        if problem:
                            skip(project, ref, f"{short(rev['locator'])}: {problem}", failure=True)
            if empties:
                skip(project, ref, f"{empties} empty scan(s) (0 dependencies) ignored", kind=INFO)
            before = [r for r in revisions if args.start and created_at(r) < args.start]
            if chain and before and not before[-1].get("resolved") and not args.no_baseline:
                base = chain[0] if created_at(chain[0]) < args.start else None
                fallback = (f"using older {short(base['locator'])} as the baseline" if base
                            else "no non-empty baseline" if any(r.get("resolved") for r in before)
                            else "no resolved baseline")
                skip(project, ref, f"baseline {short(before[-1]['locator'])} before --start is unresolved; {fallback}",
                     kind=INFO)
            if args.baseline and len(chain) == 1:
                # Nothing to diff: report the single revision's components (and issues) as an inventory.
                rev = chain[0]
                label = f"baseline {short(rev['locator'])}"
                try:
                    rev_deps = deps_for(rev)
                except (requests.RequestException, ValueError) as e:
                    skip(project, ref, f"{label}: could not fetch dependencies ({e})", failure=True)
                    continue
                if rev_deps is None:
                    skip(project, ref, f"{label}: FOSSA returned an incomplete dependency list", failure=True)
                    continue
                context = {
                    "project": project,
                    "branch": ref.partition(":")[2] if ref.startswith("branch:") else ref,
                    "from_revision": "",
                    "to_revision": rev["locator"],
                    "from_date": "",
                    "to_date": rev["createdAt"],
                }
                inv = [{**context, **row} for row in inventory(rev_deps)]
                comparison = {**context, "baseline": True, "rows": inv, "counts": counts(inv)}
                line = f"{project} [{ref}] {label}: {len(inv)} components"
                if args.issues:
                    try:
                        rev_issues = issues_for(rev)
                    except (requests.RequestException, ValueError) as e:
                        skip(project, ref, f"{label}: could not fetch issues ({e})", failure=True)
                        comparison["issue_fetch_failed"] = True
                        issue_inv = None
                    else:
                        issue_inv = [{**context, **row} for row in issue_inventory(rev_issues)]
                    comparison["issues"] = issue_inv or []
                    comparison["issue_counts"] = None if issue_inv is None else counts(issue_inv)
                    issue_rows += issue_inv or []
                    line += " · issues not compared" if issue_inv is None else f" · {len(issue_inv)} issues"
                comparisons.append(comparison)
                used[rev["locator"]] = None
                rows += inv
                print(line)
                continue
            # compared_chain returns only the two endpoints with --summary.
            for old, new in zip(chain, chain[1:]):
                pair = f"{short(old['locator'])} → {short(new['locator'])}"
                try:
                    old_deps, new_deps = deps_for(old), deps_for(new)
                except (requests.RequestException, ValueError) as e:
                    skip(project, ref, f"{pair}: could not fetch dependencies ({e})", failure=True)
                    continue
                if old_deps is None or new_deps is None:
                    skip(project, ref, f"{pair}: FOSSA returned an incomplete dependency list", failure=True)
                    continue
                context = {
                    "project": project,
                    "branch": ref.partition(":")[2] if ref.startswith("branch:") else ref,
                    "from_revision": old["locator"],
                    "to_revision": new["locator"],
                    "from_date": old["createdAt"],
                    "to_date": new["createdAt"],
                }
                changes = [{**context, **row} for row in diff(old_deps, new_deps)]
                comparison = {**context, "rows": changes, "counts": counts(changes)}
                line = f"{project} [{ref}] {pair}: {fmt_counts(counts(changes))}"
                if args.issues:
                    # An issue fetch failure keeps the component rows; only the issues are skipped.
                    try:
                        old_issues, new_issues = issues_for(old), issues_for(new)
                    except (requests.RequestException, ValueError) as e:
                        skip(project, ref, f"{pair}: could not fetch issues ({e})", failure=True)
                        comparison["issue_fetch_failed"] = True
                        issue_changes = None
                    else:
                        issue_changes = [{**context, **row} for row in diff_issues(old_issues, new_issues)]
                        # The older revision has no issues at all, yet the newer one has an issue on a
                        # component at a version the older revision already had. FOSSA may have no issue
                        # results for the older scan (seen on early scans), or the scan was clean and the
                        # issue is genuinely new: the rows are kept, and the comparison is flagged.
                        # Issues on newly added components alone don't trigger this.
                        if not old_issues and any(version in old_deps.get(key[2], {})
                                                  for key, versions in new_issues.items() for version in versions):
                            comparison["issue_baseline_uncertain"] = True
                            skip(project, ref, f"{pair}: issue baseline uncertain: older scan {short(old['locator'])} "
                                               "has no issues in FOSSA; 'new' issues may already have existed",
                                 kind=INFO)
                    comparison["issues"] = issue_changes or []
                    comparison["issue_counts"] = None if issue_changes is None else counts(issue_changes)
                    issue_rows += issue_changes or []
                    line += f" · {fmt_issue_counts(comparison['issue_counts'])}"
                comparisons.append(comparison)
                used.update(dict.fromkeys((old["locator"], new["locator"])))
                rows += changes
                print(line)

    if failures and not comparisons:
        sys.exit(f"\nNothing compared: {failures} failure(s), see warnings above. No output written.")

    if args.json_dir:
        os.makedirs(args.json_dir, exist_ok=True)
        # Only revisions used in a completed comparison or inventory: not those only probed while
        # leaving out empty scans, or left out because the other side of their pair failed.
        for loc, deps in ((loc, raw_deps[loc]) for loc in used if loc in raw_deps):
            # The sanitized name alone can collide (e.g. "$release/1" vs "$release_1"),
            # so suffix a short hash of the full locator.
            digest = hashlib.sha256(loc.encode("utf-8")).hexdigest()[:10]
            name = re.sub(r"[^A-Za-z0-9._-]+", "_", loc)[:180] + "-" + digest
            with open(os.path.join(args.json_dir, f"{name}.json"), "w", encoding="utf-8") as f:
                json.dump(deps, f, indent=2)

    if args.csv:
        write_csv(args.csv, CSV_FIELDS, rows)
    # Like the guard above, for issues alone: if no comparison's issues could be fetched, keep
    # any existing issue CSV rather than replacing it with an empty one, and exit 1 at the end.
    # If only some failed, the issue outputs are written but are incomplete: also exit 1.
    issue_failures = sum(1 for c in comparisons if c.get("issue_fetch_failed")) if args.issues else 0
    issues_failed = bool(comparisons) and issue_failures == len(comparisons)
    if issues_failed:
        print("  ! No issues could be fetched for any comparison; the issue CSV was not written.", file=sys.stderr)
    if args.issues_csv and not issues_failed:
        write_csv(args.issues_csv, ISSUE_CSV_FIELDS, issue_rows)

    totals = {}
    for row in rows:
        totals[row["change"]] = totals.get(row["change"], 0) + 1
    summary = ", ".join(f"{k}={v}" for k, v in sorted(totals.items())) or "no changes"
    if args.issues:
        issue_totals = counts(issue_rows)
        summary += f"; {len(issue_rows)} issue row(s): " + (
            ", ".join(f"{k}={issue_totals[k]}" for k in ISSUE_CHANGE_ORDER if issue_totals.get(k)) or "no changes")
    not_compared, notes = split_skipped(skipped)
    print(f"\n{len(comparisons)} comparison(s), {len(rows)} row(s): {summary}"
          + (f", {len(not_compared)} skipped" if not_compared else "")
          + (f", {len(notes)} note(s)" if notes else "") + (" (see warnings)" if skipped else ""))
    if args.csv:
        print(f"Wrote {args.csv}")
    if args.issues_csv and not issues_failed:
        print(f"Wrote {args.issues_csv}")
    if args.markdown:
        write_markdown(args.markdown, comparisons, rows, skipped)
        print(f"Wrote {args.markdown}")
    if args.html:
        write_html(args.html, comparisons, rows, skipped)
        print(f"Wrote {args.html}")
    if args.output_dir:
        # Every project checked is listed in the index, including those with nothing in range.
        written = write_output_dir(args.output_dir, list(dict.fromkeys(project_locators)), comparisons, rows,
                                   issue_rows, skipped, issues_failed)
        print(f"Wrote {args.output_dir.rstrip('/' + os.sep)}{os.sep} ({', '.join(written)})")
    if issues_failed:
        sys.exit(1)
    if issue_failures:
        print(f"  ! issue results are incomplete: {issue_failures} comparison(s) failed", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
