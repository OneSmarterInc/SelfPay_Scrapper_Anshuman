"""Conservative layout-based PDF price panels, with line extraction as fallback."""

import re

from clearprice.extraction.html import MONEY, extract_text
from clearprice.extraction.imaging import IMAGING
from clearprice.extraction.quality import EXAM, observation_key

LABEL = re.compile(r"^(?:MRI|MR|CT(?: SCAN| CALCIUM SC\s*ORE)?|X[- ]?RAY|ULTRASOUND)\s*$", re.I)
CONTRAST = re.compile(r"^(?:without|with(?: and without)?) contrast", re.I)


def pricing_context(text):
    title = re.search(
        r"(?im)^\s*(?:20\d{2}\s+)?(?:SELF[- ]?PAY|CASH)\s+(?:PRICE(?:\s+LIST)?|PRICING|PRICES|RATES?)\s*$",
        text,
    )
    return re.sub(r"\s+", " ", title.group()).strip() if title else ""


def section_records(layout, url, number, context):
    if not context:
        return []
    section = ""
    records = []
    pending_label = ""
    for line in layout.splitlines():
        value = line.strip()
        if not value:
            continue
        if not MONEY.search(value) and re.fullmatch(
            r"MRI|MR|CT(?: SCAN)?|ULTRASOUND(?: BREAST/BREAST BIOPSY)?|X[- ]?RAY|MAMMOGRAPHY(?:/BREAST ULTRASOUND)?|DEXA(?:.*)?",
            value,
            re.I,
        ):
            section = value
            pending_label = ""
            continue
        amounts = list(MONEY.finditer(value))
        if not amounts:
            # Unknown headings end the previous modality; never carry MRI into
            # cardiology, billing notes, or a neighboring service section.
            if len(value) < 180:
                pending_label = value if EXAM.search(value) else ""
                section = ""
            continue
        if len(amounts) != 1:
            continue
        amount = amounts[0]
        label = value[: amount.start()].strip()
        if not label or not re.search(r"\s{2,}$", line[: line.find(amount.group())]):
            continue
        code = ""
        if re.search(r"\bCPT\b", layout, re.I):
            coded = re.match(r"^(7\d{4})\s+(.+)", label)
            if coded:
                code, label = coded.groups()
        if label.startswith("(") and pending_label:
            label = pending_label + " " + label
        pending_label = ""
        service = label
        if section and not IMAGING.search(label):
            service = section.split("/")[0] + " " + label
        if not EXAM.search(service):
            continue
        for row in extract_text(
            service + " " + amount.group(),
            url,
            "pdf section table",
            page=number,
            context=context + (" | " + section if section else ""),
        ):
            row["evidence"] = value
            if code:
                row["cpt"] = code
            row["confidence"] = "needs review"
            row["reason"] = (
                "Exam and amount share an aligned PDF row under an explicit cash/self-pay heading; verify page, date, and fee scope."
            )
            if re.search(r"\bestimates?\b", layout, re.I):
                row["qualifier"] = "estimate - confirm current price"
            records.append(row)
    return records


def extract_pdf_page(page, url, number, document_context=""):
    plain = page.extract_text() or ""
    try:
        layout = page.extract_text(extraction_mode="layout") or ""
    except (TypeError, ValueError):
        layout = ""
    lines = layout.splitlines()
    table_records = []
    for index, line in enumerate(lines):
        header = re.fullmatch(
            r"\s*(?:PROCEDURE|EXAM|SERVICE)\s{2,}(?P<cash>SELF[- ]?PAY|CASH PRICES?)\s*", line, re.I
        )
        if not header:
            continue
        column = header.start("cash")
        started = False
        for row in lines[index + 1 :]:
            if not row.strip():
                continue
            amounts = list(MONEY.finditer(row))
            if len(amounts) != 1:
                if started or amounts:
                    break
                if re.search(r"AT TIME OF SERVICE", row, re.I):
                    continue
                break
            amount = amounts[0]
            if amount.start() < column - 8:
                break
            service = row[: amount.start()].strip()
            if not service or len(service) > 180:
                break
            found = extract_text(
                service + " " + amount.group(),
                url,
                "pdf self-pay table",
                page=number,
                context=line.strip(),
            )
            footnote = re.match(r"\s*(\*+)", row[amount.end() :])
            if footnote:
                symbol = footnote.group(1)
                note = next(
                    (
                        text.strip()
                        for text in lines
                        if re.match(r"\s*" + re.escape(symbol) + r"(?!\*)\s+\S", text)
                    ),
                    "",
                )
                for record in found:
                    record["context"] += " | " + (
                        note or "Footnote " + symbol + "; verify fee scope"
                    )
            table_records.extend(found)
            started = True
    if table_records:
        return list({observation_key(r): r for r in table_records}.values()), len(plain.strip())
    anchors = [
        (i, m.start())
        for i, line in enumerate(lines)
        if (m := re.search(r"(?:CASH PRICES|SELF[- ]?PAY PRIC(?:ES|ING))", line, re.I))
    ]
    records = []
    for index, column in anchors:
        # Only handle a clearly separated right-hand pricing panel. Other layouts remain review-only.
        if column < 20:
            continue
        start = max(0, column - 8)
        service = ""
        last = -10
        for offset, line in enumerate(lines[index + 1 : index + 45], index + 1):
            cell = line[start:].strip()
            if not cell:
                continue
            if LABEL.fullmatch(cell):
                service = re.sub(r"SC\s+ORE", "SCORE", cell, flags=re.I)
                last = offset
                continue
            money = list(MONEY.finditer(cell))
            if money and len(money) == 1 and service and offset - last <= 3:
                prefix = cell[: money[0].start()].strip(" .:-")
                if prefix and not CONTRAST.match(prefix):
                    service = ""
                    continue
                description = service + (" " + prefix if prefix else "")
                found = extract_text(
                    description + " " + money[0].group(),
                    url,
                    "pdf layout panel",
                    page=number,
                    context="Published cash prices panel",
                )
                for r in found:
                    r["price_type"] = "self-pay / cash"
                    r["evidence"] = service + " | " + cell
                    r["confidence"] = "needs review"
                    r["reason"] = (
                        "Price and exam linked within a layout-separated cash-price panel. Verify page and fee scope."
                    )
                records.extend(found)
                last = offset
                continue
            if len(cell) > 80 or re.search(r"PHONE|ADDRESS|SCHEDULE|SUPERVISOR", cell, re.I):
                break
            service = ""
    if records:
        return list({observation_key(r): r for r in records}.values()), len(plain.strip())
    section_rows = section_records(layout, url, number, pricing_context(plain) or document_context)
    if section_rows:
        return list({observation_key(r): r for r in section_rows}.values()), len(plain.strip())
    context = pricing_context(plain) or document_context
    different_scope = re.search(
        r"(?im)^\s*(?:insurance|payer|negotiated|gross charge|chargemaster)\s+(?:rates?|prices?|charges?)\s*$",
        plain,
    )
    if different_scope:
        context = different_scope.group().strip()
    return [
        r
        for line in plain.splitlines()
        for r in extract_text(line, url, "pdf text", page=number, context=context)
    ], len(plain.strip())
