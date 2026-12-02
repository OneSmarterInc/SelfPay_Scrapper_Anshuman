"""Small scan summaries for history views, derived from the saved snapshots."""

import json

from clearprice.storage.checkpoints import revision
from clearprice.storage.snapshots import replace_snapshot


def summarize_job(job):
    hospitals = job.get("hospitals", [])
    return {
        "id": job["id"],
        "created_at": job.get("created_at", ""),
        "status": job.get("status", "interrupted"),
        "provider": job.get("provider", "local"),
        "hospital_count": len(hospitals),
        "hospital_name": hospitals[0].get("name", "") if hospitals else "",
        "prices": len(job.get("results", [])),
        "pages": len(job.get("pages", [])),
    }


def read_summary(path):
    try:
        data = json.loads(path.with_suffix(".summary").read_text(encoding="utf-8"))
        if data["revision"] == revision(path) and data["scan"]["id"] == path.stem:
            return data["scan"]
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


def write_summary(path, summary):
    destination = path.with_suffix(".summary")
    temporary = destination.with_suffix(".summary.tmp")
    temporary.write_text(
        json.dumps({"revision": revision(path), "scan": summary}, ensure_ascii=False),
        encoding="utf-8",
    )
    replace_snapshot(temporary, destination)
