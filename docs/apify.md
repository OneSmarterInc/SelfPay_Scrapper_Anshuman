# Optional Apify website fetching

Apify fetches submitted public URLs remotely. The local portal stores evidence, preserves source-record mappings, and handles review and exports. This integration does not replace the existing crawler or automatically change directory values.

## Selected actor and billing

Selected actor: **apify/web-scraper**, ID `moJRLRc85AitArpNN`. Checked November 25, 2026, build **3.0.28**. Its current `startUrls` schema has no `maxItems` restriction. Clearprice uses **up to 100 URLs per bulk batch** as an application limit, not an advertised actor maximum.

- [Official Web Scraper](https://apify.com/apify/web-scraper) uses platform-usage billing, not the previous actor's per-result prices.
- [Input schema](https://apify.com/apify/web-scraper/input-schema); public build metadata: `GET https://api.apify.com/v2/acts/moJRLRc85AitArpNN/builds/default`.
- Actual run cost comes from authenticated `usageTotalUsd`. The previous $5.97–$8 estimates do not apply; verify this actor's pilot cost against your account billing.

The 1,994 distinct primary URLs map back to all 5,390 source records. The new plan contains **21 batches: 10 pilot URLs, nineteen batches of 100, and a final batch of 84**. The pilot URLs are not repeated in bulk. Do not run the overlapping 5,390-entry and 6,836-link sets too.

The prepared input includes a fixed JavaScript page function that captures rendered HTML, visible text, source URL, timestamp and links. Production mode, four page workers, a single retry, robots.txt checking and run-specific page/result limits are explicit. The actor requires Apify Proxy. Its page function fetches one submitted page; website discovery is coordinated locally as described below. This is browser DOM extraction, not an AI-generated page summary.

Previous actor jobs remain in the ledger for auditing and recovery; the portal lists the selected actor's plans only. Existing run IDs and charges are never reset when changing actors.

## Setup and prepare (no paid calls)

In the portal, open **New scan → Scan type → Apify scan**, paste the token and choose **Connect token**. This validates the account without starting a run. The token stays in server memory until restart; it is not written to disk or browser storage. Choose a prepared URL set, check its paid-pilot consent box, then click **Start 10-URL pilot**. Progress and spending refresh every five seconds. When finished, choose **Import results for review**. Bulk execution still requires the separate quality/billing review below. Choose **Normal scan** for the local directory, Excel and website scan form. Switching types does not start a scan. Scan history and results identify the scan type; submitted Apify jobs also appear in Running scans/history before import.

Use PowerShell in the project folder. Copy `.env.example` to `.env` only if `.env` does not already exist, then edit it locally. Set `APIFY_API_TOKEN`; never put it in frontend code, URLs, screenshots, Git, or chat. Existing server environment variables override `.env`. No new dependency installation is needed beyond the normal project setup.

```powershell
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
notepad .env
.\.venv\Scripts\python.exe -m clearprice.cloud.cli inspect
.\.venv\Scripts\python.exe -m clearprice.cloud.cli prepare --csv "C:\Users\Anshuman\Downloads\US_Self_Pay_Imaging_Directory (2) (1).csv" --starts "D:\Scraper\outputs\imaging_urls\centers_5390_start_urls.json" --mapping "D:\Scraper\outputs\imaging_urls\primary_url_to_record_numbers.json" --campaign "2026-11"
```

Preparation validates every one-based source-record ordinal against the ordered URL file and CSV. It saves `manifest.json`, `pilot-input.json`, and `schema-pricing.json` under `data/apify/<job-id>/`. CSV contents are parsed as data, never executed. Repeating preparation for the same manifest returns the same job and preserves its progress. Do not change the campaign just to retry a job: that creates a separate plan.

## Pilot: approval required before this command

Replace `JOB_ID` with the preparation output. This command submits **only the first ten unique URLs**, with a default $0.10 run charge cap:

```powershell
.\.venv\Scripts\python.exe -m clearprice.cloud.cli run --job JOB_ID --phase pilot --approve-paid
.\.venv\Scripts\python.exe -m clearprice.cloud.cli status --job JOB_ID
```

Logs show batch states, run IDs, reported charges, and reserved exposure. Full raw dataset items and download offsets are kept in `data/apify/jobs.sqlite3`. Status is also available at `GET /api/apify/jobs` after starting the updated server. Token values are never returned.

### Import pilot output into the running portal

```powershell
$session = Invoke-RestMethod http://127.0.0.1:8765/api/session
$result = Invoke-RestMethod -Method Post -Uri "http://127.0.0.1:8765/api/apify/jobs/JOB_ID/import" -Headers @{ 'x-app-token' = $session.token }
$result
```

Open Scan history and the returned scan ID. The same local evidence, review and export flow is used. For an offline portal, `python -m clearprice.cloud.cli import --job JOB_ID` saves the scan for the next server start. Repeat imports preserve evidence review decisions and do not apply changes.

Check all ten submitted pages against the original websites: successful URL coverage, genuine self-pay prices, facility identity, phone/address accuracy, and actual Apify console billing. A successful run does not prove complete extraction. This plan fetches only supplied URLs; primary homepages alone do not guarantee discovery of deeper pricing pages. Missing or unmatched items are reported, not interpreted as “no published price.” Prices remain unverified evidence until checked through the existing local source-verification workflow. Shared-URL contacts are blocked from automatic proposals to avoid copying one branch's details to every center. Use the local crawler on the relevant pricing/contact routes when deeper discovery or independent verification is needed.

## Bulk: separate approval after reviewing the pilot

The portal supports bulk execution: set **Batches at a time** (default 5), save it, and choose **Check account capacity**. This reads your authenticated account's current run slots and available cloud RAM without starting a run. Check both the pilot quality/billing and paid-bulk confirmations, then select **Start / resume bulk**. It launches at most the saved concurrency, reduced by available account slots, RAM and budget reservations. The 10-URL pilot still runs as a single batch.

Five batches of 100 mean up to 500 submitted URLs assigned to runs, not 500 unique centers or simultaneous browser tabs. With four page workers and 2 GB per run, five runs target up to 20 simultaneous page loads and 10 GB of Apify cloud RAM. Available workers are automatically scaled within each run. Other account activity can reduce capacity; the portal checks again before scheduling.

Changing concurrency during a run affects subsequent scheduling. Reducing five to two allows the five active runs to finish, then schedules within two slots. Increasing it can fill extra slots on the next scheduler cycle. **Pause after current batches** stops new submissions while continuing to poll and download active runs. Once they finish, resume the same job without resubmitting completed batches. Active run links, progress, reported spend and reservations are shown on New scan.

**Website discovery mode:** enable it on an idle job with `python -m clearprice.cloud.cli enable-discovery --job JOB_ID`. This is a local change with no paid calls. It preserves existing runs, outputs, record mappings and costs, resets pilot approval, and requires a new discovery pilot before bulk. The first ten seed URLs can require multiple paid page batches; $0.10 is a per-run cap, not the whole discovery pilot cost.

The durable local queue follows internal links, website roots, robots/sitemaps and transparency files. It uses the existing pricing → contact → about → relevant → other route ordering with no configured depth or website page cap. Apify renders HTML; PDF text, scanned-PDF OCR and supported price files are processed on this PC using the existing 100 MB download limit and public-address checks. Keep the portal/PC running for scheduling and document processing.

Early stopping requires conservative self-pay evidence repeated in independent fetches. Known pricing routes finish first. Email is optional; price + phone + address permits stopping, and verified pricing with exhausted/bounded contact follow-up also permits moving on. Shared network records and OCR/ambiguous prices do not trigger early stopping. External-domain links are retained for follow-up instead of assigning them to a center automatically. Evidence remains unapproved.

Queues, routes and processed item IDs persist in the ledger. Newly discovered routes are appended as batches; old paid inputs are not rewritten. Old DOM-only PDFs are processed locally; legacy inputs absent from a finished dataset can enter the new discovery queue once. New failed runs retain gaps rather than being blindly resubmitted. A timeout, access block or budget stop is not reported as full website coverage. Existing 21 batches describe the initial URL set only: recursive discovery adds batches and changes costs. No finite budget guarantees every website page can be fetched.

Only after the operator has checked both quality and billing:

```powershell
.\.venv\Scripts\python.exe -m clearprice.cloud.cli approve-pilot --job JOB_ID --confirm-quality --confirm-billing
.\.venv\Scripts\python.exe -m clearprice.cloud.cli run --job JOB_ID --phase bulk --approve-paid
```

The completed pilot is not submitted again. Import the accumulated results using the endpoint above once the runner stops. Imports are refused while a scheduler holds the ledger lock, avoiding concurrent changes.

## Budget, concurrency and recovery

Defaults: five concurrent runs, $30 total budget, $3 reserve, $0.10 maximum charge per run, 2048 MB per remote run, ten-minute timeout. Concurrency is configurable from 1–32 in the portal and further reduced to the account's available job/memory slots. Other settings are captured at preparation; changing `.env` does not silently change an existing plan.

Before each POST, a transaction reserves the full run cap and checks reported spend plus outstanding reservations plus the safety reserve against the budget. The cap is also sent to Apify as `maxTotalChargeUsd`. Terminal runs with unavailable billing retain their reservation. The $30 ledger covers all jobs in this local database; other Apify projects or manual console runs are outside it. Do not delete the ledger to reset spending. Check account billing independently and keep the reserve for delayed adjustments/rounding. Reported costs can lag; they are not a final invoice.

Ctrl+C stops the local scheduler, **not already-started cloud runs**. Their charge caps remain reserved. Resume with the same job ID and phase. To retrieve results without any new paid submissions:

```powershell
.\.venv\Scripts\python.exe -m clearprice.cloud.cli watch --job JOB_ID --phase bulk
```

Safe GET requests retry with backoff. Explicit rate-limit rejections back off before retrying submission. Timeouts, server errors or interrupted submissions become `submission_unknown`; they are never blindly retried. All new scheduling stops until reconciled, while known runs continue polling. Find the exact run in the Apify console, then attach it:

```powershell
.\.venv\Scripts\python.exe -m clearprice.cloud.cli attach --job JOB_ID --batch BATCH_ID --run-id RUN_ID
```

Attachment verifies actor, prepared build, submission time and exact input before recording the existing run ID. It sends no paid POST. If no run can be found, keep that batch blocked and investigate rather than assuming a retry is free. Failed cloud runs preserve partial output and are not automatically charged for a second attempt. Completed datasets resume from their saved offsets after download failures.

## Tests

`python -m pytest tests/test_apify.py -q` uses mocked Apify responses and temporary databases. It makes no paid requests. The real pilot is deliberately excluded from automated tests.
