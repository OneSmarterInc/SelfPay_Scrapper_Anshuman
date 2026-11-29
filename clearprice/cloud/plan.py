"""Deterministic URL plans; source record numbers are one-based data ordinals."""

import hashlib
import ipaddress
import json
from pathlib import Path
from urllib.parse import urlsplit

from clearprice.directory.importer import parse_directory

ACTOR = "apify~web-scraper"
ACTOR_ID = "moJRLRc85AitArpNN"
LEGACY_ACTOR_ID = "uOjvyrIcgO59lfC2r"


def digest(value):
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def public_url(value):
    if not isinstance(value, str) or len(value) > 8000:
        raise ValueError("Invalid source URL")
    p = urlsplit(value)
    if p.scheme not in ("http", "https") or not p.hostname or p.username or p.password:
        raise ValueError("Source URLs must be public HTTP(S) URLs without credentials")
    if p.hostname.lower() in ("localhost", "localhost.localdomain") or p.hostname.lower().endswith(
        (".local", ".localhost")
    ):
        raise ValueError("Local source URLs cannot be sent to Apify")
    try:
        address = ipaddress.ip_address(p.hostname)
    except ValueError:
        address = None
    if address and not address.is_global:
        raise ValueError("Private source addresses cannot be sent to Apify")
    return value


def prepare_manifest(csv_path, starts_path, mapping_path, campaign):
    raw = Path(csv_path).read_bytes()
    records = parse_directory(raw.decode("utf-8-sig"))["records"]
    starts = json.loads(Path(starts_path).read_text(encoding="utf-8-sig"))["startUrls"]
    mapping = json.loads(Path(mapping_path).read_text(encoding="utf-8-sig"))
    if len(starts) != len(records):
        raise ValueError("Start-URL entries must match CSV record order and count")
    seen = set()
    entries = []
    for url, numbers in mapping.items():
        public_url(url)
        if not isinstance(numbers, list) or not numbers:
            raise ValueError("Every URL must map to source record numbers")
        owners = []
        for number in numbers:
            if type(number) is not int or not 1 <= number <= len(records) or number in seen:
                raise ValueError("Invalid, repeated, or out-of-range record number")
            if starts[number - 1].get("url") != url:
                raise ValueError("URL mapping does not match the ordered start-URL file")
            seen.add(number)
            row = records[number - 1]
            owners.append(
                dict(
                    record_number=number,
                    record_id=row["id"],
                    source_row=row["source_row"],
                    name=row["name"],
                    city=row["city"],
                    state=row["state"],
                )
            )
        entries.append({"url": url, "records": owners})
    if len(seen) != len(records):
        raise ValueError("Mapping omits source records")
    return dict(
        campaign=campaign,
        source_sha256=hashlib.sha256(raw).hexdigest(),
        source_records=len(records),
        unique_primary_urls=len(entries),
        entries=entries,
    )


def batches(manifest, size=100, pilot_size=None):
    if type(size) is not int or not 1 <= size <= 100:
        raise ValueError("This integration accepts 1–100 URLs per batch")
    entries = manifest["entries"]
    if pilot_size is not None:
        if type(pilot_size) is not int or not 1 <= pilot_size <= size:
            raise ValueError("Invalid pilot size")
        return ([entries[:pilot_size]] if entries else []) + [
            entries[i : i + size] for i in range(pilot_size, len(entries), size)
        ]
    return [entries[i : i + size] for i in range(0, len(entries), size)]
