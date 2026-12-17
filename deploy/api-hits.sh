#!/usr/bin/env bash
# Is the resume API being called, and did the profiles reach the database? Summarises the app logs for
# the upload APIs and the APIs that check them:
#   POST /api/profile/resume-jobs                    upload one resume (profile page)
#   POST /api/prod/profile/resume-jobs               same, when calling prod on the staging server
#   GET  /api/[prod/]profile/resume-jobs/{job_id}[/events]  check that job
#   POST /api/profile/stored-resumes/process         process stored resumes (staging, backend team)
#   GET  /api/profile/stored-resumes/batches/{id}    check that batch
# Works for either copy (/opt/bonc-legal for staging, /opt/bonc-legal-prod for prod) based on
# DEPLOY_ENV in deploy/.env. Shows who called (IP), every upload with whether it was saved and to
# which database (staging or prod), CORS blocks and stored-resumes batches. Run from the repo root:
#   sudo bash deploy/api-hits.sh            # last 24 hours
#   sudo bash deploy/api-hits.sh 2h         # last 2 hours (also 30m, 3d, or a date: 2026-12-12)
#   sudo bash deploy/api-hits.sh all        # everything since the app last started
# Times are shown in IST. Logs start when the app container was last (re)created: every
# deploy/update.sh or restart clears the older ones.
set -euo pipefail

SINCE="${1:-24h}"
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
ENV_FILE="$REPO_DIR/deploy/.env"
source "$SCRIPT_DIR/_common.sh"
init_deploy_target
IST='IST-5:30'   # POSIX TZ for UTC+5:30

LOG="$(mktemp)"; trap 'rm -f "$LOG" "$LOG".*' EXIT
if [[ -n "${API_HITS_LOG:-}" ]]; then          # read a saved log (docker compose logs -t --no-log-prefix)
  cp "$API_HITS_LOG" "$LOG"; started=""
else
  [[ $EUID -eq 0 ]] || { echo "Run as root: sudo bash deploy/api-hits.sh ${1:-}" >&2; exit 1; }
  [[ -f "$ENV_FILE" ]] || die "Missing deploy/.env in $REPO_DIR/deploy."
  args=(logs -t --no-log-prefix --no-color)
  [[ "$SINCE" == all ]] || args+=(--since "$SINCE")
  "${COMPOSE[@]}" "${args[@]}" app >"$LOG" 2>&1
  cid="$("${COMPOSE[@]}" ps -q app 2>/dev/null || true)"
  started="$([[ -n "$cid" ]] && docker inspect -f '{{.State.StartedAt}}' "$cid" 2>/dev/null || true)"
fi

# Access-log lines of these APIs, as "<ts> <ip> <METHOD> <api> <status>" (api: path without
# prefix/query, ids replaced). Other calls (health, docs, admin...) are left out.
awk '
  match($0, /"(GET|POST) [^ ]*\/api\/(prod\/)?profile\/(resume-jobs|stored-resumes)[^ ]* HTTP\/[0-9.]+" [0-9]+/) {
    split(substr($0, RSTART + 1, RLENGTH - 1), p, /[" ]+/)      # p[1]=method p[2]=path p[4]=status
    path = p[2]; sub(/\?.*/, "", path); sub(/.*\/api\//, "/api/", path)
    gsub(/resume-jobs\/[^\/]+/, "resume-jobs/{job_id}", path); gsub(/batches\/[^\/]+/, "batches/{batch_id}", path)
    base = path; sub(/^\/api\/prod\//, "/api/", base)        # the prod copy has the same resume-jobs APIs
    ok = (p[1] == "POST" && (base == "/api/profile/resume-jobs" || path == "/api/profile/stored-resumes/process")) ||
         (p[1] == "GET" && (base == "/api/profile/resume-jobs/{job_id}" || base == "/api/profile/resume-jobs/{job_id}/events" ||
                            path == "/api/profile/stored-resumes/batches/{batch_id}"))
    if (!ok) next
    ip = $0; sub(/.*INFO: +/, "", ip); sub(/:[0-9]+ - ".*/, "", ip)
    print $1, ip, p[1], path, p[4]
  }' "$LOG" >"$LOG.calls"

# "2026-12-12T11:40:01.123Z<TAB>rest" lines -> "12 Dec 17:10:01  rest" (IST)
ist() {
  local t="$LOG.ist"; cat >"$t"
  [[ -s "$t" ]] || { echo "  (none)"; return; }
  paste -d' ' <(cut -f1 "$t" | TZ="$IST" date -f - '+  %d %b %H:%M:%S') <(cut -f2- "$t")
}

echo "== Resume API calls ($DEPLOY_ENV, $SITE), $([[ "$SINCE" == all ]] && echo "all logs" || echo "last $SINCE") (times in IST) =="
if [[ -n "$started" ]]; then
  echo "App running since $(TZ="$IST" date -d "$started" '+%d %b %H:%M') IST; nothing older is kept (cleared by the last deploy/restart)."
fi

echo; echo "-- Calls per API (HTTP status: count). 202 = accepted, 200 = answered, 4xx = refused, 5xx = server error"
awk '{ key = sprintf("%-4s %s", $3, $4); n[key " " $5]++; keys[key] = 1; any = 1 }
     END { for (k in keys) { line = sprintf("  %-57s", k); for (s in n) if (index(s, k " ") == 1) line = line "  " substr(s, length(k) + 2) ": " n[s]; print line }
           if (!any) print "  (no calls)" }' "$LOG.calls" | sort -k2,2 -k1,1r

echo; echo "-- Who called (IP), with the time of their last call"
awk '{ calls[$2]++; last[$2] = $1
       if ($3 == "POST" && $4 == "/api/profile/resume-jobs") up[$2]++
       if ($3 == "POST" && $4 == "/api/prod/profile/resume-jobs") prod[$2]++
       if ($3 == "POST" && $4 == "/api/profile/stored-resumes/process") bat[$2]++
       if ($3 == "GET") chk[$2]++ }
     END { for (ip in calls) printf "%s\t%-40s uploads: %-4d prod uploads: %-4d stored-resumes batches: %-3d checks: %d\n", last[ip], ip, up[ip], prod[ip], bat[ip], chk[ip] }' "$LOG.calls" \
  | sort | ist

echo; echo "-- Upload calls (POST). 202 = accepted; 422 = refused before any job (e.g. no user_id)"
awk '$3 == "POST" { printf "%s\t%s  %-43s from %s\n", $1, $5, $4, $2 }' "$LOG.calls" | tail -n 50 | ist

DEFAULT_DB="staging"
[[ "$DEPLOY_ENV" != prod ]] || DEFAULT_DB="PROD"

echo; echo "-- Was each accepted resume saved to the BONC database?"
awk -v default_db="$DEFAULT_DB" '
  function jobid(s) { sub(/.*esume[_ ]job /, "", s); sub(/ .*/, "", s); return s }
  /resume_job [0-9a-f]+ accepted from / {
    id = jobid($0); t[id] = $1
    ip = $0; sub(/.* accepted from /, "", ip); sub(/ .*/, "", ip); who[id] = ip
    src[id] = ($0 ~ /stored resume/) ? "stored resume" : "upload"
    if ($0 ~ / db=prod/) db[id] = "PROD"
    else if ($0 ~ / db=staging/) db[id] = default_db
    if (!(id in res)) res[id] = "not finished yet (still queued/running, or the app restarted)"
  }
  /resume_job [0-9a-f]+ completed in / {
    id = jobid($0); if (!(id in t)) { t[id] = $1; src[id] = "job" }
    mode = $0; sub(/.* mode=/, "", mode); sub(/[ )].*/, "", mode)
    if ($0 ~ / db=prod/) db[id] = "PROD"
    else if ($0 ~ / db=staging/) db[id] = default_db
    if (!(id in who) && $0 ~ / ip=/) { ip = $0; sub(/.* ip=/, "", ip); sub(/\).*/, "", ip); who[id] = ip }
    saved = (mode == "save")
    if ($0 ~ / db_saved=/) { d = $0; sub(/.* db_saved=/, "", d); sub(/[ )].*/, "", d); saved = (d == "True") }
    secs = $0; sub(/.* completed in /, "", secs); sub(/ .*/, "", secs)
    target_db = (id in db) ? db[id] : default_db
    if (saved) res[id] = "SAVED to the " ((target_db == "PROD") ? "PRODUCTION" : "staging") " database (" secs ")"
    else if (mode == "extract") res[id] = "read only, not saved: save=false (" secs ")"
    else if (mode == "sandbox") res[id] = "saved to the TEST sandbox, not BONC (" secs ")"
    else res[id] = "NOT saved: mode=" mode " (" secs ")"
  }
  /Resume job [0-9a-f]+ failed/ {
    id = jobid($0); if (!(id in t)) { t[id] = $1; src[id] = "job" }
    msg = $0; sub(/.*Resume job [0-9a-f]+ /, "", msg)
    if (!(id in who) && msg ~ /\(ip=/) { ip = msg; sub(/.*\(ip=/, "", ip); sub(/\).*/, "", ip); who[id] = ip }
    sub(/ \(ip=[^)]*\)$/, "", msg); res[id] = "NOT saved: " msg
  }
  END {
    for (id in t) {
      target_db = (id in db) ? db[id] : default_db
      printf "%s\t%-13s %-7s from %-16s job %s  %s\n", t[id], src[id], target_db, (id in who) ? who[id] : "?", id, res[id]
    }
  }' "$LOG" \
  | sort | tail -n 50 | ist
echo "-- Database writes confirmed by the database: $(grep -c 'MSSQL direct DB write finished' "$LOG" || true)"

echo; echo "-- Browser calls blocked by CORS (origin= is the page's address, ip= the caller)"
awk '/WARNING app\.cors: CORS / { ts = $1; sub(/.*app\.cors: CORS /, ""); sub(/ Fix: .*/, ""); printf "%s\t%s\n", ts, $0 }' "$LOG" | tail -n 20 | ist

echo; echo "-- Stored-resumes batches"
awk '/resume_batch [0-9a-f]+ / { ts = $1; sub(/.*resume_batch /, "batch "); printf "%s\t%s\n", ts, $0 }' "$LOG" | tail -n 20 | ist

echo; echo "Full log of this period: sudo docker compose -f $COMPOSE_REL logs -t --since $([[ "$SINCE" == all ]] && echo 24h || echo "$SINCE") app | less"
