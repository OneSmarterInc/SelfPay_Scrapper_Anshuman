"""Bounded, literal document readers; never execute workbook formulas or fetch URLs."""

import csv
import io
import json
import re
import zipfile
from decimal import Decimal
from itertools import islice

from pypdf import PdfReader

from clearprice.directory.workbooks import NS, xml
from clearprice.extraction.contact_values import EMAIL, PHONE
from clearprice.extraction.contacts import FIELDS
from clearprice.extraction.html import extract_text
from clearprice.extraction.imaging import enrich
from clearprice.extraction.pdf import extract_pdf_page, pricing_context
from clearprice.extraction.pdf_contacts import extract_pdf_contacts

HEADERS = [
    "kind",
    "service",
    "amount",
    "currency",
    "price_type",
    "qualifier",
    "cpt",
    "value",
    "scope",
]
MAX_ROWS = 2000
PRICE_TYPES = {
    "cash": "self-pay / cash",
    "self-pay": "self-pay / cash",
    "insurance": "payer / negotiated — not self-pay",
    "gross": "gross charge — not self-pay",
    "unspecified": "unspecified — not confirmed self-pay",
}


def reject_constant(value):
    raise ValueError(f"JSON numeric constant {value} is not supported; amounts must be finite.")


def unique_fields(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"Duplicate JSON field: {key}")
        result[key] = value
    return result


def export_rows(raw, suffix):
    if suffix == ".json":
        document = json.loads(
            raw.decode("utf-8-sig"), parse_constant=reject_constant, object_pairs_hook=unique_fields
        )
        if not isinstance(document, list):
            raise ValueError("JSON must be an array of rows using the export template fields.")
        rows = document
    elif suffix == ".csv":
        reader = csv.DictReader(io.StringIO(raw.decode("utf-8-sig"), newline=""))
        if reader.fieldnames != HEADERS:
            raise ValueError("CSV headers must match the downloaded template.")
        rows = list(islice(reader, MAX_ROWS + 1))
    else:
        rows = xlsx_rows(raw)
    if not rows or len(rows) > MAX_ROWS:
        raise ValueError(f"Provide 1–{MAX_ROWS} export rows.")
    for number, row in enumerate(rows, 1 if suffix == ".json" else 2):
        if suffix == ".xlsx":
            number, row = row
        if not isinstance(row, dict) or set(row) - set(HEADERS):
            raise ValueError(f"Row {number}: unknown fields or malformed row.")
        if any(isinstance(v, (dict, list, bool)) or v is None for v in row.values()):
            raise ValueError(
                f"Row {number}: use literal text or numbers, not missing/nested/Boolean values."
            )
        values = {k: str(row.get(k, "")).strip() for k in HEADERS}
        if any(len(v) > 2000 for v in values.values()):
            raise ValueError(f"Row {number}: a value exceeds 2,000 characters.")
        yield number, values


def xlsx_rows(raw):
    with zipfile.ZipFile(io.BytesIO(raw)) as z:
        names = z.namelist()
        if (
            len(names) > 150
            or len(names) != len(set(names))
            or sum(i.file_size for i in z.infolist()) > 12 * 1024 * 1024
        ):
            raise ValueError("Workbook exceeds the supported expanded size.")
        if any("vbaproject" in n.lower() or "externallinks/" in n.lower() for n in names):
            raise ValueError("Macros and external workbook links are not allowed.")
        book = xml(z, "xl/workbook.xml")
        sheets = book.findall("s:sheets/s:sheet", NS)
        if [s.get("name") for s in sheets] != ["Evidence"]:
            raise ValueError("Use one Evidence sheet with the downloaded template headers.")
        relationships = list(xml(z, "xl/_rels/workbook.xml.rels"))
        rid = sheets[0].get(
            "{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id"
        )
        rel = next((r for r in relationships if r.get("Id") == rid), None)
        if rel is None or rel.get("TargetMode") == "External":
            raise ValueError("Invalid workbook sheet relationship.")
        target = rel.get("Target", "").lstrip("/")
        target = target if target.startswith("xl/") else "xl/" + target
        if not re.fullmatch(r"xl/worksheets/[A-Za-z0-9_-]+\.xml", target):
            raise ValueError("Invalid workbook sheet path.")
        root = xml(z, target)
        if root.find("s:mergeCells", NS) is not None:
            raise ValueError("Merged cells are not allowed.")
        strings = (
            ["".join(n.itertext()) for n in xml(z, "xl/sharedStrings.xml").findall("s:si", NS)]
            if "xl/sharedStrings.xml" in names
            else []
        )
        rows = []
        seen = set()
        for row in root.findall("s:sheetData/s:row", NS):
            number = int(row.get("r", "0"))
            if number < 1 or number in seen:
                raise ValueError("Duplicate or invalid workbook row.")
            seen.add(number)
            cells = {}
            for cell in row.findall("s:c", NS):
                address = cell.get("r", "")
                if cell.find("s:f", NS) is not None or cell.get("t") in ("e", "b"):
                    raise ValueError(
                        "Use literal values; formulas, Boolean cells and Excel errors are not allowed."
                    )
                if not re.fullmatch(r"[A-I]" + str(number), address) or address[0] in cells:
                    raise ValueError("Invalid, duplicate or extra workbook cell.")
                value = (
                    "".join(cell.find("s:is", NS).itertext())
                    if cell.get("t") == "inlineStr"
                    else cell.findtext("s:v", "", NS)
                )
                cells[address[0]] = strings[int(value)] if cell.get("t") == "s" else value
            values = [cells.get(c, "") for c in "ABCDEFGHI"]
            if number == 1:
                if values != HEADERS:
                    raise ValueError("Evidence headers must match the downloaded template.")
            elif any(values):
                rows.append((number, dict(zip(HEADERS, values))))
            if len(rows) > MAX_ROWS:
                raise ValueError(f"Maximum {MAX_ROWS} export rows.")
        if 1 not in seen:
            raise ValueError("Workbook headers are missing.")
        return rows


def structured(raw, suffix, url):
    prices, contacts, warnings = [], [], []
    for number, row in export_rows(raw, suffix):
        kind = row["kind"].lower()
        evidence = json.dumps(row, ensure_ascii=False)
        if kind == "price":
            if (
                not row["service"]
                or not re.fullmatch(r"\d{1,9}(?:\.\d{1,2})?", row["amount"])
                or Decimal(row["amount"]) <= 0
            ):
                raise ValueError(
                    f"Row {number}: provide a service and positive numeric amount with at most two decimals."
                )
            if (
                row["currency"] not in ("USD", "CAD", "EUR", "GBP", "AUD", "INR", "AED")
                or row["price_type"] not in PRICE_TYPES
            ):
                raise ValueError(
                    f"Row {number}: explicit currency and price_type (cash, self-pay, insurance, gross, unspecified) are required."
                )
            if row["value"] or row["cpt"] and not re.fullmatch(r"\d{5}|[A-Z]\d{4}", row["cpt"]):
                raise ValueError(
                    f"Row {number}: leave value blank for prices and use one valid CPT/HCPCS code."
                )
            candidate = extract_text(
                row["service"] + " " + row["currency"] + " " + row["amount"],
                url,
                "provider export",
                context=row["scope"],
            )
            if not candidate:
                raise ValueError(
                    f"Row {number}: no supported imaging service; no row was silently skipped."
                )
            price = candidate[0]
            price.update(
                service=row["service"],
                amount=str(Decimal(row["amount"])),
                currency=row["currency"],
                evidence=evidence,
                cpt=row["cpt"],
                qualifier=row["qualifier"] or "listed",
                import_row=number,
            )
            price = enrich(price)
            if not price:
                raise ValueError(f"Row {number}: no supported imaging service.")
            price["price_type"] = PRICE_TYPES[row["price_type"]]
            prices.append(price)
        elif kind in (*FIELDS, "fax"):
            value = row["value"]
            if kind == "phone" and re.search(r"\bfax\b", row["scope"], re.I):
                raise ValueError(f"Row {number}: a fax-scoped number must use kind fax, not phone.")
            if any(
                row[k] for k in ("service", "amount", "currency", "price_type", "qualifier", "cpt")
            ):
                raise ValueError(f"Row {number}: contact rows use only kind, value and scope.")
            if (
                kind in ("phone", "fax")
                and not PHONE.fullmatch(value)
                or kind == "email"
                and not EMAIL.fullmatch(value)
                or kind == "address"
                and not re.fullmatch(r"\d{1,6}\s+.{3,180}\b[A-Z]{2}\s+\d{5}(?:-\d{4})?", value)
            ):
                raise ValueError(f"Row {number}: invalid {kind} value.")
            if kind == "fax":
                warnings.append(
                    f"Export row {number}: fax retained in the original file and excluded from call numbers."
                )
                continue
            contacts.append(
                dict(
                    kind=kind,
                    field=FIELDS[kind],
                    value=value.lower() if kind == "email" else value,
                    evidence=evidence,
                    scope=row["scope"] or "Imported contact; verify facility and role",
                    entity="",
                    import_row=number,
                )
            )
        else:
            raise ValueError(f"Row {number}: kind must be price, phone, email, address or fax.")
    return prices, contacts, warnings


def pdf(raw, url):
    reader = PdfReader(io.BytesIO(raw), strict=True)
    if reader.is_encrypted or not 1 <= len(reader.pages) <= 25:
        raise ValueError("Use an unencrypted text PDF with 1–25 pages.")
    prices, contacts, warnings = [], [], []
    context = pricing_context(reader.pages[0].extract_text() or "")
    for number, page in enumerate(reader.pages, 1):
        rows, chars = extract_pdf_page(page, url, number, context)
        if chars > 1_000_000:
            raise ValueError("PDF page exceeds the supported text size.")
        if chars < 40:
            warnings.append(
                f"PDF page {number}: little readable text; scanned/image content was not interpreted. Supply a text PDF or structured export for those findings."
            )
        prices.extend(r for r in (enrich(r) for r in rows) if r)
        contacts.extend(extract_pdf_contacts(page, url, number))
        if len(prices) + len(contacts) > MAX_ROWS:
            raise ValueError(f"Maximum {MAX_ROWS} extracted findings.")
    return prices, contacts, warnings
