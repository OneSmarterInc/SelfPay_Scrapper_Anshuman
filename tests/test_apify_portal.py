import json
import threading

import pytest
from fastapi.testclient import TestClient
from test_apify import setup

import clearprice.cloud.portal as apify_portal


class FakeClient:
    token = ""

    def __init__(self, token):
        self.token = token

    def data(self, path):
        assert path == "/users/me"
        return {"id": "test"}

    def close(self):
        pass


def test_session_token_never_persisted_or_returned(tmp_path, monkeypatch):
    monkeypatch.setattr(apify_portal, "Client", FakeClient)
    portal = apify_portal.Portal(tmp_path, tmp_path / "data")
    portal.configure("apify_api_example_secret")
    assert portal.status()["configured"]
    assert "apify_api_example_secret" not in json.dumps(portal.status())
    assert not (tmp_path / ".env").exists()
    assert not any(
        b"apify_api_example_secret" in p.read_bytes() for p in tmp_path.rglob("*") if p.is_file()
    )
    with pytest.raises(ValueError):
        portal.configure("bad\nsecret")


def test_duplicate_pilot_clicks_and_restarts_preserve_ledger(tmp_path, monkeypatch):
    ledger, key, _, _ = setup(tmp_path)
    portal = apify_portal.Portal(tmp_path, tmp_path)
    portal._token = "secret"
    entered = threading.Event()
    release = threading.Event()
    calls = []

    class FakeRunner:
        def __init__(self, ledger, client):
            self.ledger = ledger

        def preflight(self, key, phase):
            assert phase == "pilot"

        def tick(self, key, phase, **kwargs):
            calls.append(key)
            entered.set()
            release.wait(3)
            self.ledger.update_batch(self.ledger.list_batches(key)[0]["id"], state="downloaded")
            return False

    monkeypatch.setattr(apify_portal, "Client", FakeClient)
    monkeypatch.setattr(apify_portal, "Runner", FakeRunner)
    portal.start(key)
    assert entered.wait(2)
    try:
        with pytest.raises(ValueError, match="already running"):
            portal.start(key)
        with pytest.raises(ValueError, match="finish"):
            portal.configure("apify_api_changed")
        assert portal.status()["running"]
    finally:
        release.set()
        portal.thread.join(4)
    assert not portal.status()["running"] and calls == [key]
    with pytest.raises(ValueError, match="finished"):
        portal.start(key)


def test_token_and_pilot_endpoints_auth_consent_and_no_secret_echo(tmp_path, monkeypatch):
    import clearprice.web as app

    ledger, key, _, _ = setup(tmp_path)
    portal = apify_portal.Portal(tmp_path, tmp_path)
    monkeypatch.setattr(app, "APIFY_PORTAL", portal)
    monkeypatch.setattr(apify_portal, "Client", FakeClient)
    calls = []
    monkeypatch.setattr(portal, "start", lambda key: calls.append(key))
    client = TestClient(app.app)
    headers = {"x-app-token": app.TOKEN}
    secret = "apify_api_example_secret"
    assert client.post("/api/apify/token", json={"token": secret}).status_code == 403
    response = client.post("/api/apify/token", json={"token": secret}, headers=headers)
    assert response.status_code == 200 and secret not in response.text
    assert client.get("/api/apify/portal").json()["configured"]
    for body in ({}, {"confirm_paid": False}, {"confirm_paid": "true"}):
        assert (
            client.post("/api/apify/jobs/" + key + "/pilot", json=body, headers=headers).status_code
            == 400
        )
    assert not calls
    assert (
        client.post(
            "/api/apify/jobs/" + key + "/pilot", json={"confirm_paid": True}, headers=headers
        ).status_code
        == 202
    )
    assert calls == [key]


def test_invalid_token_is_not_saved_and_error_is_sanitized(tmp_path, monkeypatch):
    class Invalid(FakeClient):
        def data(self, path):
            raise apify_portal.ApiError(401)

    monkeypatch.setattr(apify_portal, "Client", Invalid)
    portal = apify_portal.Portal(tmp_path, tmp_path)
    with pytest.raises(ValueError, match="could not be verified") as error:
        portal.configure("apify_api_secret")
    assert "apify_api_secret" not in str(error.value) and not portal._token
