#   Prerequisites:
#   - FOSSA API token with read access (a push-only token is rejected with 403)
#
#   Usage:
#   - Provide the token, either:
#     - export FOSSA_API_KEY="<fossa api key>"
#     - or put FOSSA_API_KEY=<fossa api key> in a .env file next to this script
#
#   - Run the script:
#     - python3 revision_compare.py                                   # shows help; a project scope is required
#     - python3 revision_compare.py --start 2026-12-01 --end 2026-12-31 --all-projects
#     - python3 revision_compare.py --start 2026-12-01 --project "custom+12345/my-project"
#     - python3 revision_compare.py --start 2026-12-01 --title petclinic --branch main
#     - python3 revision_compare.py --start 2026-12-01 --boundary   # one diff per branch: baseline vs latest
#     - python3 revision_compare.py --help
#
#   How it works:
#     For each project, revisions are grouped per branch and filtered on createdAt
#     (the API has no date filter). By default each revision in the range is compared
#     with the previous revision on the same branch; the first revision in the range is
#     compared with the last revision before --start, when there is one (--no-baseline
#     disables that). Components are matched on their locator without the version and
#     reported as added / removed / updated / license_changed / depth_changed.

import argparse
import csv
import json
import os
import re
import sys
from datetime import datetime, time as dtime, timezone
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

FOSSA_API = "https://app.fossa.com/api"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

CSV_FIELDS = [
    "project", "branch",
    "from_revision", "to_revision", "from_date", "to_date",
    "change", "name", "purl", "package",
    "from_version", "to_version", "from_licenses", "to_licenses", "from_depth", "to_depth",
]
UNKNOWN_LICENSE = "unknown"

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


parser = argparse.ArgumentParser(description="Report component changes between FOSSA project revisions in a date range.")
parser.add_argument("--start", type=parse_date,
                    help="Only revisions created on/after this date (YYYY-MM-DD or ISO 8601, UTC). Default: no lower bound.")
parser.add_argument("--end", type=lambda v: parse_date(v, end_of_day=True),
                    help="Only revisions created on/before this date (inclusive). Default: now.")
parser.add_argument("--project", action="append", default=[],
                    help="Project locator, e.g. 'custom+12345/my-project'. Repeatable.")
parser.add_argument("--title", help="Projects whose title contains this text.")
parser.add_argument("--all-projects", action="store_true", help="All projects in the organization.")
parser.add_argument("--branch", action="append", default=[],
                    help="Only these branches. Repeatable. Default: all branches.")
parser.add_argument("--include-tags", action="store_true", help="Also compare revisions on tags.")
parser.add_argument("--boundary", action="store_true",
                    help="One diff per branch (baseline vs last revision in range) instead of consecutive pairs.")
parser.add_argument("--no-baseline", action="store_true",
                    help="Do not compare the first revision in range with the last revision before --start.")
parser.add_argument("--include-unchanged", action="store_true",
                    help="Also write a row (change=unchanged) for components present and unchanged in both revisions.")
parser.add_argument("--csv", default="./revision_compare_results.csv", help="Output CSV path.")
parser.add_argument("--json-dir", help="Also save each revision's raw dependency list as JSON here.")
if len(sys.argv) == 1:
    parser.print_help()
    sys.stdout.flush()
    print("\nerror: specify --project, --title or --all-projects", file=sys.stderr)
    sys.exit(2)
args = parser.parse_args()

scopes = sum([bool(args.project), bool(args.title), args.all_projects])
if scopes == 0:
    parser.error("specify --project, --title or --all-projects")
if scopes > 1:
    parser.error("--project, --title and --all-projects are mutually exclusive")

if args.start and args.end and args.start > args.end:
    parser.error("--start must be before --end")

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


def fossa_get(path: str, params: Optional[Dict] = None) -> Dict:
    resp = _session.get(f"{FOSSA_API}{path}", params=params, timeout=120)
    if resp.status_code == 403 and "push-only" in resp.text:
        sys.exit("FOSSA rejected the token: it is push-only. Create a full API token (Push only unchecked).")
    resp.raise_for_status()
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


def get_revisions(project_locator: str) -> Dict[str, List[Dict]]:
    """Revisions grouped per ref, sorted oldest → newest by createdAt. Keys are 'branch:<ref>' / 'tag:<ref>'."""
    data = fossa_get(f"/projects/{enc(project_locator)}/revisions", {"count": 1000})
    kinds = ["branch", "tag"] if args.include_tags else ["branch"]
    refs = {}
    for kind in kinds:
        for ref, revs in (data.get(kind) or {}).items():
            if args.branch and ref not in args.branch:
                continue
            if revs:
                refs[f"{kind}:{ref}"] = sorted(revs, key=lambda r: r.get("createdAt") or "")
    return refs


def get_dependencies(revision_locator: str) -> List[Dict]:
    deps, page = [], 1
    while True:
        data = fossa_get(f"/v2/revisions/{enc(revision_locator)}/dependencies", {"page": page, "count": 500})
        batch = data.get("dependencies") or []
        deps += batch
        if not batch or len(deps) >= (data.get("total") or 0):
            return deps
        page += 1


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


def index(deps: Iterable[Dict]) -> Dict[str, Dict]:
    """Key each dependency by its locator without the version."""
    return {split_locator(d["locator"])[0] + "+" + split_locator(d["locator"])[1]: d for d in deps}


def licenses(dep: Optional[Dict]) -> str:
    if dep is None:
        return ""
    return ";".join(sorted(dep.get("licenses") or [])) or UNKNOWN_LICENSE


def depth(dep: Optional[Dict]) -> str:
    if dep is None:
        return ""
    return "direct" if dep.get("depth") == 1 else "transitive"


def diff(old: Dict[str, Dict], new: Dict[str, Dict]) -> List[Dict]:
    rows = []
    for key in sorted(old.keys() | new.keys()):
        a, b = old.get(key), new.get(key)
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
        current = b or a
        for change in changes:
            rows.append({
                "change": change,
                "name": current.get("title") or split_locator(current["locator"])[1],
                "purl": to_purl(current["locator"]),
                "package": key,
                "from_version": a_ver,
                "to_version": b_ver,
                "from_licenses": licenses(a),
                "to_licenses": licenses(b),
                "from_depth": depth(a),
                "to_depth": depth(b),
            })
    return rows

# ============================================================
# Main
# ============================================================


def in_range(revision: Dict) -> bool:
    ts = created_at(revision)
    return (not args.start or ts >= args.start) and (not args.end or ts <= args.end)


def pairs(revisions: List[Dict]) -> List[Tuple[Dict, Dict]]:
    """Which (from, to) revisions to compare for one ref."""
    selected = [r for r in revisions if in_range(r)]
    if not selected:
        return []
    before = [r for r in revisions if args.start and created_at(r) < args.start]
    chain = ([before[-1]] if before and not args.no_baseline else []) + selected
    if len(chain) < 2:
        return []
    if args.boundary:
        return [(chain[0], chain[-1])]
    return list(zip(chain, chain[1:]))


def short(revision_locator: str) -> str:
    return revision_locator.rpartition("$")[2]


def main():
    _session.headers["Authorization"] = f"Bearer {load_api_key()}"

    if args.project:
        project_locators = args.project
    else:
        # No pre-filter on lastAnalyzed: it only reflects the project's default branch,
        # so it would hide projects whose other branches have revisions in range.
        project_locators = [p["id"] for p in get_projects()]
        print(f"Checking {len(project_locators)} project(s)")

    if args.json_dir:
        os.makedirs(args.json_dir, exist_ok=True)

    dep_cache: Dict[str, Dict[str, Dict]] = {}

    def deps_for(revision: Dict) -> Dict[str, Dict]:
        loc = revision["locator"]
        if loc not in dep_cache:
            deps = get_dependencies(loc)
            dep_cache[loc] = index(deps)
            if args.json_dir:
                name = re.sub(r"[^A-Za-z0-9._-]+", "_", loc)[:200]
                with open(os.path.join(args.json_dir, f"{name}.json"), "w", encoding="utf-8") as f:
                    json.dump(deps, f, indent=2)
        return dep_cache[loc]

    rows: List[Dict] = []
    compared = 0
    for project in project_locators:
        try:
            refs = get_revisions(project)
        except requests.HTTPError as e:
            print(f"  ! {project}: could not list revisions ({e})", file=sys.stderr)
            continue
        for ref, revisions in refs.items():
            for old, new in pairs(revisions):
                if not old.get("resolved") or not new.get("resolved"):
                    print(f"  ! {project} {ref}: skipping unresolved revision(s)", file=sys.stderr)
                    continue
                changes = diff(deps_for(old), deps_for(new))
                compared += 1
                print(f"{project} [{ref}] {short(old['locator'])} → {short(new['locator'])}: {len(changes)} change(s)")
                for row in changes:
                    rows.append({
                        "project": project,
                        "branch": ref.partition(":")[2] if ref.startswith("branch:") else ref,
                        "from_revision": old["locator"],
                        "to_revision": new["locator"],
                        "from_date": old["createdAt"],
                        "to_date": new["createdAt"],
                        **row,
                    })

    with open(args.csv, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
        writer.writeheader()
        writer.writerows(rows)

    totals = {}
    for row in rows:
        totals[row["change"]] = totals.get(row["change"], 0) + 1
    summary = ", ".join(f"{k}={v}" for k, v in sorted(totals.items())) or "no changes"
    print(f"\n{compared} comparison(s), {len(rows)} row(s): {summary}")
    print(f"Wrote {args.csv}")


if __name__ == "__main__":
    main()
