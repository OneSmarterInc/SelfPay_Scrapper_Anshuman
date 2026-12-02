"""Focused pricing/contact discovery, with explicit coverage limits rather than false absence."""

import re
from urllib.parse import unquote, urlsplit

MAX_PAGES = 32
EMAIL_FOLLOWUP_PAGES = 12
MAX_DEPTH = 3
MAX_SITEMAPS = 6
MAX_OCR_PAGES = 4

PRICE = re.compile(
    r"\b(?:prices?|pricing|tariffs?|charges?|costs?|cash|rates?|billing|transparency|"
    r"payments?|financing|financial|fees?|cms hpt|standardcharges|specials?|promotions?)\b|"
    r"self[ -]?pay|discounted.?cash|standard.?charges",
    re.IGNORECASE,
)
CONTACT = re.compile(
    r"\b(?:contacts?|locations?|facilities|centers?|centres|directions|hours|scheduling|appointments?|email|medical records|patient relations|patient support|release of information)\b|find us",
    re.IGNORECASE,
)
ABOUT = re.compile(r"\babout\b|who we are", re.IGNORECASE)
NAVIGATION = re.compile(
    r"\b(?:patients?|services?|imaging|radiology|insurance|faq|mri|mra|ct|ultrasound|"
    r"mammography|mammogram|x ray|screening|referral|referring|forms?)\b",
    re.IGNORECASE,
)
UNRELATED = re.compile(
    r"\b(?:chna|community health needs? assessments?|community benefit|annual reports?|"
    r"impact reports?|careers?|jobs?|employment|donate|donation|fundraising|foundation|"
    r"testimonials?|patient stories|privacy|cookies?|terms of use|press releases?|"
    r"newsroom|events?|our team|leadership|board of|staff biography)\b|"
    r"(?:^|/)(?:news|blog|doctors|physicians|our-team)(?:/|$)|"
    r"(?:reportonlinefinal|community.health.needs.assessment|chna.updated)",
    re.IGNORECASE,
)


def text(url, label=""):
    return re.sub(r"[-_+]+", " ", unquote(urlsplit(url).path)) + " " + label


def priority(url, label=""):
    value = text(url, label)
    if PRICE.search(value):
        return 0
    if CONTACT.search(value):
        return 1
    if re.search(
        r"\b(?:mri|mra|ct scan|ultrasound|mammography|mammogram|x ray)\b",
        value,
        re.IGNORECASE,
    ):
        return 0
    if ABOUT.search(value):
        return 2
    return 3 if NAVIGATION.search(value) else 4


def unrelated(value):
    # Generic mentions of billing in a report do not turn the report into a price list.
    if re.search(
        r"chna|community.health.needs?.assessment|annual.report|impact.report|reportonlinefinal|privacy|cookies?|testimonials?|patient.stories",
        value,
        re.IGNORECASE,
    ):
        return True
    explicit = re.search(
        r"self[ -]?pay (?:prices?|pricing|rates?|fees?)|cash (?:prices?|rates?|fees?)|price list|fee schedule",
        value,
        re.IGNORECASE,
    )
    referral = re.search(r"referral|referring|order form", value, re.IGNORECASE)
    return bool(UNRELATED.search(value)) and not (explicit or referral)


def sibling_branch(url, seed):
    def branch(u):
        match = re.search(
            r"/(locations?|facilities|hospitals?|centers?)/([^/]+)",
            urlsplit(u).path,
            re.IGNORECASE,
        )
        return (match[1].lower(), match[2].lower()) if match else None

    a, b = branch(url), branch(seed)
    return bool(a and b and a[0] == b[0] and a[1] != b[1])


def skip_reason(url, label="", *, seed="", depth=0):
    value = text(url, label)
    if unrelated(value):
        return "Unrelated report, biography, news or administrative page"
    if seed and sibling_branch(url, seed):
        return "Different branch page; keep the requested facility scope"
    if url == seed or depth == 0:
        return ""
    if depth > MAX_DEPTH and priority(url, label) > 1:
        return "Focused discovery depth reached"
    if re.search(r"\.pdf(?:$|\?)", url, re.IGNORECASE):
        if not (
            PRICE.search(value)
            or CONTACT.search(value)
            or re.search(r"referral|referring|order form", value, re.IGNORECASE)
        ):
            return "PDF has no pricing or contact purpose"
    elif priority(url, label) == 4:
        return "No pricing, contact or supporting navigation purpose"
    return ""


def unrelated_pdf(title, first_text):
    return unrelated(title + " " + first_text[:1200])


def needs_ocr(characters, has_images, has_rows, page_text, document_context):
    return not has_rows and (
        characters < 80
        or (has_images and not has_rows and bool(PRICE.search(page_text) or document_context))
    )


def defer(hospital, queue, routes, reason):
    """Keep skipped checkpoint/frontier routes available for a later targeted pass."""
    retained = hospital.setdefault("focused_deferred_routes", [])
    known = {row["url"] for row in retained}
    for _, depth, url in queue:
        if url not in known:
            retained.append(
                {
                    "url": url,
                    "depth": depth,
                    "reason": reason,
                    "crawl_route": routes.get(url, []),
                }
            )
            known.add(url)


def qualify_saved(job):
    """Retain older report observations without promoting them as ordinary branch evidence."""
    note = "Non-pricing report source; original observation retained for manual scope review"
    for collection, field in (("results", "extraction_issues"), ("contacts", "scope_issues")):
        for row in job.get(collection, []):
            if row.get("review") == "accepted" or not unrelated(text(row.get("source_url", ""))):
                continue
            issues = row.setdefault(field, [])
            if note not in issues:
                issues.append(note)
