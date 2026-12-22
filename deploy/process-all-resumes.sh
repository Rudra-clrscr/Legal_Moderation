#!/usr/bin/env bash
# Fill the profiles of every job seeker who uploaded a resume on the BONC profile page: one command,
# run on the server from the copy's folder (production: /opt/bonc-legal-prod).
#
#   sudo bash deploy/process-all-resumes.sh          start (in the background; safe to log out)
#   sudo bash deploy/process-all-resumes.sh status   how far it is (also what plain re-runs show)
#   sudo bash deploy/process-all-resumes.sh stop     stop it (profiles saved so far stay saved)
#   sudo bash deploy/process-all-resumes.sh refill "2026-12-19 17:00" "2026-12-19 23:00"
#        fill again the profiles last saved in that window (UTC, as CandidateProfiles.UpdatedAt stores
#        it), e.g. by an earlier run with older code; profiles edited by their users later are left alone
#   sudo bash deploy/process-all-resumes.sh applications
#        the resumes attached to job applications (JobApplications.ResumeUrl, files on the BONC site)
#        of job seekers who never uploaded one on the profile page, newest application first.
#        Needs LEGAL_JOB_APPLICATION_FILES_URL in deploy/.env (production: https://api.boncnetwork.com)
#        Each filled profile also gets that resume file stored on it, as the profile page stores an upload.
#   sudo bash deploy/process-all-resumes.sh attach
#        only store the job application resumes on the profiles already filled from them (no autofill,
#        a second or so each); "attach --dry-run" only checks the files. Needs, once, as sa:
#        GRANT INSERT ON dbo.CandidateResumes TO <the autofill login>;
#
# It processes the resumes one at a time (about 1.5 min each) in batches of 100, oldest upload first,
# until none is left, skipping profiles users filled or edited themselves after uploading. Resumes
# that fail are listed at the end of the log. If the BONC site, the database or the AI is down for a
# while, it waits and tries those resumes again (5 min, then longer; it ends after 8 tries in a row).
# Running it again later only does what is still left.
# Don't run deploy/update.sh while it works: a restart ends the batch in progress (start it again after).
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
LOG="$REPO_DIR/deploy/process-all-resumes.log"
RUNNER="$REPO_DIR/deploy/process-stored-resumes.py"
[[ $EUID -eq 0 ]] || { echo "Run as root: sudo bash deploy/process-all-resumes.sh ${1:-}" >&2; exit 1; }

running_pid() { pgrep -f "python3 $RUNNER" | head -n1 || true; }

show_status() {
  if [[ ! -f "$LOG" ]]; then echo "Not started yet. Start it with: sudo bash deploy/process-all-resumes.sh"; return; fi
  if [[ -n "$(running_pid)" ]]; then echo "Running (pid $(running_pid)). Latest:"; else echo "Not running. Last run:"; fi
  grep -E "Batch .* (done|cancelled):|failed by reason|Looks like an outage|Still unreachable|Finished|Stopped\.|Nothing left|Stored [0-9]+ resume files" "$LOG" | tail -n 5 | sed 's/^/  /'
  echo "  now: $(tail -n 1 "$LOG")"
  echo "Full log: $LOG   (follow it live: tail -f $LOG)"
}

case "${1:-start}" in
  status)
    show_status ;;
  stop)
    pid="$(running_pid)"
    if [[ -z "$pid" ]]; then echo "Not running."; exit 0; fi
    kill "$pid"
    echo "Stopping (pid $pid): the batch in progress is cancelled; profiles saved so far stay saved."
    echo "Start again later with: sudo bash deploy/process-all-resumes.sh" ;;
  start|refill|applications|attach)
    if [[ -n "$(running_pid)" ]]; then show_status; exit 0; fi
    args=("${@:2}")
    if [[ "${1:-start}" == refill ]]; then
      [[ $# -eq 3 ]] || { echo "Usage: sudo bash deploy/process-all-resumes.sh refill \"FROM UTC\" \"TO UTC\"" >&2; exit 2; }
      args=(--refill-saved-after "$2" --refill-saved-before "$3")
    elif [[ "${1:-start}" == applications ]]; then
      args=(--source job_applications "${@:2}")
    elif [[ "${1:-start}" == attach ]]; then
      args=(--attach "${@:2}")
    fi
    nohup python3 "$RUNNER" "${args[@]}" >>"$LOG" 2>&1 &
    sleep 3
    if [[ -z "$(running_pid)" ]]; then
      echo "It stopped at once. The end of the log says why:"; tail -n 5 "$LOG" | sed 's/^/  /'; exit 1
    fi
    echo "Started in the background (pid $(running_pid)); you can log out."
    echo "  Progress:  sudo bash deploy/process-all-resumes.sh status"
    echo "  Live log:  tail -f $LOG"
    echo "  Stop:      sudo bash deploy/process-all-resumes.sh stop"
    tail -n 2 "$LOG" | sed 's/^/  /' ;;
  *)
    echo "Usage: sudo bash deploy/process-all-resumes.sh [start|status|stop|refill FROM TO|applications|attach]" >&2; exit 2 ;;
esac
