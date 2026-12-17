#!/usr/bin/env bash
# Shared helpers for deploy/setup.sh, deploy/update.sh, and deploy/api-hits.sh.

say()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33mWARNING:\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }

# Read KEY=value from deploy/.env without sourcing it (values may hold JSON or special characters).
env_get() {
  local v=""
  if [[ -f "$ENV_FILE" ]]; then
    v="$(grep -E "^$1=" "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"
    v="${v%$'\r'}"
    v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
  fi
  printf '%s' "${v:-${2:-}}"
}

# Sets DEPLOY_ENV (staging|prod), SITE, DEFAULT_APP_PORT, COMPOSE_REL, COMPOSE_FILE, COMPOSE,
# OLLAMA_CONTAINER, and OLLAMA_NETWORK from deploy/.env (or $DEPLOY_ENV when .env is absent).
init_deploy_target() {
  local raw
  raw="$(env_get DEPLOY_ENV "${DEPLOY_ENV:-staging}")"
  raw="$(printf '%s' "$raw" | tr '[:upper:]' '[:lower:]')"
  case "$raw" in
    ""|staging|stage)
      DEPLOY_ENV=staging
      SITE=bonc-legal
      DEFAULT_APP_PORT=8600
      COMPOSE_REL="deploy/docker-compose.yml"
      ;;
    prod|production)
      DEPLOY_ENV=prod
      SITE=bonc-legal-prod
      DEFAULT_APP_PORT=8601
      COMPOSE_REL="deploy/docker-compose.prod.yml"
      ;;
    *)
      die "DEPLOY_ENV must be 'staging' or 'prod' (got '$raw')."
      ;;
  esac
  COMPOSE_FILE="$REPO_DIR/$COMPOSE_REL"
  COMPOSE=(docker compose -f "$COMPOSE_FILE" --env-file "$ENV_FILE")
  OLLAMA_CONTAINER="$(env_get OLLAMA_CONTAINER bonc-legal-ollama-1)"
  OLLAMA_NETWORK="$(env_get OLLAMA_NETWORK bonc-legal_default)"
}

# Guard against a second clone accidentally overwriting staging containers when DEPLOY_ENV is unset.
check_staging_ownership() {
  [[ "$DEPLOY_ENV" == staging ]] || return 0
  command -v docker >/dev/null 2>&1 || return 0
  local owner="" owner_repo=""
  owner="$(docker inspect -f '{{index .Config.Labels "com.docker.compose.project.working_dir"}}' bonc-legal-app-1 2>/dev/null || true)"
  if [[ -n "$owner" ]]; then
    owner_repo="$(cd "$owner/.." 2>/dev/null && pwd || printf '%s' "${owner%/deploy}")"
    if [[ "$owner_repo" != "$REPO_DIR" ]]; then
      die "Staging (bonc-legal) is already running from $owner_repo. To set up or update a production copy here, set DEPLOY_ENV=prod in deploy/.env (see deploy/.env.prod.example)."
    fi
  fi
}

# Verify staging's shared Ollama container/network is running (when prod uses the default shared URL).
ensure_shared_ollama() {
  [[ "$DEPLOY_ENV" == prod ]] || return 0
  local custom_url
  custom_url="$(env_get LEGAL_OLLAMA_BASE_URL)"
  if [[ -n "$custom_url" && "$custom_url" != "http://$OLLAMA_CONTAINER:11434" && "$custom_url" != "http://ollama:11434" ]]; then
    return 0
  fi
  docker network inspect "$OLLAMA_NETWORK" >/dev/null 2>&1 \
    || die "Shared Ollama network '$OLLAMA_NETWORK' does not exist. Start the staging copy first, or set LEGAL_OLLAMA_BASE_URL in deploy/.env."
  local running
  running="$(docker inspect -f '{{.State.Running}}' "$OLLAMA_CONTAINER" 2>/dev/null || true)"
  [[ "$running" == true ]] \
    || die "Staging Ollama container '$OLLAMA_CONTAINER' is not running. Start the staging copy first, or set LEGAL_OLLAMA_BASE_URL in deploy/.env."
}
