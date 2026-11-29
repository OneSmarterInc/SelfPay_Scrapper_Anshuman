"""Published PDF contacts with page provenance and explicit role review flags."""

import re

from clearprice.extraction.contact_values import PHONE, identity
from clearprice.extraction.contacts import EMAIL, FIELDS, phone_is_fax


def extract_pdf_contacts(page, url, number):
    lines = [re.sub(r"\s+", " ", line).strip() for line in (page.extract_text() or "").splitlines()]
    found = {}
    for index, line in enumerate(lines):
        if not line:
            continue
        nearby = " | ".join(lines[max(0, index - 3) : index + 1])
        evidence = re.sub(r"\bF\s*:", "Fax:", line, flags=re.I)
        evidence = re.sub(r"\bP\s*:", "Phone:", evidence, flags=re.I)
        if not re.search(r"fax|phone|call|tel", evidence, re.I) and index:
            evidence = lines[index - 1] + " | " + evidence
        evidence = re.sub(r"\bF\s*:", "Fax:", evidence, flags=re.I)
        values = [
            ("phone", match.group())
            for match in PHONE.finditer(line)
            if not phone_is_fax(evidence, match.group())
        ]
        values += [("email", match.group()) for match in EMAIL.finditer(line)]
        address = re.search(
            r"(?:^|ADDRESS\s*[|:]\s*)(\d{1,6}\s+.{5,180}\b[A-Z]{2}\s+\d{5}(?:-\d{4})?)", line
        )
        if address:
            values.append(("address", address.group(1)))
        for kind, value in values:
            row = {
                "kind": kind,
                "field": FIELDS[kind],
                "value": value.lower() if kind == "email" else value,
                "source_url": url,
                "page": number,
                "method": "pdf published text",
                "evidence": nearby[:2200],
                "entity": "",
                "scope": "Published PDF contact; confirm current role and facility applicability",
            }
            special_role = re.match(r"^C\s*:", line, re.I) or re.search(
                r"supervisor|radiologist|imaging tech|\b(?:cell|mobile)\b", nearby, re.I
            )
            if kind in ("phone", "email") and special_role:
                row["scope_issues"] = [
                    "Role-specific PDF contact; confirm applicability before using as a facility contact"
                ]
            found.setdefault(
                (kind, identity(FIELDS[kind], value) if kind in ("phone", "email") else value), row
            )
    return list(found.values())
