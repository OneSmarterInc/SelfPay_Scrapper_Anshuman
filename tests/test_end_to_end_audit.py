import asyncio
import base64
import csv
import io
import time
import xml.etree.ElementTree as ET
import zipfile

import pytest
from fastapi.testclient import TestClient

import clearprice.scraping.crawler as crawler
import clearprice.web as app
from clearprice.directory.centers import observation_id

CSV = "Center or operator,Stable source record ID,Current supported address,Current supported call number,Current usable email,MRI self-pay (USD),CT self-pay (USD),Official pricing / program source\nAudit Imaging,AUDIT-1,,,,,,https://example.com/\n"
HTML = """<html><h1>Self-pay cash pricing</h1><p>MRI brain without contrast $399</p><p>CT chest without contrast $249</p><address>12 Main Street, Reno, NV 89511</address><p>Appointments: 775-555-0100</p><a href="mailto:appointments@example.com">Email appointments</a><a href="/pricing">Pricing</a></html>"""


@pytest.fixture
def portal(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "DATA", tmp_path)
    monkeypatch.setattr(app, "JOBS", {})
    monkeypatch.setattr(app, "TASKS", set())
    monkeypatch.setattr(app, "APIFY_PORTAL", None)

    async def fetch(client, url, seed):
        await asyncio.sleep(0.01)
        if url.endswith("/robots.txt"):
            return url, "text/plain", b"User-agent: *\nAllow: /"
        if url.endswith("/sitemap.xml"):
            return (
                url,
                "text/xml",
                b"<urlset><url><loc>https://example.com/pricing</loc></url></urlset>",
            )
        if url.endswith("/cms-hpt.txt"):
            return url, "text/plain", b""
        return url, "text/html", HTML.encode()

    monkeypatch.setattr(crawler, "fetch", fetch)
    with TestClient(app.app) as client:
        client.headers["x-app-token"] = client.get("/api/session").json()["token"]
        yield client, tmp_path


def wait_status(client, key, states):
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        response = client.get("/api/scans/" + key)
        assert response.status_code == 200
        job = response.json()
        if job["status"] in states and (
            job["status"] != "completed" or job.get("enrichment_status") == "ready"
        ):
            return job
        time.sleep(0.025)
    pytest.fail("Scan did not reach expected state: " + str(job.get("status")))


def assert_xlsx(response):
    assert response.status_code == 200
    with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
        for name in archive.namelist():
            if name.endswith(".xml"):
                ET.fromstring(archive.read(name))
        assert "xl/workbook.xml" in archive.namelist()


def test_import_scan_review_apply_export_undo_and_restart(portal, monkeypatch):
    client, data = portal
    assert client.post("/api/directory", content=CSV).json()["added"] == 1
    assert client.post("/api/directory", content=CSV).json()["unchanged"] == 1
    original = client.get("/api/directory/AUDIT-1").json()["source"]
    assert client.get("/api/dashboard").status_code == 200
    key = client.post("/api/scans", json={"record_ids": ["AUDIT-1"], "concurrency": 2}).json()["id"]
    job = wait_status(client, key, {"completed"})
    assert len(job["results"]) == 4  # Two offers, each retained with both source URLs.
    assert all(p["verification_status"] == "repeated source match" for p in job["results"])
    assert client.get("/api/directory/AUDIT-1").json()["source"] == original
    raw = job["results"][0]
    assert (
        client.post(
            "/api/scans/" + key + "/observations/review",
            json={
                "collection": "results",
                "observation_id": observation_id(raw),
                "review": "accepted",
            },
        ).json()["directory_changed"]
        is False
    )
    queue = client.get("/api/review/queue").json()
    proposals = queue["review"]["proposals"]
    ids = [p["id"] for p in proposals if p["kind"] != "new_record"]
    assert len(ids) >= 6
    assert client.post("/api/enrichment/apply", json={"ids": ids}).status_code == 409
    assert (
        client.post("/api/enrichment/review", json={"ids": ids, "status": "approved"}).status_code
        == 200
    )
    outcomes = client.post("/api/enrichment/apply", json={"ids": ids}).json()["outcomes"]
    assert all(p["status"] == "applied" for p in outcomes)
    current = client.get("/api/directory/AUDIT-1").json()["source"]
    assert "399" in current["MRI self-pay (USD)"] and "249" in current["CT self-pay (USD)"]
    assert "appointments@example.com" in current["Current usable email"]
    assert client.get("/api/dashboard").json()["stats"]["applied"] == len(ids)
    assert_xlsx(client.get("/api/directory/export.xlsx"))
    assert_xlsx(client.get("/api/scans/" + key + "/export.xlsx"))
    exported = list(
        csv.DictReader(io.StringIO(client.get("/api/directory/export.csv").text.lstrip("\ufeff")))
    )
    assert (
        exported[0]["Stable source record ID"] == "AUDIT-1"
        and "399" in exported[0]["MRI self-pay (USD)"]
    )
    assert (
        client.patch(
            "/api/scans/" + key + "/results/" + raw["id"], json={"review": "rejected"}
        ).status_code
        == 409
    )
    # Undo newest first, using the public API.
    changes = client.get("/api/changes").json()
    assert len(changes) == len(ids)
    for change in changes:
        assert client.post("/api/changes/" + change["id"] + "/undo").status_code == 200
    assert client.get("/api/directory/AUDIT-1").json()["source"] == original
    # Persisted findings and raw reviews survive a process restart.
    monkeypatch.setattr(app, "JOBS", {})
    with TestClient(app.app) as restarted:
        loaded = restarted.get("/api/scans/" + key).json()
        assert loaded["status"] == "completed" and loaded["results"][0]["review"] == "accepted"
        assert restarted.get("/api/dashboard").json()["stats"]["applied"] == 0


def test_pause_resume_cancel_and_excel_upload(portal):
    client, data = portal
    template = client.get("/api/scans/template.xlsx")
    assert_xlsx(template)
    from clearprice.directory.exports import workbook
    from clearprice.directory.workbooks import HEADERS

    content = base64.b64encode(
        workbook(
            [
                (
                    "Providers",
                    HEADERS,
                    [["Audit Imaging", "https://example.com/", ""]],
                    [35, 50, 30],
                    {},
                )
            ]
        )
    ).decode()
    started = client.post(
        "/api/scans", json={"files": [{"name": "audit.xlsx", "content": content}]}
    )
    assert started.status_code == 200
    key = started.json()["id"]
    assert client.post("/api/scans/" + key + "/pause").status_code == 200
    paused = wait_status(client, key, {"paused"})
    assert paused["status"] == "paused"
    assert (
        client.post("/api/scans/" + key + "/concurrency", json={"concurrency": 3}).json()[
            "concurrency"
        ]
        == 3
    )
    assert client.post("/api/scans/" + key + "/resume").status_code == 200
    wait_status(client, key, {"completed"})
    key = client.post("/api/scans", json={"urls": ["https://example.com/"]}).json()["id"]
    assert client.post("/api/scans/" + key + "/cancel").status_code == 200
    wait_status(client, key, {"cancelled"})
    assert client.get("/api/scans/" + key + "?summary=true").status_code == 200
