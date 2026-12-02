"""Published contact/location extraction; never invent personal or facility associations."""

import json
import re
from urllib.parse import unquote, urlsplit

from bs4 import BeautifulSoup

from clearprice.extraction.contact_values import PHONE as CONTACT_PHONE
from clearprice.extraction.contact_values import identity

FIELDS = {
    "address": "Current supported address",
    "phone": "Current supported call number",
    "email": "Current usable email",
}
EMAIL = re.compile(r"[A-Z0-9._%+\-]+@[A-Z0-9.\-]+\.[A-Z]{2,}", re.I)
PHONE = re.compile(
    r"(?:\+?1[\s.\-]?)?(?:\(\d{3}\)|\d{3})[\s.\-]\d{3}[\s.\-]\d{4}(?:\s*(?:ext\.?|x)\s*\d{1,6})?",
    re.I,
)
MEDICAL = re.compile(r"hospital|imaging|radiology|medical|diagnostic|MRI|clinic", re.I)


def published_emails(text):
    # Only explicit bracketed obfuscation, never guess an address from prose.
    text = re.sub(r"\s*[\[(]at[\])]\s*", "@", text, flags=re.I)
    text = re.sub(r"\s*[\[(]dot[\])]\s*", ".", text, flags=re.I)
    return EMAIL.findall(text)


def clean(value):
    return re.sub(r"\s+", " ", str(value or "")).strip()


def walk(value):
    if isinstance(value, list):
        for item in value:
            yield from walk(item)
    elif isinstance(value, dict):
        yield value
        for key in (
            "@graph",
            "department",
            "location",
            "subOrganization",
            "itemListElement",
            "item",
        ):
            if key in value:
                yield from walk(value[key])


def phone_is_fax(block, value):
    text = block.get_text(" ", strip=True) if hasattr(block, "get_text") else str(block)
    if not re.search(r"fax", text, re.I):
        return False
    previous_end = 0
    roles = []
    for match in CONTACT_PHONE.finditer(text):
        labels = list(
            re.finditer(
                r"\b(fax|phone|telephone|tel|appointments?|patients?|call)\b",
                text[previous_end : match.start()],
                re.I,
            )
        )
        if identity(FIELDS["phone"], match.group()) == identity(FIELDS["phone"], value):
            roles.append(labels[-1].group().lower() if labels else "unknown")
        previous_end = match.end()
    return not roles or all(role in ("fax", "unknown") for role in roles)


def extract_contacts(raw, url):
    soup = BeautifulSoup(raw, "html.parser")
    contacts, entities = [], []

    def add(
        kind,
        value,
        evidence,
        entity="",
        scope="Page-level contact; facility applicability requires review",
    ):
        value = clean(value)
        if not value:
            return
        if kind == "email":
            found = EMAIL.fullmatch(value.removeprefix("mailto:"))
            if not found:
                return
            value = found.group().lower()
        if kind == "phone":
            if not CONTACT_PHONE.fullmatch(value):
                return
        contacts.append(
            {
                "kind": kind,
                "field": FIELDS[kind],
                "value": value,
                "evidence": clean(evidence)[:2200],
                "source_url": url,
                "entity": entity,
                "scope": scope,
            }
        )

    for script in soup.select('script[type="application/ld+json"]'):
        try:
            document = json.loads(script.string or script.get_text())
        except (ValueError, TypeError):
            continue
        for obj in walk(document):
            types = obj.get("@type", [])
            types = [types] if isinstance(types, str) else types
            if not isinstance(types, list) or not any(
                t
                in (
                    "Hospital",
                    "MedicalClinic",
                    "DiagnosticLab",
                    "MedicalBusiness",
                    "LocalBusiness",
                    "Organization",
                )
                for t in types
            ):
                continue
            name = clean(obj.get("name", ""))
            if not name:
                continue
            address = obj.get("address", {})
            if isinstance(address, list):
                address = address[0] if len(address) == 1 else {}
            if isinstance(address, dict):
                street = clean(address.get("streetAddress", ""))
                full = ", ".join(
                    clean(address.get(k, ""))
                    for k in ("streetAddress", "addressLocality", "addressRegion", "postalCode")
                    if address.get(k)
                )
                city = clean(address.get("addressLocality", ""))
                state = clean(address.get("addressRegion", ""))
            else:
                street = full = clean(address)
                city = state = ""
            evidence = json.dumps(
                {
                    k: obj.get(k)
                    for k in ("@type", "name", "address", "telephone", "email", "url")
                    if obj.get(k)
                },
                ensure_ascii=False,
            )
            scope = "Structured data for " + name + "; confirm it matches the selected facility"
            if street:
                add("address", full, evidence, name, scope)
            points = obj.get("contactPoint", [])
            points = points if isinstance(points, list) else [points]
            for source in [obj] + [point for point in points if isinstance(point, dict)]:
                for kind, key in [("phone", "telephone"), ("email", "email")]:
                    values = source.get(key, [])
                    values = values if isinstance(values, list) else [values]
                    for value in values:
                        if isinstance(value, str):
                            add(kind, value, json.dumps(source, ensure_ascii=False), name, scope)
            if MEDICAL.search(name + " " + " ".join(str(t) for t in types)) and street:
                entities.append(
                    {
                        "name": name,
                        "address": full,
                        "city": city,
                        "state": state,
                        "url": url,
                        "evidence": evidence,
                    }
                )
    for tag in soup.select("script,style,template,noscript,[hidden],[aria-hidden=true]"):
        tag.decompose()

    for node in soup.select("[data-cfemail]"):
        try:
            encoded = bytes.fromhex(node.get("data-cfemail", ""))
            decoded = bytes(value ^ encoded[0] for value in encoded[1:]).decode("utf-8")
        except (ValueError, IndexError, UnicodeDecodeError):
            continue
        add("email", decoded, "Published encoded email: " + decoded)
    # Join inline markup within a single text block, never across neighboring blocks.
    for block in soup.select("p,li,address,td,div,span,a"):
        if block.find(["p", "li", "address", "td", "div", "br"]):
            continue
        if any(published_emails(str(node)) for node in block.strings):
            continue
        for value in published_emails(block.get_text("", strip=False)):
            add("email", value, block.get_text(" ", strip=True))

    def full_address(value):
        return (
            len(value) < 350
            and re.match(r"^\d{1,6}\s", value)
            and re.search(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b", value)
        )

    for row in soup.select("tr"):
        cells = row.find_all(["td", "th"], recursive=False)
        if len(cells) == 2 and re.fullmatch(
            r"(?:street |mailing |office )?address[: ]*", cells[0].get_text(" ", strip=True), re.I
        ):
            value = clean(cells[1].get_text(" ", strip=True))
            if full_address(value):
                add(
                    "address",
                    value,
                    row.get_text(" ", strip=True),
                    scope="Published address row; verify branch applicability",
                )
    map_labels = {}
    for anchor in soup.select("a[href]"):
        href = anchor["href"]
        if (urlsplit(href).hostname or "").lower() == "maps.app.goo.gl":
            label = clean(anchor.get_text(" ", strip=True))
            if label:
                map_labels.setdefault(href, []).append(label)
    for labels in map_labels.values():
        labels = list(dict.fromkeys(labels))
        streets = [label for label in labels if re.match(r"^\d{1,6}\s", label)]
        localities = [
            label
            for label in labels
            if re.search(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b", label) and label not in streets
        ]
        if len(labels) == 2 and len(streets) == len(localities) == 1:
            value = streets[0].rstrip(",") + ", " + localities[0]
            if full_address(value):
                add(
                    "address",
                    value,
                    value,
                    scope="Published address parts share the same map destination; verify branch applicability",
                )
    for anchor in soup.select("a[href]"):
        href = unquote(anchor["href"])
        parent = anchor.find_parent(["p", "li", "address", "div"])
        evidence = (parent or anchor).get_text(" ", strip=True)[:2200]
        label = anchor.get_text(" ", strip=True)
        host = (urlsplit(href).hostname or "").lower()
        if (
            host in ("maps.app.goo.gl", "maps.google.com", "www.google.com", "google.com")
            and re.match(r"^\d{1,6}\s", label)
            and re.search(r"\b[A-Z]{2}\s+\d{5}(?:-\d{4})?\b", label)
        ):
            add(
                "address",
                label,
                label,
                scope="Published map-link address; verify branch applicability",
            )
        if href.lower().startswith("mailto:"):
            for match in EMAIL.findall(href.split("?", 1)[0]):
                add("email", match, evidence)
        if href.lower().startswith("tel:") and not phone_is_fax(
            parent or anchor, href[4:].split("?", 1)[0]
        ):
            add("phone", href[4:].split("?", 1)[0], evidence)
    for address in soup.select("address"):
        text = address.get_text(" ", strip=True)
        if re.search(r"\b\d{5}(?:-\d{4})?\b", text) and re.search(r"\b\d+\s+\w+", text):
            add("address", text, text)
    # Footer addresses are often two adjacent paragraphs, without <address> markup.
    # Require an actual street suffix and a complete, adjacent city/state/ZIP line.
    for street in soup.select("p"):
        first = clean(street.get_text(" ", strip=True))
        if not re.fullmatch(
            r"\d{1,6}\s+[A-Za-z0-9 .'-]{2,100}\s+(?:Ave(?:nue)?|St(?:reet)?|Rd|Road|Dr(?:ive)?|Blvd|Boulevard|Ln|Lane|Way|Ct|Court|Pkwy|Parkway)\.?[,]?",
            first,
            re.I,
        ):
            continue
        following = street.find_next_sibling()
        if following is None or following.name != "p":
            continue
        locality = clean(following.get_text(" ", strip=True))
        if not re.fullmatch(
            r"[A-Za-z][A-Za-z .'-]{1,80},?\s+[A-Z]{2}\s+\d{5}(?:-\d{4})?", locality
        ):
            continue
        value = first.rstrip(",") + ", " + locality
        add(
            "address",
            value,
            value,
            scope="Adjacent published street and locality lines; verify branch applicability",
        )
    # Visible text only; don't mine script bundles for unrelated developer contacts.
    phone_contexts = {}
    for node in soup.find_all(string=True):
        line = clean(node)
        for email in published_emails(line):
            start = max(0, line.lower().find(email.lower()) - 150)
            add("email", email, line[start : start + 2200])
        if len(line) > 1600:
            continue
        phones = CONTACT_PHONE.findall(line)
        if not phones:
            continue
        block = node.find_parent(["p", "li", "address", "td", "div"])
        # A table label can be in the neighboring cell ("Fax" | number).
        if block is not None and block.name == "td":
            block = block.find_parent("tr") or block
        # Inspect each shared phone container once, including sibling fax labels.
        key = id(block) if block is not None else id(node)
        if key not in phone_contexts:
            phone_contexts[key] = block.get_text(" ", strip=True) if block is not None else line
        evidence = phone_contexts[key]
        for phone in phones:
            if not phone_is_fax(block if block is not None else node, phone):
                add("phone", phone, evidence)
    unique = {}
    for item in contacts:
        key = (
            item["kind"],
            identity(item["field"], item["value"])
            if item["kind"] in ("phone", "email")
            else item["value"],
            item["entity"],
        )
        unique.setdefault(key, item)
    return list(unique.values()), list({(e["name"], e["address"]): e for e in entities}.values())
