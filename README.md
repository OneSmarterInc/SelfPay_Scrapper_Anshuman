# Clearprice

A local Windows application for researching published US self-pay imaging prices,
reviewing source evidence, and maintaining an imaging-provider directory.
Python/FastAPI serves the application; SQLite stores records and review history.
Cloud fetching through Apify is optional and requires explicit paid-run consent.

## Start the application

Requires Python 3.11 or newer. Run `setup.bat` once, then double-click `run.bat`.
Open [Clearprice](http://127.0.0.1:8765/) and keep the server running during scans.

```powershell
.\.venv\Scripts\python.exe -m clearprice
```

Existing `uvicorn app:app`, `apify_cli.py`, `scan_monitor.py`, `apify_auto_import.py`,
and `apify_followup.py` launch commands remain available through small compatibility launchers.

## Project layout

```text
clearprice/      Python application
  web.py          FastAPI routes, local session protection, and scan lifecycle
  scraping/      Crawl scheduling, public-site fetching, and browser rendering
  extraction/    HTML, PDF/OCR, imaging prices, and contact extraction
  directory/     Provider records, matching, proposals, review, and exports
  imports/       Provider-approved document and workbook imports
  cloud/         Optional Apify planning, billing, scheduling, and imports
  monitoring/    Local scan monitoring and bounded recovery
  storage/       Resumable checkpoints and atomic snapshots
  paths.py       Shared workspace paths
static/          Browser interface
tests/           Python and JavaScript tests
benchmarks/      Benchmark tools and expected results
docs/            Workflow, cloud integration, and architecture guides
examples/        Sample directory import template
```

The app creates `data/` for local records, scans, and browser files. Generated
exports go in `exports/`. Git ignores both directories and local benchmark captures.

## Development checks

Install optional development tools when changing the code:

```powershell
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
npm ci
.\.venv\Scripts\python.exe -m pytest
npm test
.\.venv\Scripts\python.exe -m ruff check .
.\.venv\Scripts\python.exe -m ruff format --check .
npm run format:check
```

Python formatting and import rules live in `pyproject.toml`; frontend formatting
lives in `.prettierrc.json`. Runtime dependencies remain pinned in
`requirements-lock.txt`. Node packages are development tools, not application dependencies.

## Data and documentation

- [Workflow and extraction limits](docs/workflow.md)
- [Apify integration](docs/apify.md)
- [Architecture and maintenance](docs/architecture.md)
- [Benchmark fixtures](benchmarks/README.md)

Back up the complete `data/` directory while the server is stopped. It contains
the working database, original import snapshot, saved scans, and recovery checkpoints.
Generated caches can be recreated; saved scans, exports, and database files are user data.
Prices and facility applicability still require source review before changes are applied.

### Provider-approved document imports

Open New scan, choose Provider import, then select IHS, Inview or First Look. Supply
an official provider source URL, publication/export date, covered branch/network and
approval reference. Authorization is user-attested, not independently authenticated.
Choose one file and confirm authorized use. Changing the provider or file clears that
confirmation. Files are processed locally without contacting or bypassing blocked sites.

Text PDFs support 1–25 pages. CSV, JSON and Excel (.xlsx) exports use the downloadable
Evidence templates, with up to 2,000 rows. The file limit is 10 MB. Image/scanned PDFs
need a text PDF or structured export. Workbook formulas, macros, external links,
invalid amounts/currencies and unknown fields are rejected rather than guessed.

For price rows use kind=price, service, numeric amount, explicit currency and price_type
(cash, self-pay, insurance, gross, unspecified). Optional qualifier, CPT and scope preserve
exam details. Contact rows use kind=phone/email/address/fax, value and optional scope.
Fax is retained in the original source but excluded from call numbers. Records can be
linked only to directory IDs whose official domain matches the selected provider.

Findings retain original file hash, date, approval reference, scope, PDF page/export row
and a download of the original file. Imported evidence is not a repeated website match.
Valid linked candidates enter Needs review; inspect Source & route, download the original,
then explicitly confirm and Approve imported source. Apply is a separate action; Change
history supports Undo. Ambiguous/noncash findings remain evidence-only. Price updates
are additional scoped price evidence, not automatic generic MRI/CT field replacements.
Excel findings exports include contact and import-provenance sheets. Exact duplicate
uploads preserve existing reviews; reupload can restore a missing/corrupt retained file.

### Focused pricing and contact scans

Local scans prioritize pricing, imaging services and branch contacts. Community-health
assessments, annual reports, staff biographies and unrelated news are excluded. Referral
forms and pricing documents linked from pricing/contact pages remain eligible, including
opaque download URLs. Explicit pricing/contact routes can exceed the default navigation
depth; an explicit user depth limit is still respected.

Each center gets up to 32 new page attempts in the focused pass. Contact routes receive
reserved opportunities so a long pricing menu cannot starve contact discovery. Relevant
unvisited routes are retained in `focused_deferred_routes`; limited coverage is marked
incomplete rather than interpreted as evidence that prices or contact details do not exist.
On older checkpoints this budget counts only new focused requests, preserving all earlier
visited URLs, findings and review decisions. Completed centers are not restarted.

PDF text extraction still covers the full document. OCR is limited to four candidate pages
per relevant PDF; text prices after that limit are retained, and unprocessed image content
is marked partial. Two independent PDF text tasks may overlap while native OCR remains
serialized by its process lock. Shared-response reuse is bounded to 64 MB / 15 minutes;
price confirmation requests always bypass that cache and fetch the source again.
