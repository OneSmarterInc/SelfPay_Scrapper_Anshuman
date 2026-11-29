import base64
import csv
import hashlib
import io
import json
import zipfile
from datetime import date

import pytest
from fastapi.testclient import TestClient
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject

import clearprice.web as web
from clearprice.directory.exports import workbook
from clearprice.directory.importer import parse_directory
from clearprice.directory.store import PRICE_FIELD, Store
from clearprice.imports.formats import HEADERS, structured
from clearprice.imports.service import PROVIDERS
from clearprice.storage.checkpoints import load_snapshot


def text_pdf(lines):
    writer = PdfWriter()
    page = writer.add_blank_page(width=595, height=842)
    font = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Font"),
            NameObject("/Subtype"): NameObject("/Type1"),
            NameObject("/BaseFont"): NameObject("/Helvetica"),
        }
    )
    page[NameObject("/Resources")] = DictionaryObject(
        {NameObject("/Font"): DictionaryObject({NameObject("/F1"): writer._add_object(font)})}
    )
    text = ["BT /F1 11 Tf 40 790 Td 18 TL"]
    for line in lines:
        value = line.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
        text.append("(" + value + ") Tj T*")
    text.append("ET")
    stream = DecodedStreamObject()
    stream.set_data("\n".join(text).encode())
    page[NameObject("/Contents")] = writer._add_object(stream)
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


def evidence_rows():
    def row(**values):
        return {**dict.fromkeys(HEADERS, ""), **values}

    return [
        row(
            kind="price",
            service="MRI without contrast",
            amount="399",
            currency="USD",
            price_type="cash",
            scope="TEST network",
        ),
        row(
            kind="price",
            service="CT without contrast",
            amount="270",
            currency="USD",
            price_type="insurance",
        ),
        row(kind="phone", value="212-555-0100", scope="Facility appointments"),
        row(kind="fax", value="212-555-0199"),
        row(kind="email", value="appointments@example.com"),
        row(kind="address", value="12 Main St, New York, NY 10001"),
    ]


def file_bytes(format):
    rows = evidence_rows()
    if format == "pdf":
        return text_pdf(
            [
                "SYNTHETIC TEST FIXTURE - NOT A PROVIDER APPROVAL",
                "SELF-PAY PRICE",
                "MRI without contrast $399",
                "Phone: 212-555-0100",
                "Fax: 212-555-0199",
                "appointments@example.com",
                "12 Main St, New York, NY 10001",
            ]
        )
    if format == "json":
        return json.dumps(rows).encode()
    if format == "csv":
        output = io.StringIO(newline="")
        writer = csv.DictWriter(output, fieldnames=HEADERS)
        writer.writeheader()
        writer.writerows(rows)
        return output.getvalue().encode()
    return workbook(
        [("Evidence", HEADERS, [[r[h] for h in HEADERS] for r in rows], [20] * len(HEADERS), {})]
    )


@pytest.fixture
def client(tmp_path, monkeypatch):
    text = (
        "Center or operator,Stable source record ID,Official pricing / program source,Record scope\n"
        + "\n".join(
            f"{p['name']},{key},{p['source_url']},operator network" for key, p in PROVIDERS.items()
        )
    )
    (tmp_path / "directory.json").write_text(json.dumps(parse_directory(text)))
    monkeypatch.setattr(web, "DATA", tmp_path)
    monkeypatch.setattr(web, "JOBS", {})
    with TestClient(web.app) as client:
        client.headers["x-app-token"] = web.TOKEN
        yield client


def payload(provider="ihs", format="csv", **changes):
    return dict(
        provider=provider,
        provider_approved=True,
        name="test-evidence." + format,
        content=base64.b64encode(file_bytes(format)).decode(),
        source_url=PROVIDERS[provider]["source_url"],
        document_date=date.today().isoformat(),
        approval_reference="TEST ONLY - synthetic fixture, not provider permission",
        facility_scope="TEST operator network; no real provider assertion",
        record_id=provider,
        **changes,
    )


@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("format", ["pdf", "csv", "json", "xlsx"])
def test_upload_review_apply_export_undo_and_retained_source(client, tmp_path, provider, format):
    repository = Store(tmp_path)
    before = repository.record(provider)["source"].copy()
    original_directory = (tmp_path / "directory.json").read_bytes()
    body = payload(provider, format)
    response = client.post("/api/provider-imports", json=body)
    assert response.status_code == 200, response.text
    key = response.json()["id"]
    job = client.get("/api/scans/" + key).json()
    assert job["provider"] == "document" and job["status"] == "completed"
    assert repository.record(provider)["source"] == before
    price = next(r for r in job["results"] if r["amount"] == "399")
    assert price["service"] == "MRI without contrast" and price["currency"] == "USD"
    assert price["price_type"] == "self-pay / cash"
    assert (
        price["verification_status"] != "repeated source match" and price["review"] == "unreviewed"
    )
    assert price["document_import"]["approval_reference"] == body["approval_reference"]
    assert price["content_sha256"] == hashlib.sha256(base64.b64decode(body["content"])).hexdigest()
    if format == "pdf":
        assert price["page"] == 1
    else:
        assert price["import_row"] == (1 if format == "json" else 2)
        insurance = next(r for r in job["results"] if r["amount"] == "270")
        assert insurance["price_type"] != "self-pay / cash"
    assert {c["value"] for c in job["contacts"] if c["kind"] == "phone"} == {"212-555-0100"}
    assert any(c["kind"] == "address" and "12 Main St" in c["value"] for c in job["contacts"])
    assert client.get(f"/api/provider-imports/{key}/file").content == base64.b64decode(
        body["content"]
    )
    stored = load_snapshot(tmp_path / (key + ".json"))
    assert stored["document_import"] == job["document_import"]
    proposals = [p for p in repository.proposals() if p["scan_id"] == key]
    assert proposals and all(p["status"] == "needs_review" for p in proposals)
    queue = client.get("/api/review/queue").json()
    queued = [p for p in queue["review"]["proposals"] if p["scan_id"] == key]
    assert queued and all(p.get("document_import", {}).get("id") == key for p in queued)
    assert not [p for p in proposals if p["field"] == "MRI self-pay (USD)"]
    selected = next(p for p in proposals if p["field"] == PRICE_FIELD)
    with pytest.raises(ValueError, match="not been verified"):
        repository.review([selected["id"]], "approved")
    assert repository.apply([selected["id"]])[0]["status"] == "blocked"
    assert repository.record(provider)["source"] == before
    # Existing explicit manual-review path is required; uploading alone cannot approve.
    reviewed = client.post(
        "/api/enrichment/review",
        json={"ids": [selected["id"]], "status": "approved", "manual_override": True},
    )
    assert reviewed.status_code == 200, reviewed.text
    applied = client.post("/api/enrichment/apply", json={"ids": [selected["id"]]})
    assert applied.status_code == 200, applied.text
    assert "399" in repository.record(provider)["source"][PRICE_FIELD]
    repeat = client.post("/api/provider-imports", json=body).json()
    assert repeat == {"id": key, "duplicate": True}
    assert len([p for p in repository.proposals() if p["scan_id"] == key]) == len(proposals)
    history = repository.history()
    repository.undo(history[0]["id"])
    assert repository.record(provider)["source"] == before
    exported = client.get(f"/api/scans/{key}/export.csv")
    data = list(csv.DictReader(io.StringIO(exported.content.decode("utf-8-sig"))))
    assert (
        data[0]["import_file"] == body["name"]
        and data[0]["approval_reference"] == body["approval_reference"]
    )
    result = client.get(f"/api/scans/{key}/export.xlsx")
    assert result.status_code == 200
    with zipfile.ZipFile(io.BytesIO(result.content)) as z:
        book = z.read("xl/workbook.xml").decode()
        assert "Imported contacts" in book and "Import provenance" in book
        assert "212-555-0100" in z.read("xl/worksheets/sheet2.xml").decode()
    assert (tmp_path / "directory.json").read_bytes() == original_directory


@pytest.mark.parametrize(
    "changes",
    [
        dict(provider_approved=False),
        dict(provider="other"),
        dict(source_url="https://inviewimaging.com/"),
        dict(name="../bad.pdf"),
        dict(content="not base64"),
        dict(document_date="2099-01-01"),
        dict(approval_reference=" "),
        dict(facility_scope=" "),
        dict(record_id="inview"),
    ],
)
def test_invalid_import_is_atomic(client, tmp_path, changes):
    body = payload()
    body.update(changes)
    before = len(client.get("/api/scans").json())
    result = client.post("/api/provider-imports", json=body)
    assert result.status_code == 400, result.text
    assert len(client.get("/api/scans").json()) == before
    assert not Store(tmp_path).proposals()
    assert not (tmp_path / "provider-documents").exists()


def test_permission_token_and_standalone_contact_only(client, tmp_path):
    body = payload()
    assert (
        client.post(
            "/api/provider-imports", json=body, headers={"x-app-token": "wrong"}
        ).status_code
        == 403
    )
    body["record_id"] = ""
    body["content"] = base64.b64encode(json.dumps([evidence_rows()[2]]).encode()).decode()
    body["name"] = "contacts.json"
    response = client.post("/api/provider-imports", json=body)
    assert response.status_code == 200, response.text
    assert not Store(tmp_path).proposals()
    assert len(client.get("/api/scans/" + response.json()["id"]).json()["contacts"]) == 1


def test_templates_and_formula_rejection(client):
    for format in ("csv", "json", "xlsx"):
        assert client.get("/api/provider-imports/template." + format).status_code == 200
    raw = file_bytes("xlsx")
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(raw)) as z, zipfile.ZipFile(output, "w") as dest:
        for name in z.namelist():
            content = z.read(name)
            if name.endswith("sheet1.xml"):
                content = content.replace(b'<c r="A2"', b'<c r="A2"', 1).replace(
                    b"</c>", b'<f>HYPERLINK("https://bad.example")</f></c>', 1
                )
            dest.writestr(name, content)
    with pytest.raises(ValueError, match="formulas"):
        structured(output.getvalue(), ".xlsx", PROVIDERS["ihs"]["source_url"])


def test_workbook_retains_actual_noncontiguous_source_row():
    output = io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(file_bytes("xlsx"))) as z, zipfile.ZipFile(output, "w") as dest:
        for name in z.namelist():
            raw = z.read(name)
            if name.endswith("sheet1.xml"):
                raw = raw.replace(b'<row r="2"', b'<row r="100"')
                for col in b"ABCDEFGHI":
                    raw = raw.replace(bytes([col]) + b'2"', bytes([col]) + b'100"')
            dest.writestr(name, raw)
    prices, _, _ = structured(output.getvalue(), ".xlsx", PROVIDERS["ihs"]["source_url"])
    assert next(r for r in prices if r["amount"] == "399")["import_row"] == 100


@pytest.mark.parametrize(
    "format,raw",
    [
        ("pdf", b"not a PDF"),
        ("xlsx", b"not a ZIP"),
        ("json", b'{"amount":399}'),
        ("json", b'[{"kind":"price","kind":"phone"}]'),
        ("json", b'[{"kind":"price","amount":NaN}]'),
        ("csv", b"kind,amount\nprice,399\n"),
    ],
)
def test_malformed_inputs_do_not_leave_imports(client, tmp_path, format, raw):
    body = payload(format=format)
    body["content"] = base64.b64encode(raw).decode()
    response = client.post("/api/provider-imports", json=body)
    assert response.status_code == 400, response.text
    assert not client.get("/api/scans").json() and not Store(tmp_path).proposals()


def test_retained_source_integrity_recovery_and_restart(client, tmp_path):
    body = payload()
    key = client.post("/api/provider-imports", json=body).json()["id"]
    path = tmp_path / "provider-documents" / key / "source.csv"
    path.write_bytes(b"corrupt")
    assert client.get(f"/api/provider-imports/{key}/file").status_code == 409
    assert client.post("/api/provider-imports", json=body).json()["duplicate"]
    assert client.get(f"/api/provider-imports/{key}/file").content == base64.b64decode(
        body["content"]
    )
    # Startup reloads persisted job metadata and review state, not just an in-memory index.
    web.JOBS.clear()
    with TestClient(web.app) as restarted:
        assert (
            restarted.get("/api/scans/" + key).json()["document_import"]["sha256"]
            == hashlib.sha256(base64.b64decode(body["content"])).hexdigest()
        )
        assert restarted.get(f"/api/provider-imports/{key}/file").status_code == 200


def test_no_network_and_accepted_only_contact_export(client, monkeypatch):
    import clearprice.scraping.crawler as crawler
    from clearprice.directory.centers import observation_id

    async def forbidden(*args):
        raise AssertionError("Imported documents must not fetch blocked websites")

    monkeypatch.setattr(crawler, "fetch", forbidden)
    result = client.post("/api/provider-imports", json=payload())
    assert result.status_code == 200
    key = result.json()["id"]
    job = client.get("/api/scans/" + key).json()
    contact = next(c for c in job["contacts"] if c["kind"] == "phone")
    accepted = client.post(
        f"/api/scans/{key}/observations/review",
        json={
            "collection": "contacts",
            "observation_id": observation_id(contact),
            "review": "accepted",
        },
    )
    assert accepted.status_code == 200
    exported = client.get(f"/api/scans/{key}/export.xlsx?accepted_only=true")
    with zipfile.ZipFile(io.BytesIO(exported.content)) as z:
        assert "212-555-0100" in z.read("xl/worksheets/sheet2.xml").decode()
        assert "appointments@example.com" not in z.read("xl/worksheets/sheet2.xml").decode()


def test_pdf_image_only_and_export_row_limit_are_explicit(client):
    body = payload(format="pdf")
    writer = PdfWriter()
    writer.add_blank_page(width=595, height=842)
    output = io.BytesIO()
    writer.write(output)
    body["content"] = base64.b64encode(output.getvalue()).decode()
    response = client.post("/api/provider-imports", json=body)
    assert response.status_code == 400 and "text PDF" in response.text
    row = evidence_rows()[0]
    with pytest.raises(ValueError, match="2,000|2000"):
        structured(json.dumps([row] * 2001).encode(), ".json", PROVIDERS["ihs"]["source_url"])


@pytest.mark.parametrize(
    "change",
    [
        dict(amount="NaN"),
        dict(amount="-399"),
        dict(currency=""),
        dict(price_type=""),
        dict(kind="fax", value="not a phone"),
        dict(kind="price", service="MRI was $999 now $399"),
    ],
)
def test_structured_rows_never_infer_or_overwrite_explicit_fields(change):
    row = evidence_rows()[0]
    row.update(change)
    raw = json.dumps([row]).encode()
    if "service" in change:
        prices, _, _ = structured(raw, ".json", PROVIDERS["ihs"]["source_url"])
        assert prices[0]["amount"] == "399" and prices[0]["extraction_issues"]
    else:
        with pytest.raises(ValueError):
            structured(raw, ".json", PROVIDERS["ihs"]["source_url"])
