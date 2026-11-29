import pytest
from test_apify import setup

import clearprice.cloud.portal as apify_portal
from clearprice.cloud.client import ApiError
from clearprice.cloud.runner import Runner


def test_rejection_is_attention_not_success(tmp_path):
    ledger, key, _, _ = setup(tmp_path)
    first = ledger.list_batches(key)[0]
    ledger.update_batch(first["id"], state="submission_rejected", actual=0, cap=0, settled=1)
    assert not Runner(ledger, object()).tick(key, "pilot")
    assert ledger.job(key)["status"] == "needs_attention"


def test_explicit_retry_only_for_rejected_without_run(tmp_path, monkeypatch):
    ledger, key, _, _ = setup(tmp_path)
    first = ledger.list_batches(key)[0]
    ledger.update_batch(
        first["id"], state="submission_rejected", actual=0, cap=0, settled=1, error="HTTP 403"
    )
    portal = apify_portal.Portal(tmp_path, tmp_path)
    portal._token = "test-secret"

    class Client:
        def __init__(self, token):
            pass

        def close(self):
            pass

    class FakeRunner:
        def __init__(self, ledger, client):
            self.ledger = ledger

        def preflight(self, key, phase):
            pass

        def tick(self, key, phase, **kwargs):
            assert self.ledger.list_batches(key)[0]["state"] == "pending"
            return False

    monkeypatch.setattr(apify_portal, "Client", Client)
    monkeypatch.setattr(apify_portal, "Runner", FakeRunner)
    portal.start(key)
    portal.thread.join(2)
    assert ledger.list_batches(key)[0]["state"] == "pending"
    ledger.update_batch(first["id"], state="submission_rejected", run_id="existing")
    with pytest.raises(ValueError, match="reconciliation"):
        portal.start(key)
    ledger.update_batch(first["id"], state="downloaded")
    with pytest.raises(ValueError, match="finished"):
        portal.start(key)


def test_access_denied_has_safe_actionable_message():
    assert "token permissions" in str(ApiError(403))
