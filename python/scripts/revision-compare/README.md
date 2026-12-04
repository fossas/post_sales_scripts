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
At least one output is required: `--csv`, `--issues-csv`, `--html` and/or `--markdown` (there is no default).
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
```

| Option | Description |
|---|---|
| `--version` | Print the script version and exit. |
| `--start` / `--end` | Date range on revision `createdAt`, as `YYYY-MM-DD` (UTC, `--end` inclusive) or ISO 8601. Both optional. |
| `--project` | Project locator, e.g. `custom+<orgId>/my-project`. Repeatable. |
| `--title` | Projects whose title contains this text. |
| `--all-projects` | All projects in the organization. |
| `--branch` | Only these branches. Repeatable. Default: all branches. |
| `--include-tags` | Also compare revisions on tags (branches only by default). |
| `--summary` | One diff per branch: the state at `--start` (last revision before it, else the first in range) vs the last revision in range. Intermediate churn is collapsed. Alias: `--boundary`. |
| `--no-baseline` | Don't use the last revision *before* `--start` as the baseline. |
| `--include-unchanged` | Also write a row with `change=unchanged` for components present and unchanged in both revisions, giving the full component list. With `--issues`, the same applies to issues. |
| `--issues` | Also compare the active FOSSA issues of the same revisions (see [Issues](#issues)). Adds issue sections to the HTML and Markdown reports and issue counts to the console. |
| `--csv` | Write the changes as CSV (see [Output](#output)). |
| `--issues-csv` | Write the issue changes as CSV (see [Issues](#issues)). Implies `--issues`. |
| `--html` | Also write a self-contained HTML report (see [Reports](#reports)). |
| `--markdown` | Also write a Markdown report (see [Reports](#reports)). |
| `--json-dir` | Also save the raw dependency list of each revision the run fetched and compared, as JSON (one file per revision, named after its locator plus a short hash). Revisions that were not compared get no snapshot, e.g. intermediate revisions with `--summary`. |

### Reports

Alongside the CSV, the script can write human-readable reports:

```bash
python3 revision_compare.py --start 2026-12-01 --all-projects \
  --html report.html --markdown report.md
```

- Both reports show the project's FOSSA title at the top (or the first five titles when a run
  covers several projects), and use titles in their project headings, each linked to the project's page in FOSSA. If a title can't be
  looked up, the project locator is shown instead. With `--project`, that is one extra
  `/v2/projects` request per project, made only when `--html` or `--markdown` is requested.
- **HTML**: a single self-contained file (no external assets) with totals per change type,
  a *License changes* section, and per project/branch a revision timeline plus one
  collapsible, sortable table per comparison. Filter by project, change type, or search by
  component/purl. Supports light and dark mode. For a PDF, open it in a browser and
  *Print → Save as PDF* (all sections are expanded for printing).
- **Markdown**: the same summary, license changes and per-comparison tables, suitable for
  pasting into a PR, Jira or Confluence. `unchanged` rows are counted but not listed.

With `--issues`, both reports also get issue totals, a *New issues* table (all new issues,
most severe first) and, per comparison, an *Issues* table above the component table, with
each issue linked to FOSSA. In the HTML report the search also matches issues (CVE, package);
the change-type filter applies to components only.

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

Unresolved revisions (still being analyzed) are left out and the chain bridges them: with
revisions A, B (unresolved), C the comparison is A → C. Each one is listed in a warning and in
the reports' *Not compared* section. The same applies to the baseline: if the last revision
before `--start` is unresolved, the newest resolved revision before it becomes the baseline,
and a *Not compared* entry says which one was used.

The dependencies endpoint has been seen to transiently return an **empty list** for a
resolved revision, which would show up as every component removed and then re-added.
A list shorter than the advertised total is retried (3 attempts); if it stays incomplete, the
comparisons with that revision are **skipped** rather than reported with phantom changes,
and listed under *Not compared*. An empty list is retried the same way, then accepted as a
genuinely empty revision. If one project or comparison fails (network error, API error), it is skipped
the same way and the results gathered so far are still written. If failures leave nothing
to compare, no output is written (existing reports and `--json-dir` snapshots are kept) and
the script exits 1.

A package installed in several versions at once (e.g. npm resolving it through different
dependency paths) is compared version by version: versions that appear or disappear are
`added` / `removed` rows, rather than one `updated` row.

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
comparison, the issue CSV is not written (an existing one is kept) and the script exits 1.
An authentication failure (401, or a push-only token) is different: it stops the whole run
before anything is written.

A package with an issue in several versions at once is matched version by version: versions
on both sides are `unchanged`, the remaining old and new versions are paired in version order
as `carried_over`, and any left over are `fixed` / `new`.

Issue CSV (`--issues-csv`, same formula escaping as the component CSV):

| Column | Description |
|---|---|
| `project`, `branch`, `from_revision`, `to_revision`, `from_date`, `to_date` | As in the component CSV |
| `category` | `vulnerability`, `licensing` or `quality` |
| `change` | `new`, `fixed`, `carried_over`, or `unchanged` (only with `--include-unchanged`) |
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
| `change` | `added`, `removed`, `updated` (version), `license_changed`, `depth_changed` (direct ↔ transitive), or `unchanged` (only with `--include-unchanged`) |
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
