#!/usr/bin/env bash
# Update SVM Astra AI (staging or prod copy) to the latest main branch and restart it.
# Run from the repo root (/opt/bonc-legal or /opt/bonc-legal-prod):
#   sudo bash deploy/update.sh
# Uploaded documents and downloaded models live in Docker volumes and are kept.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_DIR="$(cd "$SCRIPT_DIR/.." && pwd)"
ENV_FILE="$REPO_DIR/deploy/.env"
source "$SCRIPT_DIR/_common.sh"

[[ $EUID -eq 0 ]] || die "Run as root: sudo bash deploy/update.sh"
[[ -f "$ENV_FILE" ]] || die "Missing deploy/.env. Copy deploy/.env.example (or deploy/.env.prod.example) to deploy/.env and fill it in."

init_deploy_target
check_staging_ownership

git -C "$REPO_DIR" pull --ff-only
if [[ "$DEPLOY_ENV" == staging ]]; then
  "${COMPOSE[@]}" pull ollama
else
  ensure_shared_ollama
fi
"${COMPOSE[@]}" up -d --build
docker image prune -f >/dev/null

port="$(env_get APP_PORT "$DEFAULT_APP_PORT")"
for _ in $(seq 60); do
  if curl -fsS "http://127.0.0.1:$port/api/health" >/dev/null 2>&1; then
    echo "Updated and healthy ($DEPLOY_ENV, $SITE on 127.0.0.1:$port)."
    exit 0
  fi
  sleep 5
done
"${COMPOSE[@]}" logs --tail 60 app
echo "The app is not healthy after the update. Logs are above." >&2
exit 1
