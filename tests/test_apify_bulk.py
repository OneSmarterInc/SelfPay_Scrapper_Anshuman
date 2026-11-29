import pytest
from fastapi.testclient import TestClient
from test_apify import setup
from test_apify_official import snapshot

from clearprice.cloud.plan import ACTOR_ID
from clearprice.cloud.portal import Portal
from clearprice.cloud.runner import Runner


def prepared(tmp_path):
    ledger, old, cfg, _ = setup(tmp_path, 610)
    cfg.update(concurrency=5, memory_mb=2048)
    key = ledger.prepare(ledger.job(old)["manifest"], snapshot(), cfg)
    first = ledger.list_batches(key)[0]
    ledger.update_batch(
        first["id"],
        state="downloaded",
        actual=20000,
        settled=1,
        item_count=10,
        download_complete=True,
    )
    ledger.update_job(key, pilot_approved=True)
    return ledger, key


class FakeCloud:
    def __init__(self, slots=5):
        self.calls = []
        self.allowed = slots
        self.finished = set()

    def slots(self, cfg):
        return self.allowed

    def start(self, urls, snapshot, cfg):
        self.calls.append(urls)
        return {"id": "run-" + str(len(self.calls)), "status": "RUNNING"}

    def data(self, path):
        run = path.rsplit("/", 1)[-1]
        return {
            "actId": ACTOR_ID,
            "status": "SUCCEEDED" if run in self.finished else "RUNNING",
            "usageTotalUsd": 0.01,
        }


def test_five_batches_start_once_and_decrease_drains(tmp_path):
    ledger, key = prepared(tmp_path)
    cloud = FakeCloud()
    runner = Runner(ledger, cloud)
    assert runner.tick(key, "bulk") and len(cloud.calls) == 5
    assert all(len(urls) == 100 for urls in cloud.calls)
    assert len({url for urls in cloud.calls for url in urls}) == 500
    assert ledger.summary(key)["counts"]["running"] == 5
    portal = Portal(tmp_path, tmp_path)
    portal.set_concurrency(key, 2)
    runner.tick(key, "bulk")
    assert len(cloud.calls) == 5
    cloud.finished = {"run-1", "run-2", "run-3"}
    runner.tick(key, "bulk")
    assert len(cloud.calls) == 5
    cloud.finished.add("run-4")
    runner.tick(key, "bulk")
    assert len(cloud.calls) == 6
    assert ledger.list_batches(key)[0]["state"] == "downloaded"


def test_account_slots_and_reserve_limit_parallel_starts(tmp_path):
    ledger, key = prepared(tmp_path)
    cloud = FakeCloud(2)
    Runner(ledger, cloud).tick(key, "bulk")
    assert len(cloud.calls) == 2
    cfg = ledger.job(key)["config"]
    cfg.update(budget=3240000)
    ledger.update_job(key, config=cfg)
    cloud.allowed = 5
    Runner(ledger, cloud).tick(key, "bulk")
    assert len(cloud.calls) == 2 and ledger.job(key)["status"] == "budget_stopped"


def test_pause_signal_checked_between_submissions(tmp_path):
    ledger, key = prepared(tmp_path)
    cloud = FakeCloud()
    allow = True
    original = cloud.start

    def start(*args):
        nonlocal allow
        result = original(*args)
        allow = False
        return result

    cloud.start = start
    assert Runner(ledger, cloud).tick(key, "bulk", allow_submit=lambda: allow)
    assert len(cloud.calls) == 1


def test_bulk_consent_quality_and_concurrency_api(tmp_path, monkeypatch):
    import clearprice.web as app

    ledger, key = prepared(tmp_path)
    ledger.update_job(key, pilot_approved=False)
    portal = Portal(tmp_path, tmp_path)
    monkeypatch.setattr(app, "APIFY_PORTAL", portal)
    calls = []
    monkeypatch.setattr(portal, "start", lambda key, phase="pilot": calls.append((key, phase)))
    client = TestClient(app.app)
    headers = {"x-app-token": app.TOKEN}
    base = "/api/apify/jobs/" + key
    assert client.post(base + "/concurrency", json={"concurrency": 5}).status_code == 403
    for invalid in (0, 33, True, 2.5, "5"):
        assert (
            client.post(
                base + "/concurrency", json={"concurrency": invalid}, headers=headers
            ).status_code
            == 400
        )
    assert client.post(base + "/concurrency", json={"concurrency": 4}, headers=headers).json() == {
        "concurrency": 4
    }
    assert ledger.job(key)["config"]["concurrency"] == 4
    assert (
        client.post(
            base + "/approve-pilot", json={"confirm_quality": True}, headers=headers
        ).status_code
        == 400
    )
    assert not ledger.job(key)["pilot_approved"]
    assert (
        client.post(
            base + "/approve-pilot",
            json={"confirm_quality": True, "confirm_billing": True},
            headers=headers,
        ).status_code
        == 200
    )
    assert client.post(base + "/bulk", json={}, headers=headers).status_code == 400 and not calls
    assert (
        client.post(base + "/bulk", json={"confirm_paid": True}, headers=headers).status_code == 202
    )
    assert calls == [(key, "bulk")]


def test_incomplete_pilot_cannot_be_approved(tmp_path):
    ledger, key = prepared(tmp_path)
    first = ledger.list_batches(key)[0]
    ledger.update_batch(first["id"], actual=None)
    with pytest.raises(ValueError, match="billing"):
        Portal(tmp_path, tmp_path).approve_pilot(key)


def test_pause_polls_existing_runs_without_starting_new_ones(tmp_path, monkeypatch):

    ledger, key = prepared(tmp_path)
    portal = Portal(tmp_path, tmp_path)
    portal.pause_requested.set()
    calls = []

    class StubRunner:
        def __init__(self):
            self.ledger = ledger

        def tick(self, key, phase, allow_submit):
            calls.append(allow_submit())
            return True

    class Closer:
        def close(self):
            pass

        def __exit__(self):
            pass

    portal._work(StubRunner(), key, Closer(), Closer(), "bulk")
    assert calls == [False] and ledger.job(key)["status"] == "paused"
