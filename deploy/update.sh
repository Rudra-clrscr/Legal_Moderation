#!/usr/bin/env bash
# Update SVM Astra AI to the latest main branch and restart it. Run from the repo root:
#   sudo bash deploy/update.sh
# Uploaded documents and downloaded models live in Docker volumes and are kept.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
COMPOSE=(docker compose -f "$REPO_DIR/deploy/docker-compose.yml" --env-file "$REPO_DIR/deploy/.env")
[[ $EUID -eq 0 ]] || { echo "Run as root: sudo bash deploy/update.sh" >&2; exit 1; }

git -C "$REPO_DIR" pull --ff-only
"${COMPOSE[@]}" pull ollama
"${COMPOSE[@]}" up -d --build
docker image prune -f >/dev/null

port="$(grep -E '^APP_PORT=' "$REPO_DIR/deploy/.env" | cut -d= -f2- || true)"
for i in $(seq 60); do
  if curl -fsS "http://127.0.0.1:${port:-8600}/api/health" >/dev/null 2>&1; then echo "Updated and healthy."; exit 0; fi
  sleep 5
done
"${COMPOSE[@]}" logs --tail 60 app
echo "The app is not healthy after the update. Logs are above." >&2
exit 1
