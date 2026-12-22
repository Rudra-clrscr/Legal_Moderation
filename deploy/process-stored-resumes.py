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
                    application first; needs LEGAL_JOB_APPLICATION_FILES_URL in deploy/.env. Before
                    its first batch and after each one, the resumes are also stored on the profiles
                    filled from them (as --attach), so those profiles show the resume
    --attach        only store the job application resumes on the profiles already filled from them
                    (the file, as the profile page stores an upload; no autofill, a second or so each);
                    with --dry-run, only check the files. Needs INSERT on CandidateResumes for the
                    database login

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
ATTACH_PAGE = 20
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


def attach_all(dry_run: bool, failed: dict[str, str]) -> dict[str, int]:
    """Store the job application resumes on every profile filled from one (POST /attach, page by page)."""
    totals = {"attached": 0, "would_attach": 0, "already": 0, "failed": 0}
    after = None
    while True:
        page = call("POST", "/attach", {"limit": ATTACH_PAGE, "dry_run": dry_run, "after_user_id": after})
        for key, n in page["counts"].items():
            totals[key] = totals.get(key, 0) + n
        for item in page["items"]:
            if item["status"] == "failed":
                err = item.get("error") or {}
                failed[item["user_id"]] = f"{item.get('file_name') or '?'}: {err.get('code')} {err.get('message', '')}".strip()
        after = page["next_after_user_id"]
        if page["done"] or not after:
            return totals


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
    ap.add_argument("--attach", action="store_true")
    args = ap.parse_args()
    size = max(1, min(args.batch, 500))

    if args.attach:
        say(f"Storing job application resumes on the profiles filled from them via {API}/attach"
            + (" (dry run: only checking the files)" if args.dry_run else ""))
        attach_failed: dict[str, str] = {}
        t = attach_all(args.dry_run, attach_failed)
        if args.dry_run:
            say(f"Finished (dry run: nothing stored). Would store {t['would_attach']}, failed {t['failed']}.")
        else:
            say(f"Finished. Stored {t['attached']}, already had one {t['already']}, failed {t['failed']}.")
        for uid, why in attach_failed.items():
            say(f"  failed  {uid}  {why}")
        return

    attaching = args.source == "job_applications" and not args.dry_run
    attach_failed: dict[str, str] = {}
    stored = {"n": 0}

    def attach_pass() -> None:
        """Store the resumes on the profiles filled so far; a failure here never stops the run."""
        nonlocal attaching
        if not attaching:
            return
        try:
            t = attach_all(False, attach_failed)
        except SystemExit as exc:
            say(f"Not storing resume files on profiles ({exc}); filling profiles goes on.")
            attaching = False
            return
        stored["n"] += t["attached"]
        if t["attached"] or t["failed"]:
            say(f"Stored {t['attached']} resume files on filled profiles ({t['failed']} could not be stored)")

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
    attach_pass()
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
        attach_pass()
        if batch["status"] != "done" or args.dry_run:
            break
        if args.max and totals["done"] + totals["failed"] >= args.max:
            say(f"Reached --max {args.max}.")
            break
    if args.dry_run:
        say(f"Finished (dry run: nothing saved). Read {totals['done']}, failed {totals['failed']}.")
    else:
        say(f"Finished. Saved {totals['done']}, failed {totals['failed']}."
            + (f" Stored {stored['n']} resume files on filled profiles." if args.source == "job_applications" else ""))
    for uid, why in failed.items():
        say(f"  failed  {uid}  {why}")
    for uid, why in attach_failed.items():
        if uid not in failed:
            say(f"  file not stored  {uid}  {why}")


if __name__ == "__main__":
    main()
