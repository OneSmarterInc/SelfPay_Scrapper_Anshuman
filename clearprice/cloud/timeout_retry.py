"""Use available bulk slots to recover missing results from timed-out runs."""

from clearprice.cloud.discovery import add_batch, document_kind
from clearprice.cloud.followup import covered_urls

ACTIVE = {"submitting", "submission_unknown", "running", "downloading", "billing_pending"}


def next_timeout_retry(ledger, key, rows):
    retries = [batch for batch in rows if batch.get("early_retry_of")]
    if any(batch["state"] in ACTIVE for batch in retries):
        return None
    pending = next((batch for batch in retries if batch["state"] == "pending"), None)
    if pending:
        return pending

    excluded = {
        entry["url"]
        for batch in rows
        if batch.get("early_retry_of") or batch["state"] in ACTIVE | {"pending"}
        for entry in batch["entries"]
    }
    sources = [
        (
            batch,
            [
                entry
                for entry in batch["entries"]
                if entry["url"] not in excluded and not document_kind(entry["url"])
            ],
        )
        for batch in rows
        if batch.get("remote_status") == "TIMED-OUT"
    ]
    if not any(entries for _, entries in sources):
        return None
    saved = covered_urls(ledger, key)
    for original, entries in sources:
        missing = [entry for entry in entries if entry["url"] not in saved][:25]
        if missing:
            batch_id = add_batch(ledger, key, missing, "bulk", early_retry_of=original["id"])
            ledger.event(
                key,
                f"Queued timeout recovery for {len(missing)} URLs from batch {original['position'] + 1}.",
            )
            return next(batch for batch in ledger.list_batches(key) if batch["id"] == batch_id)
    return None
