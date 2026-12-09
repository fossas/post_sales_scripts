# revision-compare

Current version: **0.2.0** (`python3 revision_compare.py --version`). The HTML and Markdown
reports record the version that generated them.

> Status: working script (`revision_compare.py`), tested against a sample project.

Compare the components (name, purl, version, license) of FOSSA project revisions
within a date range, and report what was **added**, **removed**, **updated**
(version change) or had a **license change** between consecutive revisions.
With `--issues`, the FOSSA issues (vulnerability, licensing, quality) of the same revisions
are compared too, and reported as **new**, **fixed** or **carried over** (see [Issues](#issues)).

## Prerequisites

- Python 3.9+ with `requests` (see `python/requirements.txt`).
- A **full** FOSSA API token. Push-only tokens are rejected with
  `403 ForbiddenError (code 2005): "This request is not permitted using a push-only API Token"`.
  Create one under *Account Settings → Integrations → API* with "Push only" unchecked.
- Provide the token as `FOSSA_API_KEY`. The script uses the environment variable first and
  falls back to a `.env` file next to the script (ignored by git):

  ```bash
  cd python/scripts/revision-compare
  echo 'FOSSA_API_KEY=your-token' > .env
  chmod 600 .env
  ```

  Or for a single run: `FOSSA_API_KEY=your-token python3 revision_compare.py ...`

## Usage

A project scope is required: exactly one of `--project`, `--title` or `--all-projects`.
At least one output is required: `--csv`, `--issues-csv`, `--html`, `--markdown` and/or `--output-dir` (there is no default).
Running the script with no options prints the help and exits.

```bash
cd python/scripts/revision-compare

# All projects, all branches, revisions created in December 2026
python3 revision_compare.py --start 2026-12-01 --end 2026-12-31 --all-projects --csv changes.csv

# One project, one branch
python3 revision_compare.py --start 2026-12-01 \
  --project "custom+<orgId>/my-project" --branch main --html report.html

# Projects whose title contains "petclinic", one summary diff per branch (state at start vs end)
python3 revision_compare.py --start 2026-12-01 --end 2026-12-31 --title petclinic --summary --markdown report.md

# Same, plus the issues that were introduced, fixed or carried over
python3 revision_compare.py --start 2026-12-01 --end 2026-12-31 --title petclinic --summary \
  --issues-csv issues.csv --html report.html

# A folder with an org summary and one report per project
python3 revision_compare.py --start 2026-12-01 --end 2026-12-31 --all-projects --issues --output-dir reports

# Org-wide: each project's default branch plus its 2 most recently scanned other branches,
# with single-scan branches reported as an inventory
python3 revision_compare.py --all-projects --max-branches 3 --baseline --issues --output-dir reports
```

| Option | Description |
|---|---|
| `--version` | Print the script version and exit. |
| `--start` / `--end` | Date range on revision `createdAt`, as `YYYY-MM-DD` (UTC, `--end` inclusive) or ISO 8601. Both optional. |
| `--project` | Project locator, e.g. `custom+<orgId>/my-project`. Repeatable. |
| `--title` | Projects whose title contains this text. |
| `--all-projects` | All projects in the organization. |
| `--skip-project` | Skip projects whose locator or title matches this glob, e.g. `--skip-project 'git+github.com/org/slow-repo'` or `--skip-project 'Legacy *'`. Repeatable. Useful for projects FOSSA is slow to answer for, which can otherwise hold a run up for minutes. Skipped projects are listed under *Not compared*. With `--project`, a title pattern needs the project's title: CSV-only runs then look it up (one `/v2/projects` request per project whose locator doesn't already match). |
| `--branch` | Only these branches. Repeatable. Default: all branches. |
| `--default-branch` | Only compare each project's default branch (as set in FOSSA). Recommended for org-wide runs: feature branches mostly repeat the same changes and multiply API calls. A project with no default branch set is listed under *Not compared*. If the default branch can't be looked up (a failed request, with `--project`), the project is skipped as a failure (see [How it works](#how-it-works)). Not with `--branch`. |
| `--max-branches N` | Compare each project's default branch plus up to N−1 other branches, most recently scanned first (see [Branch selection](#branch-selection)). `--max-branches 1` is the default branch only. Not with `--branch` or `--default-branch`. |
| `--exclude-branch GLOB` | With `--max-branches`: skip non-default branches matching this glob. Repeatable. Replaces the default excludes `copilot/*`, `dependabot/*`, `renovate/*`. |
| `--no-default-excludes` | With `--max-branches`: don't skip the default excludes. |
| `--include-tags` | Also compare revisions on tags (branches only by default). Ignored with `--max-branches`. |
| `--summary` | One diff per branch: the state at `--start` (last revision before it, else the first in range) vs the last revision in range, skipping empty scans at either end. Intermediate churn is collapsed. Alias: `--boundary`. |
| `--no-baseline` | Don't use the last revision *before* `--start` as the baseline. (Unrelated to `--baseline`.) |
| `--baseline` | For a branch with a single analysed revision, report that revision's components (and, with `--issues`, its active issues) as `change=baseline` rows instead of nothing (see [Baseline](#baseline-single-scan-branches)). |
| `--keep-empty-scans` | Treat resolved scans with 0 dependencies as real states, so changes to and from them are reported (see [empty scans](#how-it-works)). Default: they are left out and bridged. |
| `--include-unchanged` | Also write a row with `change=unchanged` for components present and unchanged in both revisions, giving the full component list. With `--issues`, the same applies to issues. |
| `--issues` | Also compare the active FOSSA issues of the same revisions (see [Issues](#issues)). Adds issue sections to the HTML and Markdown reports and issue counts to the console. |
| `--csv` | Write the changes as CSV (see [Output](#output)). |
| `--issues-csv` | Write the issue changes as CSV (see [Issues](#issues)). Implies `--issues`. |
| `--html` | Also write a self-contained HTML report (see [Reports](#reports)). |
| `--markdown` | Also write a Markdown report (see [Reports](#reports)). |
| `--output-dir` | Write a folder of reports: an org summary, the combined CSVs and an HTML and Markdown report per project (see [Output folder](#output-folder)). Can be combined with the other outputs. |
| `--json-dir` | Also save the raw dependency list of each revision used in a completed comparison or `--baseline` inventory, as JSON (one file per revision, named after its locator plus a short hash). Revisions that were not compared get no snapshot, e.g. intermediate revisions with `--summary`, empty scans, or a revision whose pair was skipped because the other side failed. |

### Baseline (single-scan branches)

A comparison needs two analysed revisions on the same branch. In some organizations most
branches have only one analysed scan (e.g. one scan per pull-request branch), so a run reports
nothing for them. With `--baseline`, such a branch gets one **baseline** comparison instead:

- It applies when, after the date range and `--no-baseline` rules, the branch has exactly one
  analysed revision to compare. Branches with two or more are diffed as usual, with no baseline row.
- One row per component (one per version when several are installed side by side), with
  `change=baseline`, the `from_*` columns empty and `to_version`, `to_licenses`, `to_depth` filled.
- With `--issues`, one row per active issue of that revision, with `change=baseline`. The
  uncertain-issue-baseline flag (see [Issues](#issues)) doesn't apply.

These rows are an **inventory, not changes**: what the branch uses, not what it changed. The
reports label the comparison *baseline (single scan): `<revision>`*, count baseline rows apart
from the change totals, and in the [org summary](#output-folder) group them as *in use (baseline)*,
which shows which packages are in use across most projects. Without `--baseline` nothing changes.

### Branch selection

`--max-branches N` limits each project to its default branch plus up to N−1 other branches:

1. The default branch (as set in FOSSA) is always compared, if it has revisions.
2. The remaining N−1 slots go to the other branches, most recently scanned first (by the
   `createdAt` of the branch's latest revision; ties in name order).
3. Only branches with something to compare take a slot: two or more analysed revisions to
   compare (the date range and `--no-baseline` rules apply), or one with `--baseline`.
4. Branches matching an exclude glob never take a slot. The defaults are `copilot/*`,
   `dependabot/*` and `renovate/*` (bot branches that mostly repeat the default branch's changes).
   `--exclude-branch GLOB` (repeatable) replaces them; `--no-default-excludes` drops them. Globs
   use shell-style matching (`fnmatch`), are case-sensitive, and `*` also matches `/`. The
   default branch is never excluded.

If a project has no default branch set in FOSSA, its N most recent usable branches are compared and a
*Not compared* note says so. If the default branch can't be looked up (a failed request, with
`--project`), the project is skipped as a failure instead, since the branches would be picked differently. Branches are selected from the one revisions listing per project,
so dependencies and issues are only fetched for the selected branches (a selected branch that turns out
to hold only empty scans still uses its slot). Tags are not considered.

### Reports

Alongside the CSV, the script can write human-readable reports:

```bash
python3 revision_compare.py --start 2026-12-01 --all-projects \
  --html report.html --markdown report.md
```

- Both reports show the project's FOSSA title at the top (or the first five titles when a run
  covers several projects), and use titles in their project headings, each linked to the project's page in FOSSA. If a title can't be
  looked up, the project locator is shown instead. With `--project`, that is one extra
  `/v2/projects` request per project, made only when `--html`, `--markdown` or `--output-dir` is requested
  (or when a `--skip-project` pattern needs the title).
- **HTML**: a single self-contained file (no external assets) with totals per change type,
  a *License changes* section, and per project/branch a revision timeline plus one
  collapsible, sortable table per comparison. Filter by project, change type, or search by
  component/purl. Supports light and dark mode. For a PDF, open it in a browser and
  *Print → Save as PDF* (all sections are expanded for printing).
- **Markdown**: the same summary, license changes and per-comparison tables, suitable for
  pasting into a PR, Jira or Confluence. `unchanged` rows are counted but not listed.

With `--issues`, both reports also get issue totals, a *New issues* table (all new issues,
most severe first) and, per comparison, an *Issues* table above the component table, with
each issue linked to FOSSA. A comparison whose issue baseline is uncertain (see [Issues](#issues))
is marked as such in its timeline line and above its issue table. In the HTML report the search also matches issues (CVE, package);
the change-type filter applies to components only.

### Output folder

`--output-dir DIR` writes one folder per run, for sharing or browsing many projects at once:

```text
reports/
├── index.html           org summary (self-contained, light and dark mode)
├── index.md             the same summary in Markdown
├── changes.csv          all component changes (same columns as --csv)
├── issues.csv           all issue changes (with --issues; same columns as --issues-csv)
└── projects/
    ├── payments-api-1a2b3c4d.html   the HTML report for one project
    └── payments-api-1a2b3c4d.md     the Markdown report for one project
```

`DIR` is created if needed. Files with these names are overwritten; other files in the folder
are left alone (so reports of projects from an earlier run stay until you remove them).

The **index** lists, top to bottom:

1. Org totals per component change type (and per issue change with `--issues`), plus, with
   `--baseline`, separate *Baseline* totals of components and issues. Counted once per project:
   see below.
2. **Projects**: every project checked, with its comparisons and counts per change type (and
   new / fixed / carried-over issues). Each title links to the project's report and to FOSSA.
   Projects with no comparisons show *no changes in range*, or *not compared* if something of
   theirs was skipped; informational notes alone (see below) don't make a project *not compared*.
   A project with comparisons and skipped entries shows *N not compared* under its title, counting
   skipped entries only, and one with an uncertain issue baseline (see [Issues](#issues)) shows
   *issue baseline uncertain in N comparison(s)*. Sorted by total changes; click a header to
   sort, or search by title.
   With `--baseline`, a *Baseline* column (and *Baseline issues* with `--issues`); baseline rows
   don't count as changes.
3. **Across projects**: component changes grouped by package and change type, with the number
   of projects affected and the version transition (the only one, else the most common, else
   *several*). Changes that hit the most projects come first; the first 50 groups are shown
   (HTML: *Show all*; Markdown: top 50 only). With `--baseline`, *in use (baseline)* groups list
   the packages of single-scan branches by number of projects: in HTML mixed in, with a filter
   for changes or baseline only; in Markdown as a separate top-50 table.
4. **License changes** across the org, if any.
5. With `--issues`, **New issues** across the org, most severe first.
6. **Not compared**: everything skipped (collapsed by default in HTML), then the
   informational notes, tagged *note* (Markdown: a *Notes* table). Notes leave nothing out of
   the report: unanalysed revisions and empty scans ignored, an unresolved baseline replaced
   by an older one, `--max-branches` falling back to the most recent branches, or an uncertain
   issue baseline. With notes
   only, the section is titled *Notes*. The same split applies to the per-project and
   single-file reports.

**Counted once per project.** In the index (totals, projects table, *Across projects*, license
changes and new issues), a change found on several branches of the same project counts once:
components are matched on project, package, change, from/to version and from/to licenses (so
MIT → Apache-2.0 and MIT → GPL-3.0 stay apart); issues on project, category, issue, title (the
license for licensing issues, so policy conflicts for two licenses stay apart), package, change
and from/to version. The license and new-issue tables list
every branch the change was seen on. Because the match ignores the branch and revisions, the
same change recurring on one branch (e.g. a bump reverted and redone) also counts once there.
The per-project reports, `changes.csv` and `issues.csv` keep every row. So a project report can show a larger total than the index (e.g. 23 updates found on 3 branches are 69 rows there, but 23 in the index); when that happens, the project report also states the unique count, e.g. *"69 change rows across 3 branches · 23 unique"*. The same applies to issue rows (e.g. *"4 issue rows across 2 branches · 2 unique (2 new)"*), also when only the issues repeat.

A per-project report is written for every project with at least one comparison or skipped
entry (informational notes don't count), and links back to the index. Its file name (slug) is the project title (else its
locator) lowercased, with every run of characters other than `a-z 0-9 . _ -` replaced by `-`,
trimmed and cut to 60 characters, then `-` and the first 8 hex digits of the SHA-256 of the
locator. The hash keeps names unique when titles clash and stable across runs.

The failure rules are the same as for the single files: if failures leave nothing to compare,
nothing is written to `DIR`; if no comparison's issues could be fetched, `issues.csv` is not
written (an existing one is kept) and the script exits 1; if only some failed, everything is
written and the script exits 1 (see [Issues](#issues)).

### How it works

1. Select projects (`--project`, or `GET /v2/projects` for `--title` / `--all-projects`).
2. List each project's revisions per branch (`GET /projects/{locator}/revisions`).
3. Keep revisions whose `createdAt` falls within `--start` / `--end`
   (the API has no date filter, so this is done client-side).
4. On each branch, sort by `createdAt` and compare each revision with the previous one.
   The first revision in range is compared with the last revision **before** `--start`
   (if any), so changes introduced by the first in-range scan are not lost.
5. Fetch dependencies per revision (`GET /v2/revisions/{locator}/dependencies`, cached),
   match components by locator without version, and write one CSV row per change.
   A component with several kinds of change (e.g. version and depth) gets one row per kind.

Unresolved revisions are left out and the chain bridges them: with revisions A, B
(unresolved), C the comparison is A → C. In practice most of these are commits FOSSA recorded but
never analysed (no dependencies, no scan), so each branch reports them as a single count under
*Not compared* rather than listing every revision. The same applies to the baseline: if the last revision
before `--start` is unresolved, the newest resolved revision before it becomes the baseline,
and a *Not compared* note says which one was used.

**Empty scans** are bridged the same way. A resolved revision whose complete dependency list is
empty (0 dependencies, typically a failed or incomplete analysis) would otherwise show every
component as removed, then re-added: e.g. a branch whose first scan has 0 dependencies and whose
last has 1,481 would report 1,481 components added. Empty scans are left out of the chain: with
A, B (empty), C the comparison is A → C, and each branch gets one note with the count,
*N empty scan(s) (0 dependencies) ignored*. With `--summary` the endpoints are the first and last
non-empty revisions (only the revisions walked past at either end are fetched, so the count
covers those). An empty baseline before `--start` is replaced by the newest non-empty revision
before it (unless `--no-baseline`). With `--baseline`, a branch with a single non-empty revision
gets its inventory; a branch with only empty scans gets nothing. Issues follow the components:
an empty scan is not used for issue comparisons either. Empty scans are not failures.

This is a trade-off. In field data, zero-dependency scans are overwhelmingly failed analyses
(e.g. 20 → 0 → 20 dependencies), so bridging them is the default. But a resolved scan can
legitimately have no dependencies, e.g. after a project removes its last one; bridging then hides
those removals (and the issues they fix). `--keep-empty-scans` treats empty scans as real states
instead: a branch going from 155 dependencies to 0 reports 155 `removed` rows, and a failed
analysis in between reports everything removed, then re-added.

The dependencies endpoint has been seen to transiently return an **empty list** for a
resolved revision, which would show up as every component removed and then re-added.
A list shorter than the advertised total is retried (3 attempts); if it stays incomplete, the
comparisons with that revision are **skipped** rather than reported with phantom changes,
and listed under *Not compared*. An empty list is retried the same way, then accepted as a
genuinely empty revision: an empty scan, ignored as described above. If one project or comparison fails (network error, API error), it is skipped
the same way and the results gathered so far are still written. Each revision's dependency fetch
is settled once per run (including a failure): leaving out empty scans and the comparisons use
that same result, so a fetch that fails while empty scans are being sorted out is never retried
into a different answer later. A failed or incomplete revision stays in the chain and its
comparisons are skipped as failures; if leaving out empty scans leaves it with nothing to be
compared with, the failure is still recorded. If failures leave nothing
to compare, no output is written (existing reports and `--json-dir` snapshots are kept) and
the script exits 1.

A package installed in several versions at once (e.g. npm resolving it through different
dependency paths, or a pinned 1.35.0 next to a moving 1.43.x) is compared version by version:
versions present in both revisions match first; the remaining old and new versions are paired
in version order as `updated` rows; only what is left over is `removed` (old only) or `added`
(new only). A versionless locator (no `$version`) is matched like any other version.

### Issues

With `--issues`, the active issues of each revision are fetched once per category
(`GET /v2/issues`, cached per revision) and compared client-side, for the same comparisons
as the components. An issue is matched across revisions on its category, what it is, and
the package **without version**:

| Category | Matched on |
|---|---|
| vulnerability | `vulnId` (e.g. `CVE-2025-48924_mvn+org.apache.commons:commons-lang3`, already versionless), else `cve` / `title`, plus the package |
| licensing | issue `type` (e.g. `unlicensed_dependency`, `policy_conflict`) + license, plus the package |
| quality | issue `type`, plus the package |

| Change | Meaning |
|---|---|
| `new` | Only in the newer revision |
| `fixed` | Only in the older revision |
| `carried_over` | In both, but the package version changed: the version bump did **not** fix it |
| `unchanged` | In both, same version (only with `--include-unchanged`) |

Why not FOSSA's own compare (`scope[compareTo]`, `/v2/issues/compare/summaries`)? It works
per package **version**, so an issue that survives a version bump is reported as remediated
*and* new. For example, upgrading `jackson-databind` 2.15.2 → 2.17.2 in the sample project
left its 13 CVEs in place; FOSSA's compare counts them as remediated and re-introduced,
whereas this script reports them as `carried_over`, not fixed.

Only **active** issues count (`status=active`); ignored issues are left out of each revision.
So an issue that is active in the older revision but ignored in the newer one shows as `fixed`,
while an issue ignored in both revisions produces no row at all.

If a revision's issues can't be fetched (a network or API error, or FOSSA answering HTTP 202
because the revision's issue data is still being built), that comparison keeps its component
rows, gets no issue rows, and is listed under *Not compared*. If that happens for every
comparison, the issue CSV is not written (an existing one is kept) and the script exits 1. If it
happens for some comparisons only, all outputs are written (the issue results then lack those
comparisons), the script prints `issue results are incomplete: N comparison(s) failed` to
stderr, and exits 1, so a scheduled run can tell an incomplete issue export from a clean one.
An authentication failure (401, or a push-only token) is different: it stops the whole run
before anything is written.

**Uncertain issue baseline.** FOSSA may have no issue results for an older scan (seen on early
scans: dependencies present, zero issues), and the issue results we use give no signal for it. If the older revision has
no issues at all while the newer one has an issue on a component *at a version the older revision
already had*, that may be missing data, or the older scan was clean and the issue is genuinely
new (e.g. a new policy rule). The script can't tell, so it reports all issue rows as usual and
flags the comparison: a note *issue baseline uncertain: older scan `<rev>` has no issues in
FOSSA; 'new' issues may already have existed* (under *Notes*), a marker next to the comparison's
issue table in the HTML and Markdown reports, and in the index a marker on the project. These
issues count in the totals like any other; check the flagged comparisons before reading their
`new` issues as introduced. Issues on newly added components alone don't trigger this. The CSV
columns are unchanged.

A package with an issue in several versions at once is matched version by version: versions
on both sides are `unchanged`, the remaining old and new versions are paired in version order
as `carried_over`, and any left over are `fixed` / `new`.

Issue CSV (`--issues-csv`, same formula escaping as the component CSV):

| Column | Description |
|---|---|
| `project`, `branch`, `from_revision`, `to_revision`, `from_date`, `to_date` | As in the component CSV |
| `category` | `vulnerability`, `licensing` or `quality` |
| `change` | `new`, `fixed`, `carried_over`, `unchanged` (only with `--include-unchanged`), or `baseline` (only with `--baseline`) |
| `issue` | CVE id for vulnerabilities (else the `vulnId`); the issue type otherwise |
| `title` | Vulnerability title; the license for licensing issues |
| `severity`, `cvss` | Vulnerabilities only: `critical`, `high`, `medium`, `low` or `unknown`, and the CVSS score |
| `package` | Locator without version, e.g. `mvn+org.apache.commons:commons-lang3` |
| `name` | Package name as shown in FOSSA |
| `purl` | Package URL of the newer side (older side for `fixed`) |
| `from_version`, `to_version` | Affected package version in each revision; empty for `new` / `fixed` respectively |
| `depth` | `direct` or `transitive` |
| `fix_version` | FOSSA's complete fix version, else its partial fix version |
| `url` | The issue in FOSSA, for the newer revision (older revision for `fixed`) |

In the sample project, revision 1 → 4 with `--summary` gives: vulnerabilities 2 `new`
(`httpcore5` / `httpcore5-h2` 5.2.4), 2 `fixed` (`guava` removed, `scala-library` 2.13.8 →
2.13.10 fixing CVE-2022-36944), 14 `carried_over` (13 `jackson-databind` CVEs and
CVE-2025-48924 on `commons-lang3` 3.12.0 → 3.14.0); licensing 1 `new`
(`unlicensed_dependency` on `akka-actor` 2.7.0).

### Output

| Column | Description |
|---|---|
| `project`, `branch` | Project locator and branch (or `tag:<ref>`) |
| `from_revision`, `to_revision`, `from_date`, `to_date` | The two revisions compared and their `createdAt` |
| `change` | `added`, `removed`, `updated` (version), `license_changed`, `depth_changed` (direct ↔ transitive), `unchanged` (only with `--include-unchanged`), or `baseline` (only with `--baseline`) |
| `name` | Component title as shown in FOSSA |
| `purl` | Package URL derived from the locator (new version; old version for `removed`) |
| `package` | Locator without version, e.g. `mvn+org.apache.commons:commons-lang3` |
| `from_version`, `to_version` | Empty for `added` / `removed` respectively |
| *(CSV only)* | A cell starting with `=`, `+`, `-`, `@`, tab or CR gets a leading `'` so spreadsheet apps don't evaluate it as a formula (e.g. an npm name like `@scope/pkg` shows as `'@scope/pkg`). |
| `from_licenses`, `to_licenses` | `;`-separated SPDX ids; `unknown` when FOSSA has no license data |
| `from_depth`, `to_depth` | `direct` or `transitive`; empty for `added` / `removed` respectively. A component can move between them, e.g. dropped as a direct dependency but still pulled in transitively |

purl mapping: `mvn`→`maven`, `npm`, `pip`→`pypi`, `gem`, `go`→`golang`, `nuget`,
`cargo`, `comp`→`composer`, `pod`→`cocoapods`, `hex`, `pub`, `conda`, `hackage`, `swift`;
`git+github.com/...`→`pkg:github`, other `git` hosts→`pkg:generic` with `vcs_url`.
Other fetchers (e.g. `archive`, `url`, `user`) get an empty purl.

## Tests

`test_revision_compare.py` covers the comparison logic and output rules with the FOSSA API
stubbed out, so it needs no token or network. The tests themselves use only the standard
library, but they import the script, so `requests` must be installed (as for running it):

```bash
cd python/scripts/revision-compare
python3 -m unittest -v test_revision_compare
```

## API findings

Base URL `https://app.fossa.com/api`, header `Authorization: Bearer <token>`.
Locators must be fully URL-encoded (`quote(locator, safe="")`).

| Purpose | Endpoint | Notes |
|---|---|---|
| List projects | `GET /v2/projects?page&count` | Filters: `title`, `labels[]`, `teamId[]`, `lastRevisionWithin` (days) |
| List revisions | `GET /projects/{projectLocator}/revisions` | Returns `{branch: {ref: [rev]}, tag: {ref: [rev]}}`; each revision has `locator`, `createdAt`, `revision_timestamp`, `resolved`, `source`. Max 1000 per ref per request; the script pages with `offset`. |
| Dependencies | `GET /v2/revisions/{revisionLocator}/dependencies?page&count` | Per dependency: `locator`, `title`, `version`, `licenses[]`, `depth`, `isUnknown`, `isIgnored` |
| Issues | `GET /v2/issues?category&scope[type]=project&scope[id]={projectLocator}&scope[revision]={revisionId}&status=active&page&count` | One `category` per request (`vulnerability`, `licensing`, `quality`); returns `{issues: [...]}`. Per issue: `id`, `type`, `source` (`id` = dependency locator, `name`, `version`), `depths` (`direct`, `deep`), `url`; vulnerabilities add `vulnId`, `cve`, `title`, `severity`, `cvss`, `remediation`; licensing adds `license`. Pages until a page has fewer than `count` |
| CycloneDX SBOM | `GET /v2/revisions/{revisionLocator}/attribution/download?format=CYCLONEDX_JSON` | Has `purl`, but see limitations below |

There is **no native endpoint to diff dependencies between two revisions**; the diff is done client-side.

`scope[revision]` on `/v2/issues` takes the **bare revision id** (the part after `$`, e.g.
`2026-12-03T12:07:27Z`), not the revision locator: the full locator returns
`404 "Project revision not found"`. FOSSA's issue compare (`scope[compareTo]`,
`/v2/issues/compare/summaries`) is per package version (see [Issues](#issues)), so issues are
also diffed client-side.

The project's `lastAnalyzed` (from `/v2/projects`) only reflects its **default branch**, so it
can't be used to skip projects: revisions on other branches would be missed.

Notes:

- A revision is identified by its commit SHA (or `fossa analyze --revision`).
  Re-analyzing the same commit **overwrites** that revision; it does not add a new one.
  A `revisionScanId` in an app URL is a scan *of* a revision, not a separate revision.
- Components are matched across revisions by locator without the version
  (`mvn+org.apache.ant:ant$1.10.15` → `mvn+org.apache.ant:ant`). No duplicate keys
  were seen within a single revision.

### Creating test data

Each scan must produce a new revision on the same branch, e.g. from a project checkout:

```bash
# edit a dependency manifest (bump / add / remove), then:
git commit -am "test: change deps" && fossa analyze --branch main
# or, without committing:
fossa analyze --branch main --revision "test-$(date +%s)"
```

Verified against a sample Maven project (a local git repo with no remote, scanned with
`fossa analyze --project revision-compare-sample --branch main`). Without a git remote the
CLI uses a timestamp as the revision, so every scan is a new revision. Revision 2 changed
the baseline as follows, and all change types were detected:

| Change | Component |
|---|---|
| updated | `commons-lang3` 3.12.0 → 3.14.0, `scala-library` 2.13.8 → 2.13.10 (transitive) |
| removed | `guava` 32.1.3-jre and its 6 transitive dependencies |
| added | `httpclient5` 5.3.1, `httpcore5` / `httpcore5-h2` 5.2.4 (transitive) |
| license changed | `akka-actor_2.13` 2.6.20 `Apache-2.0` → 2.7.0 *(no license)* |

Revision 3 (consecutive diff vs revision 2, 5 changes):

| Change | Component |
|---|---|
| updated | `jackson-databind` 2.15.2 → 2.17.2, plus `jackson-core` / `jackson-annotations` (transitive) |
| added | `commons-io` 2.16.1 |
| updated | `slf4j-api` 2.0.9 → 1.7.36 — removed as a direct dependency, but still pulled in transitively by `httpclient5` at an older version, so it is a (down)grade, not a removal |

Revision 4 declares `slf4j-api` 1.7.36 directly (the version `httpclient5` already pulls in),
giving a single `depth_changed` row (transitive → direct, version unchanged). In revision 3 the
same component gets both `updated` and `depth_changed` rows (2.0.9 direct → 1.7.36 transitive).

With `--summary`, revision 1 → 3 gives 19 changes in one diff (the union of both steps,
with intermediate versions collapsed).

### License data caveats

- `licenses[]` is the effective license list (declared + discovered, after corrections).
  `declaredLicenses[]` and `discoveredLicenses[]` are also available.
- FOSSA may have **no license data** for a component version (all license fields empty),
  e.g. `akka-actor_2.13` 2.7.0, which is actually BSL-1.1. The diff reports this as a
  license change to an empty list; treat empty as "unknown", not "unlicensed".

### Component data source

Probed against a sample project (spring-petclinic, one revision):

- **CycloneDX download** returned 188 components, all with `purl`, but **no
  `licenses` and no `version` field**, and only package-manager components
  (non-package dependencies such as `git+...` were missing).
- **`/v2/revisions/{loc}/dependencies`** returned all 222 dependencies with
  `licenses[]`, `depth` and `locator`. `version` is often `null`; the version is
  the part of the locator after `$` (e.g. `mvn+org.webjars.npm:bootstrap$5.3.8`).

Decision: use the dependencies endpoint as the source of truth and derive the
purl from the locator (`mvn+group:artifact$1.0` → `pkg:maven/group/artifact@1.0`).
