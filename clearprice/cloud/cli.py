"""Local Apify control: preparation is free; paid submission requires explicit flags."""

import argparse
import json
import sys
import time
from datetime import datetime
from pathlib import Path

from clearprice.cloud.actor import input_payload
from clearprice.cloud.adapter import import_job, save_import
from clearprice.cloud.client import Client, settings
from clearprice.cloud.plan import prepare_manifest
from clearprice.cloud.runner import Runner
from clearprice.cloud.store import Ledger, RunnerLock
from clearprice.directory.store import Store
from clearprice.paths import PROJECT_ROOT

ROOT = PROJECT_ROOT


def parser():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--data-dir", type=Path, default=ROOT / "data")
    commands = p.add_subparsers(dest="command", required=True)
    prep = commands.add_parser("prepare")
    prep.add_argument("--csv", required=True, type=Path)
    prep.add_argument("--starts", required=True, type=Path)
    prep.add_argument("--mapping", required=True, type=Path)
    prep.add_argument("--campaign", default=datetime.now().strftime("%Y-%m"))
    commands.add_parser("inspect")
    for name in ("status", "run", "watch", "approve-pilot", "attach", "import", "enable-discovery"):
        sub = commands.add_parser(name)
        sub.add_argument("--job", required=True)
        if name in ("run", "watch"):
            sub.add_argument("--phase", choices=["pilot", "bulk"], default="pilot")
            sub.add_argument("--once", action="store_true")
        if name == "run":
            sub.add_argument("--approve-paid", action="store_true")
        if name == "approve-pilot":
            sub.add_argument("--confirm-quality", action="store_true")
            sub.add_argument("--confirm-billing", action="store_true")
        if name == "attach":
            sub.add_argument("--batch", required=True)
            sub.add_argument("--run-id", required=True)
    return p


def main(argv=None):
    args = parser().parse_args(argv)
    cfg = settings(ROOT)
    ledger = Ledger(args.data_dir)
    if args.command == "enable-discovery":
        from clearprice.cloud.discovery import advance, enable

        with RunnerLock(ledger.folder):
            enable(ledger, args.job)
            advance(ledger, args.job, "pilot", allow_schedule=False)
        print(
            "Discovery enabled; saved outputs retained. No paid calls. Run and review the discovery pilot before bulk."
        )
        return
    if args.command == "status":
        print(json.dumps(ledger.summary(args.job), indent=2))
        return
    if args.command == "approve-pilot":
        if not args.confirm_quality or not args.confirm_billing:
            raise ValueError("Explicit quality and billing confirmations are required")
        with RunnerLock(ledger.folder):
            first = ledger.list_batches(args.job)[0]
            job = ledger.job(args.job)
            if job.get("crawl_mode") and not job.get("crawl_pilot_complete"):
                raise ValueError("Complete the discovery pilot first")
            if (
                first["state"] != "downloaded"
                or first["actual"] is None
                or not first.get("item_count")
            ):
                raise ValueError(
                    "Pilot must finish, download output, and have reported billing before approval"
                )
            ledger.update_job(args.job, pilot_approved=True)
            ledger.event(args.job, "Operator approved pilot output quality and actual billing")
        print(
            "Pilot approved locally. Bulk submission still requires run --phase bulk --approve-paid."
        )
        return
    if args.command == "import":
        with RunnerLock(ledger.folder):
            path = args.data_dir / ("apify-" + args.job + ".json")
            old = json.loads(path.read_text(encoding="utf-8")) if path.exists() else None
            job = import_job(ledger, args.job, Store(args.data_dir), old)
            save_import(args.data_dir, job)
        print(
            json.dumps(
                {
                    "scan_id": job["id"],
                    "quality": job["apify_quality"],
                    "note": "Use portal import endpoint to refresh a running portal; otherwise visible after server restart.",
                },
                indent=2,
            )
        )
        return
    if args.command == "run" and not args.approve_paid:
        raise ValueError(
            "No paid call made. Add --approve-paid only after approving this pilot or bulk execution."
        )
    client = Client()
    try:
        if args.command in ("inspect", "prepare"):
            snapshot = client.inspect()
            if args.command == "inspect":
                print(json.dumps(snapshot, indent=2))
                return
            manifest = prepare_manifest(args.csv, args.starts, args.mapping, args.campaign)
            key = ledger.prepare(manifest, snapshot, cfg)
            folder = ledger.folder / key
            folder.mkdir(exist_ok=True)
            (folder / "manifest.json").write_text(
                json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8"
            )
            first = ledger.list_batches(key)[0]
            (folder / "pilot-input.json").write_text(
                json.dumps(input_payload([e["url"] for e in first["entries"]], snapshot), indent=2),
                encoding="utf-8",
            )
            (folder / "schema-pricing.json").write_text(
                json.dumps(snapshot, indent=2), encoding="utf-8"
            )
            print(
                json.dumps(
                    {
                        "job_id": key,
                        "records": manifest["source_records"],
                        "unique_primary_urls": manifest["unique_primary_urls"],
                        "batches": len(ledger.list_batches(key)),
                        "pilot_urls": len(first["entries"]),
                        "pilot_charge_cap_usd": cfg["run_cap"] / 1000000,
                        "paid_runs_started": 0,
                        "folder": str(folder),
                    },
                    indent=2,
                )
            )
            return
        runner = Runner(ledger, client)
        with RunnerLock(ledger.folder):
            if args.command == "attach":
                runner.attach(args.job, args.batch, args.run_id)
                print("Existing run attached. No submission made.")
                return
            if args.command == "run":
                runner.preflight(args.job, args.phase)
            while True:
                more = runner.tick(args.job, args.phase, allow_submit=args.command == "run")
                summary = ledger.summary(args.job)
                print(
                    json.dumps({k: summary[k] for k in ("id", "status", "counts", "money")}),
                    flush=True,
                )
                if args.once or not more:
                    break
                time.sleep(5)
    finally:
        client.close()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print(
            "Scheduling stopped. Existing remote runs may continue within their reserved charge caps. Resume using the same job ID."
        )
        sys.exit(130)
    except Exception as exc:
        # Transport errors are sanitized by the client; never print token-bearing headers.
        print("Error: " + str(exc), file=sys.stderr)
        sys.exit(1)
