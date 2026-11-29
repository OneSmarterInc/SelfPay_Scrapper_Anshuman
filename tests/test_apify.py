import json

import httpx
import pytest

from clearprice.cloud.adapter import import_job, save_import
from clearprice.cloud.client import ApiError, Client, settings
from clearprice.cloud.plan import LEGACY_ACTOR_ID as ACTOR_ID
from clearprice.cloud.plan import batches, prepare_manifest
from clearprice.cloud.runner import Runner
from clearprice.cloud.store import Ledger, RunnerLock
from clearprice.directory.importer import parse_directory
from clearprice.directory.store import Store


def setup(tmp_path, count=11):
    cfg = dict(
        concurrency=2,
        budget=30000000,
        reserve=3000000,
        run_cap=100000,
        memory_mb=128,
        timeout_secs=600,
    )
    snapshot = dict(
        batch_max=10,
        schema_max_urls=10,
        build="0.1.13",
        build_id="build",
        pricing_fingerprint="price",
    )
    manifest = dict(
        source_records=count,
        unique_primary_urls=count,
        entries=[
            dict(
                url=f"https://example.com/{i}",
                records=[
                    dict(
                        record_id=f"D-{i + 1}",
                        record_number=i + 1,
                        source_row=i + 2,
                        name="Test Imaging",
                        city="",
                        state="",
                    )
                ],
            )
            for i in range(count)
        ],
    )
    ledger = Ledger(tmp_path)
    key = ledger.prepare(manifest, snapshot, cfg)
    return ledger, key, cfg, snapshot


def billed(status="SUCCEEDED"):
    return dict(
        id="run1",
        actId=ACTOR_ID,
        status=status,
        defaultDatasetId="dataset",
        pricingInfo={
            "pricingModel": "PAY_PER_EVENT",
            "pricingPerEvent": {
                "actorChargeEvents": {
                    "result": {"eventPriceUsd": 0.00299},
                    "start": {"eventPriceUsd": 0.00005},
                }
            },
        },
        chargedEventCounts={"result": 10, "start": 1},
    )


def test_mapping_preserves_multiple_records(tmp_path):
    text = "Center or operator,Stable source record ID,Official pricing / program source\nOne,D-1,https://example.com\nTwo,D-2,https://example.com\n"
    csv = tmp_path / "source.csv"
    csv.write_text(text)
    starts = tmp_path / "starts.json"
    starts.write_text(json.dumps({"startUrls": [{"url": "https://example.com"}] * 2}))
    mapping = tmp_path / "mapping.json"
    mapping.write_text(json.dumps({"https://example.com": [1, 2]}))
    manifest = prepare_manifest(csv, starts, mapping, "test")
    assert manifest["source_records"] == 2 and manifest["unique_primary_urls"] == 1
    assert [r["record_id"] for r in manifest["entries"][0]["records"]] == ["D-1", "D-2"]
    mapping.write_text(json.dumps({"https://example.com": [1, 1]}))
    with pytest.raises(ValueError):
        prepare_manifest(csv, starts, mapping, "test")


def test_schema_limits_and_settings(tmp_path, monkeypatch):
    for key in list(__import__("os").environ):
        if key.startswith("APIFY_"):
            monkeypatch.delenv(key)
    assert settings(tmp_path)["budget"] == 30000000
    monkeypatch.setenv("APIFY_CONCURRENCY", "100")
    with pytest.raises(ValueError):
        settings(tmp_path)
    with pytest.raises(ValueError):
        batches({"entries": []}, 101)


def test_public_schema_and_start_cap(tmp_path):
    ledger, key, cfg, snapshot = setup(tmp_path)
    seen = []

    def response(request):
        seen.append(request)
        if request.method == "POST":
            return httpx.Response(201, json={"data": {"id": "run1"}})
        if str(request.url).endswith("/builds/default"):
            return httpx.Response(
                200,
                json={
                    "data": {
                        "id": "build",
                        "buildNumber": "0.1.13",
                        "inputSchema": json.dumps({"properties": {"startUrls": {"maxItems": 10}}}),
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "id": ACTOR_ID,
                    "pricingInfos": [
                        dict(
                            startedAt="2020-01-01",
                            pricingModel="PAY_PER_EVENT",
                            pricingPerEvent={
                                "actorChargeEvents": {"result": {"eventPriceUsd": 0.00299}}
                            },
                        )
                    ],
                }
            },
        )

    client = Client("secret", httpx.MockTransport(response))
    checked = client.inspect(ACTOR_ID)
    assert checked["schema_max_urls"] == 10
    client.start(["https://example.com"] * 10, checked, cfg)
    assert seen[-1].url.params["maxTotalChargeUsd"] == "0.1"
    assert len(json.loads(seen[-1].content)["startUrls"]) == 10
    with pytest.raises(ValueError):
        client.start(["https://example.com"] * 100, checked, cfg)
    client.close()


def test_timeout_never_resubmits_and_keeps_reservation(tmp_path):
    ledger, key, cfg, snapshot = setup(tmp_path)
    calls = []

    def timeout(request):
        calls.append(request)
        raise httpx.ReadTimeout("secret should never be logged")

    client = Client("secret", httpx.MockTransport(timeout), sleep=lambda _: None)
    runner = Runner(ledger, client)
    runner.submit(ledger.list_batches(key)[0], ledger.job(key))
    assert len(calls) == 1
    assert ledger.list_batches(key)[0]["state"] == "submission_unknown"
    assert ledger.summary(key)["money"]["reserved_usd"] == 0.1
    assert not runner.tick(key, "pilot") and len(calls) == 1
    assert "secret" not in json.dumps(ledger.summary(key))
    client.close()


def test_get_retries_without_post_retries():
    calls = []

    def response(request):
        calls.append(request)
        return httpx.Response(503, json={})

    client = Client("secret", httpx.MockTransport(response), sleep=lambda _: None)
    with pytest.raises(ApiError):
        client.request("GET", "/test")
    assert len(calls) == 4
    with pytest.raises(ApiError):
        client.request("POST", "/test")
    assert len(calls) == 5


def test_reservations_recovery_and_repeat_prepare(tmp_path):
    ledger, key, cfg, snapshot = setup(tmp_path, 21)
    cfg = dict(cfg, budget=3200000)
    rows = ledger.list_batches(key)
    assert ledger.reserve(rows[0], cfg) and ledger.reserve(rows[1], cfg)
    assert not ledger.reserve(rows[2], cfg)
    ledger.recover_unknown(key)
    assert ledger.list_batches(key)[0]["state"] == "submission_unknown"
    assert ledger.prepare(ledger.job(key)["manifest"], snapshot, cfg) == key
    assert ledger.summary(key)["money"]["reserved_usd"] == 0.2


def test_download_resume_and_no_duplicate_submission(tmp_path):
    ledger, key, cfg, snapshot = setup(tmp_path)
    batch = ledger.list_batches(key)[0]
    ledger.reserve(batch, cfg)
    ledger.update_batch(batch["id"], run_id="run1", state="running")
    ledger.store_items(batch, [{"url": "https://example.com/0", "content": "Saved"}])
    seen = []

    def response(request):
        seen.append(request)
        if "/actor-runs/" in request.url.path:
            return httpx.Response(200, json={"data": billed()})
        if request.url.path.endswith("/items"):
            assert request.url.params["offset"] == "1"
            return httpx.Response(200, json=[{"url": "https://example.com/1", "content": "Next"}])
        return httpx.Response(200, json={"data": {"itemCount": 2}})

    client = Client("secret", httpx.MockTransport(response))
    runner = Runner(ledger, client)
    assert not runner.tick(key, "pilot")
    assert len(ledger.items(key)) == 2
    assert ledger.list_batches(key)[0]["state"] == "downloaded"
    assert ledger.summary(key)["money"]["actual_usd"] == 0.02995
    assert not runner.tick(key, "pilot")
    assert all(r.method == "GET" for r in seen) and len(seen) == 3


def test_missing_billing_keeps_cap_then_settles(tmp_path):
    ledger, key, cfg, snapshot = setup(tmp_path)
    batch = ledger.list_batches(key)[0]
    ledger.reserve(batch, cfg)
    ledger.update_batch(batch["id"], run_id="run1", state="running", download_complete=True)
    run = billed()
    run.pop("chargedEventCounts")
    client = Client(
        "secret", httpx.MockTransport(lambda _: httpx.Response(200, json={"data": run}))
    )
    runner = Runner(ledger, client)
    runner.tick(key, "pilot", False)
    assert ledger.summary(key)["money"]["reserved_usd"] == 0.1
    run.update(chargedEventCounts={"result": 10, "start": 1})
    assert not runner.tick(key, "pilot", False)
    assert ledger.list_batches(key)[0]["state"] == "downloaded"


def test_budget_stop_still_polls_inflight(tmp_path):
    ledger, key, cfg, snapshot = setup(tmp_path, 21)
    cfg.update(budget=3100000)
    ledger.update_job(key, config=cfg, pilot_approved=True)
    batch = ledger.list_batches(key)[0]
    ledger.reserve(batch, cfg)
    ledger.update_batch(batch["id"], run_id="run1", state="running")

    class Fake:
        def data(self, *args):
            return billed("RUNNING")

        def slots(self, *args):
            return 1

    assert Runner(ledger, Fake()).tick(key, "bulk")
    assert ledger.job(key)["status"] == "budget_stopped"
    assert ledger.list_batches(key)[1]["state"] == "pending"


def test_bulk_requires_pilot_and_account_limits(tmp_path):
    ledger, key, cfg, snapshot = setup(tmp_path)
    client = Client(
        "secret",
        httpx.MockTransport(
            lambda _: httpx.Response(
                200,
                json={
                    "data": {
                        "limits": {"maxConcurrentActorJobs": 5, "maxActorMemoryGbytes": 1},
                        "current": {"activeActorJobCount": 4, "actorMemoryGbytes": 0.5},
                    }
                },
            )
        ),
    )
    assert client.slots(cfg) == 1
    with pytest.raises(ValueError, match="Pilot"):
        Runner(ledger, client).tick(key, "bulk")


def test_lock_blocks_second_scheduler(tmp_path):
    ledger, *_ = setup(tmp_path)
    with RunnerLock(ledger.folder):
        with pytest.raises(ValueError):
            with RunnerLock(ledger.folder):
                pass


def test_import_shared_content_keeps_mappings_and_does_not_apply(tmp_path):
    ledger, key, cfg, snapshot = setup(tmp_path, 1)
    batch = ledger.list_batches(key)[0]
    entries = batch["entries"]
    entries[0]["records"].append(dict(entries[0]["records"][0], record_id="D-2", record_number=2))
    ledger.update_batch(
        batch["id"], entries=entries, run_id="run1", dataset_id="dataset", download_complete=True
    )
    ledger.store_items(
        batch, [{"url": entries[0]["url"], "content": "Self-pay MRI $399\nCall (212) 555-0100"}]
    )
    text = "Center or operator,Stable source record ID,Current supported call number\nTest Imaging,D-1,\nTest Imaging,D-2,\n"
    (tmp_path / "directory.json").write_text(json.dumps(parse_directory(text)))
    repo = Store(tmp_path)
    before = repo.directory()
    job = import_job(ledger, key, repo)
    assert {p["record_id"] for p in job["pages"]} == {"D-1", "D-2"}
    assert job["contacts"] and all(c.get("scope_issues") for c in job["contacts"])
    assert all(p["verification_status"] == "not checked" for p in job["results"])
    assert repo.directory() == before and not repo.proposals()
    save_import(tmp_path, job)
    assert json.loads((tmp_path / (job["id"] + ".json")).read_text())["provider"] == "apify"
    assert len(import_job(ledger, key, repo, job)["contacts"]) == len(job["contacts"])


def test_paid_flag_required_before_network(tmp_path, monkeypatch):
    import clearprice.cloud.cli as apify_cli

    monkeypatch.setattr(apify_cli, "settings", lambda _: setup(tmp_path)[2])
    monkeypatch.setattr(
        apify_cli, "Client", lambda: pytest.fail("No network client should be created")
    )
    with pytest.raises(ValueError, match="No paid call"):
        apify_cli.main(["--data-dir", str(tmp_path), "run", "--job", "test"])


def test_api_import_is_protected_and_empty_status_safe(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import clearprice.web as app

    monkeypatch.setattr(app, "DATA", tmp_path)
    client = TestClient(app.app)
    assert client.get("/api/apify/jobs").json() == {"jobs": []}
    assert client.post("/api/apify/jobs/test/import").status_code == 403
    assert (
        client.post("/api/apify/jobs/test/import", headers={"x-app-token": app.TOKEN}).status_code
        == 400
    )


def test_api_import_registers_normal_scan_without_changing_directory(tmp_path, monkeypatch):
    from fastapi.testclient import TestClient

    import clearprice.web as app

    ledger, key, _, _ = setup(tmp_path, 1)
    batch = ledger.list_batches(key)[0]
    ledger.update_batch(batch["id"], run_id="run1", download_complete=True)
    ledger.store_items(batch, [{"url": "https://example.com/0", "content": "MRI self-pay $399"}])
    (tmp_path / "directory.json").write_text(
        json.dumps(
            parse_directory("Center or operator,Stable source record ID\nTest Imaging,D-1\n")
        )
    )
    before = (tmp_path / "directory.json").read_bytes()
    monkeypatch.setattr(app, "DATA", tmp_path)
    monkeypatch.setattr(app, "JOBS", {})
    client = TestClient(app.app)
    result = client.post("/api/apify/jobs/" + key + "/import", headers={"x-app-token": app.TOKEN})
    assert result.status_code == 200
    assert result.json()["quality"]["usable_urls"] == 1
    assert any(j["id"] == "apify-" + key for j in client.get("/api/scans").json())
    assert (tmp_path / "directory.json").read_bytes() == before


def test_failed_run_download_failure_remains_resumable(tmp_path):
    ledger, key, cfg, _ = setup(tmp_path)
    batch = ledger.list_batches(key)[0]
    ledger.reserve(batch, cfg)
    ledger.update_batch(batch["id"], run_id="run1", state="running")
    fail = True

    def response(request):
        if "/actor-runs/" in request.url.path:
            return httpx.Response(200, json={"data": billed("FAILED")})
        if fail:
            return httpx.Response(503, json={})
        return httpx.Response(200, json={"data": {"itemCount": 0}})

    client = Client("secret", httpx.MockTransport(response), sleep=lambda _: None)
    runner = Runner(ledger, client)
    assert runner.tick(key, "pilot", False)
    assert ledger.list_batches(key)[0]["state"] == "downloading"
    fail = False
    assert not runner.tick(key, "pilot", False)
    assert ledger.list_batches(key)[0]["state"] == "failed"


def test_attach_rejects_wrong_input_without_paid_post(tmp_path):
    ledger, key, cfg, _ = setup(tmp_path)
    batch = ledger.list_batches(key)[0]
    ledger.reserve(batch, cfg)
    ledger.recover_unknown(key)
    seen = []

    def response(request):
        seen.append(request.method)
        if "/actor-runs/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "data": dict(
                        billed(),
                        buildId="build",
                        startedAt="2099-01-01",
                        defaultKeyValueStoreId="kv",
                    )
                },
            )
        return httpx.Response(200, json={"startUrls": [{"url": "https://wrong.example"}]})

    client = Client("secret", httpx.MockTransport(response))
    with pytest.raises(ValueError, match="exact batch"):
        Runner(ledger, client).attach(key, batch["id"], "run1")
    assert seen == ["GET", "GET"] and ledger.list_batches(key)[0]["state"] == "submission_unknown"
