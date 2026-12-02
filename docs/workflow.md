# Clearprice

Local US self-pay imaging scraper at `D:\HospitalPriceScraper`. Separate from the original scraper.

## Run

Requires Python 3.11+. Run `setup.bat` once, then `run.bat`. Open http://127.0.0.1:8765. Keep the local server running during scans.

## Workflow

1. Import the directory CSV. Existing records and edits are preserved; imports add new stable IDs.
2. Select directory records across all filtered pages, upload Excel templates, or enter official website URLs. Local scans support up to 20,000 providers across all inputs, including up to 10 Excel files of 2 MB each. Separate provider rows can share a website. Use each directory record ID only once.
3. Start a scan. Four centers run together by default; concurrency is adjustable, with one center per website, up to 30 browser renderers and two PDF text processors. Native OCR remains serialized. Local scans prioritize prices, imaging services and branch contacts, with up to 32 new page attempts per center. Supporting navigation is limited to depth three; explicit pricing/contact routes remain eligible deeper, subject to any user depth limit. Unrelated reports and pages are skipped. Deferred relevant routes and incomplete coverage remain recorded for follow-up. Pause saves each active center after its current page; Resume restores all worker checkpoints without restarting completed centers. Active time excludes pauses.
4. Review Old/New values and Source & route. Check facility, exam, contrast, dates and fees. Equivalent findings share sources and review controls; distinct branches and offers stay separate.
5. Approve, then Apply to save. Approve evidence reviews raw findings only. Approve replacement explicitly permits a conflicting field change; stale values remain blocked.
6. Export Excel or CSV. Undo applied changes in Change history, newest first.

Select all updates covers the current filters across pages. Approve selected excludes conflicts and possible duplicate locations. Reject selected covers pending/approved selections. Apply processes up to 200 approved updates. Rejecting applied evidence requires Undo first.

Excel uses plain headers, yellow old/new highlights and grouped center details. Long entries use continuation rows. Directory values reflect applied changes; Updates includes review states. CSV retains all fields and provenance. Exports never modify the original CSV.

## Scan completion

Pricing routes run first, followed by contact/location, about, service pages and other routes. The homepage is also checked for pricing links. Discovered pricing routes continue even after the first usable price is found. Prices must pass the source recheck. Email is optional.

After pricing routes are checked, a center stops when price, phone and address are found. If contacts remain missing, check up to 10 non-pricing contact/about pages after finding a usable price, then move on. Without a usable price, continue through other routes up to the scan limits. Findings still require review.

## Extraction and limits

- Static HTML and local Chromium rendering; text and scanned PDFs; supported CMS discounted-cash CSV/JSON. Downloads up to 100 MB.
- Published prices, contacts, addresses and location leads, with source URLs and discovery routes.
- Price pages are fetched twice to check consistency. This does not guarantee facility applicability or final fees.
- Scanned/image-bearing PDF pages use offline OCR. OCR prices remain review-only until visually verified; a repeated PDF download does not validate OCR digits. PDF pages are no longer truncated at 150.
- JavaScript fallback waits for page loading and performs limited scrolling. It does not log in, solve CAPTCHAs, click forms or drive interactive pricing estimators. Archives remain unsupported.
- Browser resources: 20 MB each, 100 MB total, 200 requests per page; failures are reported as partial coverage.
- New scans have no page-count or queued-route cap. Older saved scans retain their original limits.
- External pricing hosts require separate scans. Robots rules and crawl delays are respected; transient failures retry twice (optional CMS discovery files are attempted once).
- Missing evidence means unknown. Contacts need branch verification; new locations remain pending. Review-only or ambiguous findings cannot silently update the directory.

## Storage and recovery

- `data/directory.json`: original import snapshot.
- `data/enrichment.sqlite3`: working records, proposals and audit history.
- `data/<scan-id>.json`: findings, coverage and checkpoints.

Back up the database and scan files together. Restarted scans with checkpoints become paused; resume manually, or use `-m clearprice.monitoring.scan <scan-id>` for bounded crash recovery. The monitor respects manual pause/stop and writes local progress, source failures and a completion report under `data/monitoring/<scan-id>/`. Older scans without checkpoints require a new scan. Rescan to use extractor improvements; saved findings are not retroactively re-extracted.

## Checks

```powershell
.venv\Scripts\python.exe -m pytest -q
node --check static/app.js
node --test tests/*.test.cjs
```

Dependencies: `requirements-lock.txt`. Manual benchmark tools are in `benchmarks/`; captured sources and generated reports remain local. Benchmark samples do not establish accuracy across all providers.

## Optional Apify integration

See [Apify integration](apify.md) for configuration, the 10-URL pilot, billing limits and recovery. Cloud fetching is opt-in; existing local crawling remains available.
