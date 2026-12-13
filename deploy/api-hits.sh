#!/usr/bin/env bash
# Is the resume API being called? Summarises the app logs: calls per endpoint, every upload,
# finished / failed jobs, database saves, CORS blocks and stored-resumes batches. Run from the repo root:
#   sudo bash deploy/api-hits.sh            # last 24 hours
#   sudo bash deploy/api-hits.sh 2h         # last 2 hours (also 30m, 3d, or a date: 2026-12-12)
#   sudo bash deploy/api-hits.sh all        # everything since the app last started
# Times are shown in IST. Logs start when the app container was last (re)created: every
# deploy/update.sh or restart clears the older ones.
set -euo pipefail

SINCE="${1:-24h}"
REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE=(docker compose -f "$REPO_DIR/deploy/docker-compose.yml" --env-file "$REPO_DIR/deploy/.env")
IST='IST-5:30'   # POSIX TZ for UTC+5:30

LOG="$(mktemp)"; trap 'rm -f "$LOG" "$LOG".*' EXIT
if [[ -n "${API_HITS_LOG:-}" ]]; then          # read a saved log (docker compose logs -t --no-log-prefix)
  cp "$API_HITS_LOG" "$LOG"; started=""
else
  [[ $EUID -eq 0 ]] || { echo "Run as root: sudo bash deploy/api-hits.sh ${1:-}" >&2; exit 1; }
  args=(logs -t --no-log-prefix --no-color)
  [[ "$SINCE" == all ]] || args+=(--since "$SINCE")
  "${COMPOSE[@]}" "${args[@]}" app >"$LOG" 2>&1
  cid="$("${COMPOSE[@]}" ps -q app 2>/dev/null || true)"
  started="$([[ -n "$cid" ]] && docker inspect -f '{{.State.StartedAt}}' "$cid" 2>/dev/null || true)"
fi

# "2026-12-12T11:40:01.123Z<TAB>rest" lines -> "12 Dec 17:10:01  rest" (IST)
ist() {
  local t="$LOG.ist"; cat >"$t"
  [[ -s "$t" ]] || { echo "  (none)"; return; }
  paste -d' ' <(cut -f1 "$t" | TZ="$IST" date -f - '+  %d %b %H:%M:%S') <(cut -f2- "$t")
}

echo "== Resume API calls, $([[ "$SINCE" == all ]] && echo "all logs" || echo "last $SINCE") (times in IST) =="
if [[ -n "$started" ]]; then
  echo "App running since $(TZ="$IST" date -d "$started" '+%d %b %H:%M') IST; nothing older is kept (cleared by the last deploy/restart)."
fi

echo; echo "-- Calls per endpoint (HTTP status: count)"
awk '
  match($0, /"(GET|POST|PUT|PATCH|DELETE|OPTIONS) [^ ]*\/api\/(profile\/(resume-jobs|stored-resumes)|cors-check)[^ ]* HTTP\/[0-9.]+" [0-9]+/) {
    split(substr($0, RSTART + 1, RLENGTH - 1), p, /[" ]+/)      # p[1]=method p[2]=path p[4]=status
    path = p[2]; sub(/\?.*/, "", path); sub(/.*\/api\//, "/api/", path)
    gsub(/resume-jobs\/[^\/]+/, "resume-jobs/{job_id}", path); gsub(/batches\/[^\/]+/, "batches/{batch_id}", path)
    key = sprintf("%-7s %s", p[1], path); n[key " " p[4]]++; keys[key] = 1
  }
  END {
    found = 0
    for (k in keys) { line = sprintf("  %-58s", k); for (s in n) if (index(s, k " ") == 1) line = line "  " substr(s, length(k) + 2) ": " n[s]; print line; found = 1 }
    if (!found) print "  (no calls)"
  }' "$LOG" | sort -k2

echo; echo "-- Uploads (POST /api/profile/resume-jobs). 202 = accepted, 422 = refused (e.g. no user_id)"
awk 'match($0, /"POST [^ ]*\/api\/profile\/resume-jobs[^ \/]* HTTP\/[0-9.]+" [0-9]+/) {
       split(substr($0, RSTART + 1, RLENGTH - 1), p, /[" ]+/)
       ip = $0; sub(/.*INFO: +/, "", ip); sub(/:[0-9]+ - ".*/, "", ip)
       printf "%s\t%s  from %s\n", $1, p[4], ip }' "$LOG" | tail -n 50 | ist

echo; echo "-- Finished jobs (mode=save means the profile was saved; extract = save=false)"
awk '/resume_job [0-9a-f]+ completed in/ {
       id = $0; sub(/.*resume_job /, "", id); sub(/ .*/, "", id)
       secs = $0; sub(/.* completed in /, "", secs); sub(/ .*/, "", secs)
       mode = $0; sub(/.* mode=/, "", mode); sub(/\).*/, "", mode)
       printf "%s\tjob %s  %s  mode=%s\n", $1, id, secs, mode }' "$LOG" | tail -n 50 | ist

echo; echo "-- Failed jobs"
awk '/Resume job [0-9a-f]+ failed/ { ts = $1; sub(/.*Resume job /, "job "); printf "%s\t%s\n", ts, $0 }' "$LOG" | tail -n 30 | ist

echo; echo "-- Saved to the BONC database: $(grep -c 'MSSQL direct DB write finished' "$LOG" || true) writes"

echo; echo "-- Browser calls blocked by CORS (the origin= is the page's address)"
awk '/WARNING app\.cors: CORS / { ts = $1; sub(/.*app\.cors: CORS /, ""); sub(/ Fix: .*/, ""); printf "%s\t%s\n", ts, $0 }' "$LOG" | tail -n 20 | ist

echo; echo "-- Stored-resumes batches"
awk '/resume_batch [0-9a-f]+ / { ts = $1; sub(/.*resume_batch /, "batch "); printf "%s\t%s\n", ts, $0 }' "$LOG" | tail -n 20 | ist

echo; echo "Full log of this period: sudo docker compose -f deploy/docker-compose.yml logs -t --since $([[ "$SINCE" == all ]] && echo 24h || echo "$SINCE") app | less"
