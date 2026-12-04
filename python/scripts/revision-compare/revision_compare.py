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
import hashlib
import json
import os
import re
import sys
import time
from datetime import datetime, time as dtime, timezone
from typing import Dict, Iterable, List, Optional, Tuple
from urllib.parse import quote

import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry

__version__ = "0.1.0"

FOSSA_API = "https://app.fossa.com/api"
SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))

CSV_FIELDS = [
    "project", "branch",
    "from_revision", "to_revision", "from_date", "to_date",
    "change", "name", "purl", "package",
    "from_version", "to_version", "from_licenses", "to_licenses", "from_depth", "to_depth",
]
UNKNOWN_LICENSE = "unknown"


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
    parser.add_argument("--branch", action="append", default=[],
                        help="Only these branches. Repeatable. Default: all branches.")
    parser.add_argument("--include-tags", action="store_true", help="Also compare revisions on tags.")
    parser.add_argument("--summary", "--boundary", dest="summary", action="store_true",
                        help="One diff per branch: the state at --start (baseline) vs the last revision in range, "
                             "instead of consecutive pairs. --boundary is an alias.")
    parser.add_argument("--no-baseline", action="store_true",
                        help="Do not compare the first revision in range with the last revision before --start.")
    parser.add_argument("--include-unchanged", action="store_true",
                        help="Also write a row (change=unchanged) for components present and unchanged in both revisions.")
    parser.add_argument("--csv", help="Write the changes as CSV here.")
    parser.add_argument("--json-dir", help="Also save each revision's raw dependency list as JSON here.")
    parser.add_argument("--html", help="Also write a self-contained, filterable HTML report here.")
    parser.add_argument("--markdown", help="Also write a Markdown report here.")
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
    if scopes > 1:
        parser.error("--project, --title and --all-projects are mutually exclusive")
    if not (parsed.csv or parsed.html or parsed.markdown):
        parser.error("specify at least one output: --csv, --html or --markdown")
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


def fossa_get(path: str, params: Optional[Dict] = None) -> Dict:
    resp = _session.get(f"{FOSSA_API}{path}", params=params, timeout=120)
    if resp.status_code == 403 and "push-only" in resp.text:
        sys.exit("FOSSA rejected the token: it is push-only. Create a full API token (Push only unchecked).")
    if resp.status_code == 401:
        sys.exit("FOSSA rejected the token (401 Unauthorized). Check FOSSA_API_KEY.")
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


REVISIONS_PAGE = 1000  # the revisions endpoint's maximum count, applied per ref


def get_revisions(project_locator: str) -> Dict[str, List[Dict]]:
    """Revisions grouped per ref, sorted oldest → newest by createdAt. Keys are 'branch:<ref>' / 'tag:<ref>'.

    The endpoint returns at most REVISIONS_PAGE revisions per ref; `offset` pages further,
    so keep fetching while any ref filled its page.
    """
    kinds = ["branch", "tag"] if args.include_tags else ["branch"]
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
    current = b or a
    return [{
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
    } for change in changes]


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
            # Several versions installed side by side: match them version by version.
            for version in sorted(a_versions.keys() | b_versions.keys()):
                rows += compare(key, a_versions.get(version), b_versions.get(version))
    return rows

# ============================================================
# Reports (HTML / Markdown)
# ============================================================

CHANGE_ORDER = ["license_changed", "added", "removed", "updated", "depth_changed", "unchanged"]


def report_meta(comparisons: List[Dict], rows: List[Dict]) -> Dict:
    totals = {c: 0 for c in CHANGE_ORDER}
    for row in rows:
        totals[row["change"]] = totals.get(row["change"], 0) + 1
    return {
        "version": __version__,
        "generated": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "start": args.start.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if args.start else "(no lower bound)",
        "end": args.end.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if args.end else "(now)",
        "mode": "summary" if args.summary else "consecutive",
        "projects": len({c["project"] for c in comparisons}),
        "comparisons": len(comparisons),
        "totals": {k: v for k, v in totals.items() if v or k != "unchanged"},
    }


def counts(rows: List[Dict]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for row in rows:
        out[row["change"]] = out.get(row["change"], 0) + 1
    return out


def fmt_counts(c: Dict[str, int]) -> str:
    sym = {"added": "+", "removed": "−", "updated": "~", "license_changed": "L", "depth_changed": "D"}
    parts = [f"{sym[k]}{c[k]}" for k in sym if c.get(k)]
    return " ".join(parts) or "no changes"


def md_cell(value: str) -> str:
    return (value or "").replace("|", "\\|").replace("\n", " ")


def md_from_to(a: str, b: str) -> str:
    a, b = md_cell(a).replace(";", ", "), md_cell(b).replace(";", ", ")
    return (a or "—") if a == b else f"{a or '—'} → {b or '—'}"


def write_markdown(path: str, comparisons: List[Dict], rows: List[Dict], skipped: List[Dict]) -> None:
    meta = report_meta(comparisons, rows)
    out = [
        "# Revision component changes",
        "",
        f"- **Range:** {meta['start']} → {meta['end']}",
        f"- **Mode:** {meta['mode']}",
        f"- **Projects:** {meta['projects']}, **comparisons:** {meta['comparisons']}",
        f"- **Generated:** {meta['generated']} by revision_compare.py {meta['version']}",
        "",
        "| Change | Count |",
        "|---|---:|",
        *[f"| {k} | {v} |" for k, v in meta["totals"].items()],
        "",
    ]
    if skipped:
        out += ["## Not compared", "",
                "These were skipped, so the changes below may be incomplete.", "",
                "| Project | Branch | Reason |", "|---|---|---|"]
        out += [f"| {md_cell(x['project'])} | {md_cell(x['branch'])} | {md_cell(x['reason'])} |" for x in skipped]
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
        out += [f"## {md_cell(project)} — `{branch}`", ""]
        out += [f"- `{short(c['from_revision'])}` → `{short(c['to_revision'])}`: {fmt_counts(c['counts'])}" for c in comps]
        out.append("")
        for c in comps:
            changed = [r for r in c["rows"] if r["change"] != "unchanged"]
            if not changed:
                continue
            out += [f"### `{short(c['from_revision'])}` → `{short(c['to_revision'])}`", "",
                    "| Change | Component | purl | Version | Licenses | Depth |", "|---|---|---|---|---|---|"]
            for r in changed:
                out.append(
                    f"| {r['change']} | {md_cell(r['name'])} | `{md_cell(r['purl'])}` | "
                    f"{md_from_to(r['from_version'], r['to_version'])} | "
                    f"{md_from_to(r['from_licenses'], r['to_licenses'])} | "
                    f"{md_from_to(r['from_depth'], r['to_depth'])} |")
            unchanged = len(c["rows"]) - len(changed)
            if unchanged:
                out.append(f"\n_{unchanged} unchanged component(s) omitted._")
            out.append("")
    with open(path, "w", encoding="utf-8") as f:
        f.write("\n".join(out))


HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Revision component changes</title>
<style>
:root {
  --bg: #ffffff; --fg: #1f2328; --muted: #656d76; --border: #d0d7de; --panel: #f6f8fa;
  --added: #1a7f37; --added-bg: #dafbe1; --removed: #cf222e; --removed-bg: #ffebe9;
  --updated: #9a6700; --updated-bg: #fff8c5; --license: #8250df; --license-bg: #fbefff;
  --depth: #0969da; --depth-bg: #ddf4ff; --unchanged: #656d76; --unchanged-bg: #f6f8fa;
}
@media (prefers-color-scheme: dark) {
  :root {
    --bg: #0d1117; --fg: #e6edf3; --muted: #8d96a0; --border: #30363d; --panel: #161b22;
    --added: #3fb950; --added-bg: #12261e; --removed: #f85149; --removed-bg: #2d1214;
    --updated: #d29922; --updated-bg: #2b2111; --license: #bc8cff; --license-bg: #231a35;
    --depth: #58a6ff; --depth-bg: #0c2341; --unchanged: #8d96a0; --unchanged-bg: #161b22;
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
.arrow { color: var(--muted); }
.empty { color: var(--muted); padding: 12px; }
@media print {
  .filters { display: none; }
  details { break-inside: avoid; }
  details > summary { list-style: none; }
}
</style>
</head>
<body>
<main>
<h1>Revision component changes</h1>
<div class="meta" id="meta"></div>
<div class="cards" id="cards"></div>
<div id="skipped"></div>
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
  depth_changed: "depth changed", unchanged: "unchanged"};
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&":"&amp;","<":"&lt;",">":"&gt;","\\"":"&quot;","'":"&#39;"}[c]));
const short = loc => loc.slice(loc.lastIndexOf("$") + 1);
const lic = s => (s || "").split(";").join(", ");
const fromTo = (a, b) => a === b ? esc(a || "—") : `${esc(a || "—")} <span class="arrow">→</span> ${esc(b || "—")}`;
const badge = c => `<span class="badge ${c}">${LABELS[c] || c}</span>`;
const m = DATA.meta;

document.getElementById("meta").textContent =
  `${m.start} → ${m.end} · ${m.mode} comparisons · ${m.projects} project(s), ${m.comparisons} comparison(s) · generated ${m.generated} by revision_compare.py ${m.version}`;
document.getElementById("cards").innerHTML = Object.entries(m.totals)
  .map(([k, v]) => `<div class="card"><div class="n">${v}</div><div class="l">${badge(k)}</div></div>`).join("");

if (DATA.skipped.length) {
  document.getElementById("skipped").innerHTML = `<h2>Not compared</h2>
    <p class="meta">These were skipped, so the changes below may be incomplete.</p><div class="scroll"><table>
    <tr><th>Project</th><th>Branch</th><th>Reason</th></tr>
    ${DATA.skipped.map(x => `<tr><td>${esc(x.project)}</td><td>${esc(x.branch)}</td><td>${esc(x.reason)}</td></tr>`).join("")}
  </table></div>`;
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
projects.forEach(p => fProject.insertAdjacentHTML("beforeend", `<option>${esc(p)}</option>`));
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
  const groups = {};
  DATA.comparisons.filter(c => !project || c.project === project)
    .forEach(c => (groups[c.project + "\\u0000" + c.branch] ??= []).push(c));
  const html = Object.entries(groups).map(([key, comps]) => {
    const [proj, branch] = key.split("\\u0000");
    const timeline = comps.map(c => `<code>${esc(short(c.from_revision))}</code> → <code>${esc(short(c.to_revision))}</code>: ${esc(c.summary)}`).join("<br>");
    const sections = comps.map(c => {
      let rows = c.rows.filter(keep);
      // "from_*" columns sort on the from value, falling back to "to_*" for added components.
      const val = r => String(r[sortKey] || r[sortKey.replace("from_", "to_")] || "");
      if (sortKey) rows = [...rows].sort((a, b) => val(a).localeCompare(val(b)) * sortDir);
      const body = rows.length ? `<div class="scroll"><table>
        <tr>${COLS.map(([k, l]) => `<th data-k="${k}">${l}${sortKey === k ? (sortDir > 0 ? " ▲" : " ▼") : ""}</th>`).join("")}</tr>
        ${rows.map(r => `<tr><td>${badge(r.change)}</td><td>${esc(r.name)}</td><td class="purl">${esc(r.purl)}</td>
          <td>${fromTo(r.from_version, r.to_version)}</td><td>${fromTo(lic(r.from_licenses), lic(r.to_licenses))}</td>
          <td>${fromTo(r.from_depth, r.to_depth)}</td></tr>`).join("")}
      </table></div>` : `<div class="empty">No matching changes.</div>`;
      return `<details ${rows.length ? "open" : ""}><summary><code>${esc(short(c.from_revision))}</code> → <code>${esc(short(c.to_revision))}</code>
        <span class="arrow">(${esc(c.from_date.slice(0, 16).replace("T", " "))} → ${esc(c.to_date.slice(0, 16).replace("T", " "))})</span>
        · ${esc(c.summary)} · showing ${rows.length}</summary>${body}</details>`;
    }).join("");
    return `<h2>${esc(proj)} — <code>${esc(branch)}</code></h2><div class="timeline">${timeline}</div>${sections}`;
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


def write_html(path: str, comparisons: List[Dict], rows: List[Dict], skipped: List[Dict]) -> None:
    data = {
        "meta": report_meta(comparisons, rows),
        "skipped": skipped,
        "comparisons": [{**{k: v for k, v in c.items() if k != "counts"}, "summary": fmt_counts(c["counts"])}
                        for c in comparisons],
    }
    payload = json.dumps(data, ensure_ascii=False).replace("</", "<\\/")
    with open(path, "w", encoding="utf-8") as f:
        f.write(HTML_TEMPLATE.replace("__DATA__", payload))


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
    if args.summary:
        return [(chain[0], chain[-1])]
    return list(zip(chain, chain[1:]))


def short(revision_locator: str) -> str:
    return revision_locator.rpartition("$")[2]


def main(argv: Optional[List[str]] = None):
    global args
    args = parse_args(sys.argv[1:] if argv is None else argv)
    _session.headers["Authorization"] = f"Bearer {load_api_key()}"

    if args.project:
        project_locators = args.project
    else:
        # No pre-filter on lastAnalyzed: it only reflects the project's default branch,
        # so it would hide projects whose other branches have revisions in range.
        project_locators = [p["id"] for p in get_projects()]
        print(f"Checking {len(project_locators)} project(s)")

    dep_cache: Dict[str, Optional[Dict[str, Dict[str, Dict]]]] = {}
    snapshots: Dict[str, List[Dict]] = {}

    def deps_for(revision: Dict) -> Optional[Dict[str, Dict[str, Dict]]]:
        """Indexed dependencies of a revision (cached), or None when FOSSA's list is incomplete."""
        loc = revision["locator"]
        if loc not in dep_cache:
            deps = get_dependencies(loc)
            dep_cache[loc] = None if deps is None else index(deps)
            if deps is not None and args.json_dir:
                snapshots[loc] = deps  # written after the failure guard, like the other outputs
        return dep_cache[loc]

    rows: List[Dict] = []
    comparisons: List[Dict] = []
    skipped: List[Dict] = []

    failures = 0

    def skip(project: str, ref: str, reason: str, failure: bool = False) -> None:
        nonlocal failures
        failures += failure
        print(f"  ! {project} [{ref}]: {reason}", file=sys.stderr)
        skipped.append({"project": project, "branch": ref.removeprefix("branch:"), "reason": reason})

    # One failing project or comparison is reported and skipped, and the results gathered
    # so far are written. If nothing could be compared because of failures, no output is
    # written (so existing reports are not replaced by empty ones) and the exit code is 1.
    for project in project_locators:
        try:
            refs = get_revisions(project)
        except (requests.RequestException, ValueError) as e:
            skip(project, "*", f"could not list revisions ({e})", failure=True)
            continue
        for ref, revisions in refs.items():
            # Compare resolved revisions only, so a scan still being analyzed is bridged
            # rather than dropping the comparisons on either side of it.
            resolved = [r for r in revisions if r.get("resolved")]
            pending = [r for r in revisions if not r.get("resolved") and in_range(r)]
            if pending:
                skip(project, ref, f"{len(pending)} unresolved revision(s) in range not compared: "
                     + ", ".join(short(r["locator"]) for r in pending))
            before = [r for r in revisions if args.start and created_at(r) < args.start]
            has_in_range = any(in_range(r) for r in resolved)
            if has_in_range and before and not before[-1].get("resolved") and not args.no_baseline:
                older = [r for r in before if r.get("resolved")]
                fallback = f"using older {short(older[-1]['locator'])} as the baseline" if older else "no resolved baseline"
                skip(project, ref, f"baseline {short(before[-1]['locator'])} before --start is unresolved; {fallback}")
            for old, new in pairs(resolved):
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
                comparisons.append({**context, "rows": changes, "counts": counts(changes)})
                rows += changes
                print(f"{project} [{ref}] {pair}: {fmt_counts(counts(changes))}")

    if failures and not comparisons:
        sys.exit(f"\nNothing compared: {failures} failure(s), see warnings above. No output written.")

    if args.json_dir:
        os.makedirs(args.json_dir, exist_ok=True)
        for loc, deps in snapshots.items():
            # The sanitized name alone can collide (e.g. "$release/1" vs "$release_1"),
            # so suffix a short hash of the full locator.
            digest = hashlib.sha256(loc.encode("utf-8")).hexdigest()[:10]
            name = re.sub(r"[^A-Za-z0-9._-]+", "_", loc)[:180] + "-" + digest
            with open(os.path.join(args.json_dir, f"{name}.json"), "w", encoding="utf-8") as f:
                json.dump(deps, f, indent=2)

    if args.csv:
        with open(args.csv, "w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=CSV_FIELDS)
            writer.writeheader()
            writer.writerows({k: csv_safe(v) for k, v in row.items() if k in CSV_FIELDS} for row in rows)

    totals = {}
    for row in rows:
        totals[row["change"]] = totals.get(row["change"], 0) + 1
    summary = ", ".join(f"{k}={v}" for k, v in sorted(totals.items())) or "no changes"
    print(f"\n{len(comparisons)} comparison(s), {len(rows)} row(s): {summary}"
          + (f", {len(skipped)} skipped (see warnings)" if skipped else ""))
    if args.csv:
        print(f"Wrote {args.csv}")
    if args.markdown:
        write_markdown(args.markdown, comparisons, rows, skipped)
        print(f"Wrote {args.markdown}")
    if args.html:
        write_html(args.html, comparisons, rows, skipped)
        print(f"Wrote {args.html}")


if __name__ == "__main__":
    main()
