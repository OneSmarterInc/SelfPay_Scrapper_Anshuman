import asyncio

import pytest
from test_apify import setup
from test_apify_official import snapshot

import clearprice.cloud.discovery as discovery


def prepared(tmp_path):
    ledger, old, cfg, _ = setup(tmp_path, 1)
    key = ledger.prepare(ledger.job(old)["manifest"], snapshot(), cfg)
    batch = ledger.list_batches(key)[0]
    ledger.update_batch(
        batch["id"],
        state="downloaded",
        download_complete=True,
        actual=1,
        settled=1,
        run_id="seed-run",
        item_count=1,
    )
    ledger.store_items(
        batch,
        [
            {
                "requestedUrl": "https://example.com/0",
                "url": "https://example.com/0",
                "html": '<a href="/pricing">Cash pricing</a><a href="/contact">Contact</a>',
                "content": "Pricing and contact",
                "links": [],
            }
        ],
    )
    discovery.enable(ledger, key)
    return ledger, key


def center():
    return dict(
        seed="https://example.com/",
        records=[{"record_id": "D-1", "name": "Test"}],
        queue={},
        visited=[],
        routes={},
        external=[],
        errors={},
        found=dict(price=False, phone=False, address=False, email=False),
        price_proofs={},
        contact_pages=0,
        stop_reason="",
    )


def test_durable_queue_priority_and_no_duplicate_schedule(tmp_path):
    ledger, key = prepared(tmp_path)
    assert discovery.advance(ledger, key, "pilot", allow_schedule=False)
    c = ledger.job(key)["crawl_state"]["centers"]["https://example.com/0"]
    assert c["queue"]["https://example.com/pricing"]["priority"] == 0
    assert c["queue"]["https://example.com/contact"]["priority"] == 1
    discovery.advance(
        ledger,
        key,
        "pilot",
        reader=lambda u, s: {"requestedUrl": u, "content": "Discovery document", "links": []},
    )
    rows = ledger.list_batches(key)
    assert len(rows) > 1
    assert rows[-1]["crawl_phase"] == "pilot"
    saved = [b["id"] for b in rows if b["state"] == "pending"]
    discovery.advance(
        ledger, key, "pilot", reader=lambda *a: pytest.fail("Should wait for in-flight route")
    )
    assert [b["id"] for b in ledger.list_batches(key) if b["state"] == "pending"] == saved
    assert not ledger.job(key)["pilot_approved"]


def test_only_matching_confirmed_prices_allow_early_stop(monkeypatch):
    c = center()
    price = {
        "service": "MRI without contrast",
        "amount": "399",
        "currency": "USD",
        "price_type": "self-pay / cash",
        "extraction_issues": [],
    }
    monkeypatch.setattr(discovery, "extract_html", lambda *a: [dict(price)])
    monkeypatch.setattr(discovery, "enrich", lambda row: row)
    monkeypatch.setattr(
        discovery,
        "extract_contacts",
        lambda *a: (
            [
                {"field": "Current supported call number", "value": "775-555-1234"},
                {"field": "Current supported address", "value": "100 Main Street"},
            ],
            [],
        ),
    )
    entry = {"url": c["seed"]}
    item = {"url": c["seed"], "html": "<p>Cash MRI $399</p>", "content": "Cash MRI $399"}
    discovery.process_item(c, entry, item, "run-1")
    assert not c["found"]["price"] and any(v["verify"] for v in c["queue"].values())
    discovery.process_item(c, entry, item, "run-1")
    assert not c["found"]["price"], "Same run cannot verify itself"
    discovery.process_item(c, dict(entry, verify=True), item, "run-2")
    assert c["found"]["price"] and not c["found"]["email"]
    coverage = {"found": c["found"], "complete": True}
    assert (
        discovery.early_stop_reason(coverage, [(4, 0, "https://example.com/news")], 0)
        == "Required details found"
    )
    assert not discovery.early_stop_reason(coverage, [(0, 0, "https://example.com/pricing")], 0)
    price["amount"] = "500"
    other = center()
    discovery.process_item(other, entry, item, "run-1")
    price["amount"] = "700"
    discovery.process_item(other, entry, item, "run-2")
    assert not other["found"]["price"]


def test_no_price_never_stops_for_contacts_or_email():
    c = center()
    c["found"].update(phone=True, address=True, email=True)
    assert not discovery.early_stop_reason(
        {"found": c["found"], "complete": False}, [(4, 0, "https://example.com/deep/page")], 100
    )
    c["found"]["price"] = True
    c["found"]["address"] = False
    assert discovery.early_stop_reason(
        {"found": c["found"], "complete": False}, [(4, 0, "https://example.com/blog")], 10
    )


def test_shared_records_and_ambiguous_prices_do_not_stop(monkeypatch):
    c = center()
    c["records"].append({"record_id": "D-2", "name": "Other branch"})
    monkeypatch.setattr(
        discovery,
        "extract_html",
        lambda *a: [
            {
                "price_type": "self-pay / cash",
                "currency": "USD",
                "amount": "399",
                "extraction_issues": [],
            }
        ],
    )
    monkeypatch.setattr(discovery, "enrich", lambda row: row)
    monkeypatch.setattr(discovery, "extract_contacts", lambda *a: ([], []))
    for proof in ("one", "two"):
        discovery.process_item(
            c, {"url": c["seed"]}, {"url": c["seed"], "html": "text", "content": "MRI $399"}, proof
        )
    assert not c["found"]["price"]


def test_deep_routes_and_external_scope():
    c = center()
    url = c["seed"] + "a/" * 40 + "pricing"
    discovery.enqueue(c, url, c["seed"], "Pricing")
    assert url in c["queue"], "No depth cap"
    discovery.enqueue(c, "https://other.example/prices", c["seed"], "Prices")
    assert len(c["queue"]) == 1 and c["external"] == ["https://other.example/prices"]
    discovery.enqueue(c, url + "#section", c["seed"], "Pricing")
    assert len(c["queue"]) == 1


def test_missing_document_retained_as_error_and_mapping(tmp_path):
    ledger, key = prepared(tmp_path)
    discovery.advance(ledger, key, "pilot", allow_schedule=False)
    job = ledger.job(key)
    c = job["crawl_state"]["centers"]["https://example.com/0"]
    c["queue"] = {}
    discovery.enqueue(c, "https://example.com/pricing.pdf", c["seed"], "Pricing PDF")
    ledger.update_job(key, crawl_state=job["crawl_state"])

    def failure(*a):
        raise ValueError("blocked")

    discovery.advance(ledger, key, "pilot", reader=failure)
    batch = ledger.list_batches(key)[-1]
    assert batch["kind"] == "local" and batch["actual"] == 0
    assert batch["entries"][0]["records"] == c["records"]
    discovery.advance(ledger, key, "pilot", allow_schedule=False)
    assert (
        "https://example.com/pricing.pdf"
        in ledger.job(key)["crawl_state"]["centers"][c["seed"]]["errors"]
    )


def test_pdf_ocr_uses_existing_local_extractor(monkeypatch):
    import pypdf

    import clearprice.extraction.ocr as pdf_ocr
    import clearprice.extraction.pdf as pdf_prices

    class Page:
        images = [1]

        def extract_text(self):
            return ""

    class Reader:
        def __init__(self, *a):
            self.pages = [Page()]

    monkeypatch.setattr(pypdf, "PdfReader", Reader)
    monkeypatch.setattr(pdf_prices, "extract_pdf_page", lambda *a: ([], 0))
    ocr_calls = []
    monkeypatch.setattr(
        pdf_ocr,
        "ocr_page",
        lambda *a: (
            ocr_calls.append(a[1]) or [{"amount": "399", "extraction_issues": ["OCR verify"]}],
            120,
        ),
    )

    async def fetch(*args):
        url = args[1]
        return (
            url,
            "text/plain" if url.endswith("robots.txt") else "application/pdf",
            b"User-agent: *\nAllow: /" if url.endswith("robots.txt") else b"%PDFmock",
        )

    monkeypatch.setattr(discovery, "fetch", fetch)
    item = asyncio.run(
        discovery.read_document("https://example.com/prices.pdf", "https://example.com/")
    )
    assert ocr_calls == [1] and item["local_prices"][0]["amount"] == "399"
    assert item["local_prices"][0]["extraction_issues"] == ["OCR verify"]


def test_enable_refuses_to_change_inflight_job(tmp_path):
    ledger, key, _, _ = setup(tmp_path)
    ledger.update_batch(ledger.list_batches(key)[0]["id"], state="running", run_id="keep")
    with pytest.raises(ValueError, match="active"):
        discovery.enable(ledger, key)
    assert ledger.list_batches(key)[0]["run_id"] == "keep"


def test_runner_follows_deep_links_and_finishes_pilot_without_bulk(tmp_path, monkeypatch):
    from clearprice.cloud.plan import ACTOR_ID
    from clearprice.cloud.runner import Runner

    ledger, key = prepared(tmp_path)

    async def document(url, seed):
        return {"requestedUrl": url, "content": "Discovery file", "links": []}

    monkeypatch.setattr(discovery, "read_document", document)

    class Cloud:
        def __init__(self):
            self.runs = {}
            self.urls = []

        def slots(self, cfg):
            return 5

        def start(self, urls, snapshot, cfg):
            run = "wave" + str(len(self.runs))
            self.runs[run] = urls
            self.urls.extend(urls)
            return {"id": run, "status": "RUNNING"}

        def data(self, path):
            identity = path.split("/")[-1]
            if path.startswith("/actor-runs/"):
                return {
                    "actId": ACTOR_ID,
                    "status": "SUCCEEDED",
                    "defaultDatasetId": identity,
                    "usageTotalUsd": 0.001,
                }
            return {"itemCount": len(self.runs[identity])}

        def request(self, method, path, **kwargs):
            identity = path.split("/")[-2]
            return [
                {
                    "requestedUrl": u,
                    "url": u,
                    "html": "<p>Provider page</p>",
                    "content": "Provider page",
                    "links": [
                        {"url": "https://example.com/a/b/c/d/e/f/g/pricing", "text": "Pricing"}
                    ]
                    if u.endswith("/pricing") and "/a/" not in u
                    else [],
                }
                for u in self.runs[identity]
            ]

    cloud = Cloud()
    runner = Runner(ledger, cloud)
    assert runner.tick(key, "pilot", allow_submit=False)
    assert not cloud.urls
    for _ in range(30):
        if not runner.tick(key, "pilot"):
            break
    else:
        pytest.fail("Finite website queue did not complete")
    assert "https://example.com/a/b/c/d/e/f/g/pricing" in cloud.urls
    assert len(cloud.urls) == len(set(cloud.urls))
    assert ledger.job(key)["crawl_pilot_complete"]
    assert not ledger.job(key)["pilot_approved"]
    assert ledger.list_batches(key)[0]["run_id"] == "seed-run"
