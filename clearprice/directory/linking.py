"""Resolve missing scan IDs without guessing branches from a shared domain."""

from copy import deepcopy
from urllib.parse import urlsplit

from clearprice.directory.matching import name_key


def url_key(value):
    parts = urlsplit(value or "")
    return (
        (parts.hostname or "").lower().removeprefix("www."),
        parts.path.rstrip("/") or "/",
        parts.query,
    )


class ScanLinker:
    def __init__(self, records):
        self.hosts = {}
        for record in records:
            for host in {url_key(u)[0] for u in record.get("urls", [])} - {""}:
                self.hosts.setdefault(host, []).append(record)

    def link(self, hospital):
        if hospital.get("record_id"):
            return hospital["record_id"]
        target = url_key(hospital.get("url"))
        candidates = self.hosts.get(target[0], [])
        named = [
            r
            for r in candidates
            if name_key(r.get("name")) and name_key(r.get("name")) == name_key(hospital.get("name"))
        ]
        exact = [r for r in candidates if target in {url_key(u) for u in r.get("urls", [])}]
        # A hostname used as the label is a pasted URL, not a provider identity.
        typed = hospital.get("name", "").lower().removeprefix("www.") == target[0]
        matches = named or (exact if typed and (target[1] != "/" or len(candidates) == 1) else [])
        if len(matches) == 1:
            hospital["record_id"] = matches[0]["id"]
            hospital["record_link_reason"] = (
                "Unique provider name and website" if named else "Unique exact directory URL"
            )
            hospital.pop("record_link_issue", None)
            return hospital["record_id"]
        hospital["record_link_issue"] = (
            "Ambiguous directory match; select a center ID"
            if candidates
            else "No matching directory website; select or import the center"
        )
        return None


def link_saved_job(job, records):
    """Return a repaired copy; retain original observations and their provenance."""
    job = deepcopy(job)
    if job.get("provider") == "document":
        return job
    linker = ScanLinker(records)
    hospitals = job.get("hospitals", [])
    for hospital in hospitals:
        linker.link(hospital)
    for collection in ("contacts", "results", "entities"):
        for item in job.get(collection, []):
            if item.get("record_id"):
                continue
            index = item.get("scan_provider_index")
            matches = (
                [hospitals[index]]
                if isinstance(index, int) and 0 <= index < len(hospitals)
                else [
                    h
                    for h in hospitals
                    if h.get("name") == item.get("hospital")
                    and url_key(h.get("url"))[0] == url_key(item.get("source_url"))[0]
                ]
            )
            if len(matches) == 1 and matches[0].get("record_id"):
                item["record_id"] = matches[0]["record_id"]
                item["record_link_reason"] = matches[0].get(
                    "record_link_reason", "Scan provider ID"
                )
    ids = {h.get("record_id") for h in hospitals}
    prior = {r["id"]: r for r in job.get("baseline_records", [])}
    prior.update({r["id"]: r for r in records if r["id"] in ids and r["id"] not in prior})
    job["baseline_records"] = list(prior.values())
    return job
