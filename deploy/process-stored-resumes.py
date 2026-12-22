#!/usr/bin/env python3
"""Fill the profiles of every job seeker who uploaded a resume on the BONC profile page.

Runs bulk batches (POST /api/profile/stored-resumes/process) one after another on this server,
until no stored resume is left to do. Each batch takes the next resumes whose profile was not saved
since the upload; profiles users filled or edited themselves are left alone. A resume that fails is
left out of later batches (listed at the end), so it isn't retried every time.

Run it on the server, from the copy's folder (e.g. /opt/bonc-legal-prod), so it keeps going after
you log out:

    sudo nohup python3 deploy/process-stored-resumes.py > ~/stored-resumes.log 2>&1 &
    tail -f ~/stored-resumes.log            # follow it (Ctrl+C stops following, not the run)

Options:
    --batch N       resumes per batch (default 100, at most 500)
    --max N         stop after about N resumes (default: all)
    --dry-run       one batch of --batch resumes, saving nothing: check what would be filled
    --refill-saved-after T --refill-saved-before T
                    fill again the profiles last saved in this window (UTC, as CandidateProfiles.UpdatedAt
                    stores it, e.g. "2026-12-19 17:00"): an earlier run's profiles get the current
                    extraction; profiles edited by their users later are outside the window and left alone
    --source job_applications
                    take the resumes attached to job applications (JobApplications.ResumeUrl, files on
                    the BONC site) of job seekers who never uploaded one on the profile page, newest
                    application first; needs LEGAL_JOB_APPLICATION_FILES_URL in deploy/.env

Stop it:  sudo pkill -f process-stored-resumes.py   (the batch running at that moment is cancelled;
profiles already saved stay saved, and the next run carries on where this one stopped).
Don't deploy (deploy/update.sh) while it runs: a restart ends the batch in progress.
"""

from __future__ import annotations

import argparse
import json
import signal
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

POLL_S = 30
REPO = Path(__file__).resolve().parents[1]


def app_port() -> int:
    env = REPO / "deploy" / ".env"
    for line in env.read_text(encoding="utf-8").splitlines() if env.exists() else []:
        if line.strip().startswith("APP_PORT="):
            return int(line.split("=", 1)[1].strip().strip("'\""))
    return 8600


API = f"http://127.0.0.1:{app_port()}/api/profile/stored-resumes"


def say(msg: str) -> None:
    print(f"{datetime.now():%Y-%m-%d %H:%M:%S}  {msg}", flush=True)


def call(method: str, path: str, body: dict | None = None) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(API + path, data=data, method=method, headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=120) as res:
            return json.loads(res.read() or b"{}")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise SystemExit(f"{method} {path} failed: HTTP {exc.code} {detail}") from None
    except urllib.error.URLError as exc:
        raise SystemExit(f"The app at {API} can't be reached ({exc.reason}). Is it running?") from None


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--batch", type=int, default=100)
    ap.add_argument("--max", type=int, default=0)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--refill-saved-after")
    ap.add_argument("--refill-saved-before")
    ap.add_argument("--source", choices=("profile", "job_applications"), default="profile")
    args = ap.parse_args()
    size = max(1, min(args.batch, 500))

    current: dict = {}

    def stop(*_: object) -> None:
        if current.get("id"):
            say(f"Stopping: cancelling batch {current['id']} (profiles already saved stay saved)")
            try:
                call("DELETE", f"/batches/{current['id']}")
            except SystemExit:
                pass
        sys.exit(1)

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)

    failed: dict[str, str] = {}  # user_id -> file and reason
    totals = {"done": 0, "failed": 0, "skipped": 0}
    refill = {}
    if args.refill_saved_after or args.refill_saved_before:
        if not (args.refill_saved_after and args.refill_saved_before):
            raise SystemExit("Give both --refill-saved-after and --refill-saved-before.")
        refill = {
            "refill_saved_after": args.refill_saved_after.replace(" ", "T"),
            "refill_saved_before": args.refill_saved_before.replace(" ", "T"),
        }
    what = "job application resumes" if args.source == "job_applications" else "stored resumes"
    say(f"Processing {what} via {API}, {size} per batch" + (" (dry run: nothing is saved)" if args.dry_run else "")
        + (f"; refilling profiles saved {args.refill_saved_after} to {args.refill_saved_before} UTC" if refill else ""))
    while True:
        body: dict = {"source": args.source, "limit": size, "save": not args.dry_run, **refill}
        if failed:
            body["exclude_user_ids"] = list(failed)[:1500]
        batch = call("POST", "/process", body)
        queued = batch["counts"].get("queued", 0)
        if not queued:
            say("Nothing left to do: every profile in the window is refilled, or failed before." if refill else
                f"Nothing left to do: every {what[:-1]} is filled, edited by its user, or failed before.")
            break
        current["id"] = batch["batch_id"]
        say(f"Batch {batch['batch_id']}: {queued} resumes to do")
        while batch["status"] == "running":
            time.sleep(POLL_S)
            batch = call("GET", f"/batches/{batch['batch_id']}")
            c = batch["counts"]
            say(f"  {c['done']} done, {c['failed']} failed, {c['processing']} in progress, {c['queued']} waiting  ({batch['seconds'] / 60:.0f} min)")
        current.pop("id", None)
        for item in batch["items"]:
            status = item["item_status"]
            if status == "done" and not args.dry_run and not (item.get("sql") or {}).get("saved"):
                status = "failed"
            if status in totals:
                totals[status] += 1
            if status == "failed":
                err = item.get("error") or {}
                failed[item["user_id"]] = f"{item.get('file_name') or '?'}: {err.get('code', 'NOT_SAVED')} {err.get('message', '')}".strip()
        say(f"Batch {batch['batch_id']} {batch['status']}: {batch['counts']}")
        if batch["status"] != "done" or args.dry_run:
            break
        if args.max and totals["done"] + totals["failed"] >= args.max:
            say(f"Reached --max {args.max}.")
            break
    if args.dry_run:
        say(f"Finished (dry run: nothing saved). Read {totals['done']}, failed {totals['failed']}.")
    else:
        say(f"Finished. Saved {totals['done']}, failed {totals['failed']}.")
    for uid, why in failed.items():
        say(f"  failed  {uid}  {why}")


if __name__ == "__main__":
    main()
