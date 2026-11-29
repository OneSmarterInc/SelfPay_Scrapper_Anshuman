"""Convert validated Excel rows into an Apify plan, retaining shared URL owners."""

from datetime import datetime, timezone

from clearprice.cloud.plan import digest, public_url
from clearprice.directory.workbooks import validate_record


def workbook_manifest(rows, indexed):
    entries = {}
    seen = set()
    for row in rows:
        url = row["url"]
        name = row["name"]
        record_id = row["record_id"]
        label = f"Providers row {row['upload_row']}"
        try:
            public_url(url)
        except ValueError as exc:
            raise ValueError(f"{label}: {exc}") from exc
        record = {}
        if record_id:
            issue = validate_record(row, indexed)
            if issue:
                raise ValueError(f"{label}: {issue}")
            record = indexed[record_id]
        else:
            record_id = "apify-upload-" + digest([name.casefold(), url])[:24]
        if (url, record_id) in seen:
            raise ValueError(f"{label}: this provider and website are already listed.")
        seen.add((url, record_id))
        owner = dict(
            record_id=record_id,
            record_number=len(seen),
            source_row=row["upload_row"],
            name=record.get("name", name),
            city=record.get("city", ""),
            state=record.get("state", ""),
        )
        entries.setdefault(url, {"url": url, "records": []})["records"].append(owner)
    urls = list(entries.values())
    return dict(
        campaign=datetime.now(timezone.utc).strftime("excel-%Y-%m"),
        source_sha256=digest(urls),
        source_records=len(rows),
        unique_primary_urls=len(urls),
        entries=urls,
    )
