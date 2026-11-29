# Architecture and maintenance

## Responsibilities

| Area                    | Responsibility                                                                            |
| ----------------------- | ----------------------------------------------------------------------------------------- |
| `clearprice.web`        | FastAPI routes, token protection, lifecycle, and background scan tasks                    |
| `clearprice.scraping`   | Crawl frontiers, concurrency, retries, robots rules, and Chromium fallback                |
| `clearprice.extraction` | Parse source evidence, preserve qualifiers, and reject ambiguous prices/contacts          |
| `clearprice.directory`  | Stable records, applicability checks, proposals, explicit review/apply, undo, and exports |
| `clearprice.cloud`      | Apify manifests, frozen actor inputs, billing reservations, scheduling, and imports       |
| `clearprice.monitoring` | Observe saved progress and perform bounded recovery                                       |
| `clearprice.storage`    | Transactional center checkpoints and atomic JSON compaction, including Windows lock retries                         |

HTTP handlers coordinate these areas; extraction code does not mutate directory records.
Only explicitly approved proposals can change records. Source observations remain separate
from directory approval, and undo protects newer edits.

## Filesystem boundaries

`clearprice.paths` derives the project root once. Moving a module between subpackages must
not move `data/`, browser binaries, static assets, or exports. Runtime data stays outside
the application package. Keep credentials in the environment or a local ignored `.env`.

`data/enrichment.sqlite3` is authoritative for directory records, proposals, and history.
Dashboard and audit projections are maintained transactionally. Saved scan JSON files
retain findings and resumable crawl frontiers. During a running local scan, a matching
`<scan-id>.checkpoint.sqlite3` sidecar is authoritative for newer checkpoints. Preserve
these sidecars alongside JSON files in backups. Pausing, completing, or reviewing a scan
compacts the current state into its compatible JSON snapshot. Startup, monitoring, and
review revision checks understand both formats.

## Entrypoints

```powershell
.\.venv\Scripts\python.exe -m clearprice
.\.venv\Scripts\python.exe -m clearprice.cloud.cli --help
.\.venv\Scripts\python.exe -m clearprice.cloud.auto_import --help
.\.venv\Scripts\python.exe -m clearprice.cloud.followup --help
.\.venv\Scripts\python.exe -m clearprice.monitoring.scan --help
```

Root Python files are compatibility launchers only. New code should import the package,
not those launchers. Existing `uvicorn app:app` remains supported.

## Verification

Python tests cover extraction, source eligibility, branch matching, billing/recovery,
review/apply/undo, exports, persistence, and the API workflow using isolated databases.
JavaScript tests exercise the real interface functions. Their syntax-tree helper extracts
actual source nodes, so formatting changes cannot silently bypass a test.

Run the README checks after structural changes. Use fixture data for mutating tests;
production scans, approvals, exports, and paid cloud runs are not disposable test data.

## Cleanup policy

Remove only regenerable caches and confirmed stale generated assets. Keep `data/`,
`exports/`, `.venv/`, optional `node_modules/`, and the annotated benchmark fixtures.
Formatting tools, caches, local credentials, and generated outputs are excluded by `.gitignore`.

## Scraping performance

Running scans persist only changed center shards in a SQLite transaction. Finished
centers are merged in batches. Whole-scan JSON is written at rest, and an old sidecar
cannot override a newer JSON snapshot because it records the base file signature.

Chromium uses at most 30 dedicated workers, with one browser per occupied worker and
a new isolated context per page. Idle browsers close after 30 seconds; application
shutdown closes all remaining browsers on their owning threads. Existing resource,
network, redirect, and private-address restrictions apply to every context.

Each parallel scan owns a raw-response cache: 64 MB, 1,024 entries, and a fifteen-minute
TTL. It shares downloads across centers on the same host, retains the original fetch
time, and runs extraction and branch matching separately. Price verification bypasses
the cache and fetches the source again. Failures and oversized responses are not cached.

Ordinary HTML pages get a 20-second first attempt. Transient failures are checkpointed
at the end of the frontier for one fresh 180-second retry, including extensionless downloads.
Recovery has a separate allowance of three failed sources per provider, so reaching the
normal page limit cannot strand a queued retry. Both recovery and price verification
bypass the scan cache. Recovery counters and unresolved sources survive pause/resume;
persistent failures remain explicit in page history and the provider retry summary.
Known document URLs retain their 180-second download and bounded retry policy. Robots
and other direct HTML requests use a 60-second deadline; cms-hpt discovery uses ten
seconds. Crawl delays and supported Retry-After delays still apply. Unread sources and
unprocessed routes remain visible as incomplete coverage.

OCR caches immutable recognition blocks by PDF content hash and page (128 entries,
8 MB maximum), then rebuilds URL-specific evidence and review warnings for each use.
PDFium/OCR execution remains serial to preserve PDFium thread safety and bound model
memory usage. The PDF hash is computed once per crawler download.

Run `python -m benchmarks.scraper_performance --browser --ocr --output report.json`
for reproducible offline checkpoint, repeated website, Chromium, and OCR measurements.
The fixtures check retained findings and fresh verification requests. Their timings do
not predict the speed of an entire live scan.


PDF extraction first honors explicit self-pay columns and separated pricing panels,
then reads aligned section tables under a declared cash/self-pay heading. A declared
first-page heading can apply to later document pages. Exam headings, wrapped scope
conditions, CPT identifiers, estimates, and source page numbers remain in the evidence.
A priced row is never reused as a section heading. Printed PDF contacts preserve page,
route, and content hash; fax labels are excluded and role-specific contacts need review.

Submitted sources are assigned pricing-discovery priority so a provided PDF is considered
before generic service pages. Exhausted frontiers with no readable source pages are
reported as incomplete coverage. A completed worker is not a statement that a blocked
website had no prices. HTTP 403 and robots restrictions remain in the page log.

Cash-pay table columns are recognized independently from regular/insurance columns.
Published contrast abbreviations are normalized in metadata without rewriting source
labels. Promotions retain their qualifier; sedation and coming-soon offers retain review
issues rather than becoming ordinary full-exam prices.


Browser resource forwarding uses asynchronous HTTP requests with at most eight active
requests per rendered page. Each browser worker owns its Playwright event loop, browser,
and contexts; no Playwright objects cross threads. Pages retain fresh isolated contexts
and HTTP clients. All redirect/DNS checks, blocked methods/frames/resources, request and
byte budgets, the 40-second resource window, and existing rendering waits still apply.
Queued requests are awaited within that window before the DOM is captured. Context
closure cancels and drains remaining network handlers before the HTTP client closes.

Use the real-site benchmark's per-provider fetch/render times and extraction/OCR phase
counters to distinguish elapsed time from aggregated work across concurrent providers.
Compare the same code settings and source checks in sequential ABBA runs. Keep profiling
or exploratory runs outside the final timing cohort when other tests overlap them.

HTML price cards retain their page heading and declarations within their own semantic
section. Content headers inside main/section/article are retained; navigation headers
are excluded. Cash Pricing is recognized alongside cash price and self-pay headings.
Numbered self-pay package declarations apply only to cards within their section.
Explicit insurance columns, negations, and ambiguous-amount warnings remain in force.
PDF line fallback retains the explicit page/document self-pay heading, while an explicit
insurance/payer/gross-charge heading on the current page takes precedence.

Visible addresses may join two directly adjacent paragraphs only when the first is a
numbered street with a recognized suffix and the second contains city, state and ZIP.
Joining does not cross containers, headings, or intervening phone/contact lines. Branch
matching and contact review rules still apply to the resulting source-backed address.

Unavailable robots rules set explicit blocked/unavailable provider coverage, with the
failed stage, URL, status/error and suggested provider-approved access/export next step.
Security challenges are not bypassed or retried as ordinary transient transport errors.

Provider document import implementation lives in clearprice/imports: formats.py reads
bounded literal PDF/CSV/JSON/XLSX evidence, service.py validates provider/record identity,
builds provenance and review-only candidates, and routes.py handles bounded token-
protected uploads, templates, retention and integrity-checked attachment downloads.
The web shell registers the router; the existing crawl pipeline is unchanged. Import
extraction runs in a thread under one import lock, so document parsing does not block
the API event loop. Files use fixed server-owned names under data/provider-documents;
input file names never become filesystem paths. Source JSON snapshots survive restart.
Manual import approval uses the existing manual_override review path and audit trail;
regular source verification and bulk-approval protections remain unchanged.
