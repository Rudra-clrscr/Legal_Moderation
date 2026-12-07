#!/usr/bin/env bash
# First-time install of SVM Astra AI on an Ubuntu server (tested target: Ubuntu 24.04, CPU only).
#
#   sudo git clone https://github.com/Rudra-clrscr/Legal_Moderation.git /opt/bonc-legal
#   cd /opt/bonc-legal && sudo cp deploy/.env.example deploy/.env && sudo nano deploy/.env
#   sudo bash deploy/setup.sh
#
# It installs Docker / nginx / certbot if missing, starts Ollama and the API (+ Swagger docs, no web
# pages) in Docker (bound to 127.0.0.1), pulls the model, adds an nginx site for $DOMAIN and gets a Let's Encrypt certificate.
# It never stops or edits other nginx sites or containers; it stops instead if something other
# than nginx holds ports 80/443. Safe to re-run.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
ENV_FILE="$REPO_DIR/deploy/.env"
COMPOSE=(docker compose -f "$REPO_DIR/deploy/docker-compose.yml" --env-file "$ENV_FILE")
SITE=bonc-legal

say()  { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
warn() { printf '\033[1;33mWARNING:\033[0m %s\n' "$*"; }
die()  { printf '\033[1;31mERROR:\033[0m %s\n' "$*" >&2; exit 1; }
# Read KEY=value from deploy/.env without sourcing it (values may hold JSON).
env_get() {
  local v
  v="$(grep -E "^$1=" "$ENV_FILE" | tail -n1 | cut -d= -f2- || true)"
  v="${v%\"}"; v="${v#\"}"; v="${v%\'}"; v="${v#\'}"
  printf '%s' "${v:-${2:-}}"
}

[[ $EUID -eq 0 ]] || die "Run as root: sudo bash deploy/setup.sh"
[[ -f "$ENV_FILE" ]] || die "Missing deploy/.env. Copy deploy/.env.example to deploy/.env and fill it in."

DOMAIN="$(env_get DOMAIN)"
EMAIL="$(env_get CERTBOT_EMAIL)"
VERIFY_URL="$(env_get LEGAL_AUTH_VERIFY_URL)"
APP_PORT="$(env_get APP_PORT 8600)"
MODEL="$(env_get OLLAMA_MODEL qwen3.5:2b-q4_K_M)"
MAX_MB="$(env_get LEGAL_MAX_UPLOAD_MB 50)"
PREFIX="$(env_get URL_PREFIX)"; PREFIX="${PREFIX%/}"

[[ -n "$DOMAIN" && "$DOMAIN" != "legal.example.com" ]] || die "Set DOMAIN in deploy/.env"
# The email is optional: Let's Encrypt only uses it for expiry and security notices.
# Renewal is automatic either way. The example placeholder counts as "no email".
if [[ "$EMAIL" == *@example.com ]]; then EMAIL=""; fi
[[ "$VERIFY_URL" == https://* && "$VERIFY_URL" != *bonc-api.example.com* ]] \
  || die "Set LEGAL_AUTH_VERIFY_URL in deploy/.env to the real BONC verify endpoint (https://...)"
[[ "$APP_PORT" =~ ^[0-9]+$ ]] || die "APP_PORT must be a number"
[[ -z "$PREFIX" || "$PREFIX" =~ ^(/[A-Za-z0-9._~-]+)+$ ]] || die "URL_PREFIX must look like /svm (or be empty)"

say "Checking the server"
. /etc/os-release
[[ "${ID:-}" == ubuntu ]] || warn "Written for Ubuntu; this is ${PRETTY_NAME:-unknown}."
cpus="$(nproc)"
avail_mb="$(free -m | awk '/^Mem:/ {print $7}')"
total_mb="$(free -m | awk '/^Mem:/ {print $2}')"
disk_gb="$(df -BG --output=avail "$REPO_DIR" | tail -n1 | tr -dc 0-9)"
echo "CPUs: $cpus | RAM: ${avail_mb} MB free of ${total_mb} MB | Disk free: ${disk_gb} GB"
(( avail_mb >= 7000 )) || warn "About 7 GB of free RAM is needed (BONC Astra AI ~3 GB, SVM vision models ~3-4 GB). With ${avail_mb} MB free, large documents may fail or the server may swap. Consider adding RAM or a swap file."
(( disk_gb >= 20 )) || die "At least 20 GB of free disk is needed (Docker image ~6 GB, models ~5 GB)."
if [[ -f /var/run/reboot-required ]]; then warn "Ubuntu wants a reboot for pending updates. It is safe to continue; reboot later at a quiet time."; fi

port_owner() { ss -Hltnp "sport = :$1" 2>/dev/null | grep -o 'users:(("[^"]*"' | head -n1 | cut -d'"' -f2; }
for p in 80 443; do
  owner="$(port_owner "$p")"
  if [[ -n "$owner" && "$owner" != nginx ]]; then
    die "Port $p is used by '$owner', not nginx. This script only adds a site to nginx; put SVM Astra AI behind '$owner' by hand (proxy to 127.0.0.1:$APP_PORT) or move '$owner' behind nginx."
  fi
done
if ss -Hltn "sport = :$APP_PORT" | grep -q . && ! "${COMPOSE[@]}" ps --status running app 2>/dev/null | grep -q app; then
  die "Port $APP_PORT is already in use on this server. Pick another APP_PORT in deploy/.env."
fi

say "Installing missing packages (Docker, nginx, certbot)"
pkgs=()
docker compose version >/dev/null 2>&1 || pkgs+=(docker.io docker-compose-v2)
command -v nginx >/dev/null || pkgs+=(nginx)
command -v certbot >/dev/null || pkgs+=(certbot python3-certbot-nginx)
dpkg -s python3-certbot-nginx >/dev/null 2>&1 || pkgs+=(python3-certbot-nginx)
if ((${#pkgs[@]})); then
  apt-get update
  DEBIAN_FRONTEND=noninteractive apt-get install -y "${pkgs[@]}"
fi
systemctl enable --now docker nginx

say "Starting Ollama and pulling the model ($MODEL)"
"${COMPOSE[@]}" up -d ollama
for _ in $(seq 60); do
  "${COMPOSE[@]}" exec -T ollama ollama list >/dev/null 2>&1 && break
  sleep 2
done
"${COMPOSE[@]}" exec -T ollama ollama pull "$MODEL"

say "Building and starting the app (the first build downloads ~3 GB and takes a while)"
"${COMPOSE[@]}" up -d --build app
echo -n "Waiting for the app"
for i in $(seq 90); do
  if curl -fsS "http://127.0.0.1:$APP_PORT/api/health" >/dev/null 2>&1; then echo " ready"; break; fi
  (( i == 90 )) && { echo; "${COMPOSE[@]}" logs --tail 60 app; die "The app did not come up. Logs are above."; }
  echo -n "."; sleep 5
done

# nginx sites (other than SVM Astra AI's own) that answer for $DOMAIN.
other_sites_for_domain() {
  local dom_re="${DOMAIN//./[.]}"
  grep -lsE "(^|[[:space:];{])server_name[^;]*[[:space:]]${dom_re}([[:space:]]|;)" \
    /etc/nginx/sites-enabled/* /etc/nginx/conf.d/*.conf 2>/dev/null | grep -v "/$SITE\$" || true
}

if [[ -n "$PREFIX" ]]; then
  # --- Shared domain: SVM Astra AI under https://$DOMAIN$PREFIX/ on another app's nginx site -----
  say "Adding SVM Astra AI under https://$DOMAIN$PREFIX/ (a path of an existing site)"
  host_sites="$(other_sites_for_domain)"
  [[ -n "$host_sites" ]] || die "No nginx site serves $DOMAIN yet. URL_PREFIX puts SVM Astra AI under a path of an existing site; leave URL_PREFIX empty to give SVM Astra AI its own site and certificate."
  mkdir -p /etc/nginx/snippets
  snippet=/etc/nginx/snippets/$SITE.conf
  sed -e "s#__PREFIX__#$PREFIX#g" -e "s/__APP_PORT__/$APP_PORT/g" -e "s/__MAX_BODY__/$((MAX_MB + 5))m/g" \
    "$REPO_DIR/deploy/nginx-bonc-legal-location.conf" > "$snippet"
  if [[ -L "/etc/nginx/sites-enabled/$SITE" ]]; then
    rm -f "/etc/nginx/sites-enabled/$SITE"   # SVM Astra AI's own site from a run without URL_PREFIX
    echo "Removed SVM Astra AI's own nginx site (not used with URL_PREFIX)."
  fi
  if ! grep -qsE "^[[:space:]]*include[[:space:]]+(/etc/nginx/)?snippets/$SITE[.]conf;" /etc/nginx/sites-enabled/*; then
    nginx -t && systemctl reload nginx
    cat <<EOF

One manual step left. Open the site that serves $DOMAIN:

    sudo nano $(echo $host_sites | awk '{print $1}')

Inside its HTTPS server block (the one with "listen 443 ssl" and "server_name $DOMAIN"),
add this line next to the other "location" blocks:

    include snippets/$SITE.conf;

Then run:  sudo nginx -t && sudo systemctl reload nginx
and re-run: sudo bash deploy/setup.sh   (to check it)
EOF
    exit 0
  fi
  nginx -t || die "nginx rejected the configuration. See the error above."
  systemctl reload nginx
  # A reload is graceful: old nginx workers answer for a moment, so give it a few tries.
  ok=""
  for _ in $(seq 10); do
    if curl -fsS --max-time 15 --resolve "$DOMAIN:443:127.0.0.1" "https://$DOMAIN$PREFIX/api/health" >/dev/null 2>&1; then ok=1; break; fi
    sleep 1
  done
  if [[ -n "$ok" ]]; then
    echo "https://$DOMAIN$PREFIX/api/health answers."
  else
    warn "https://$DOMAIN$PREFIX/api/health did not answer. Check that the include line is in the HTTPS (443) server block."
  fi
  say "Done"
  cat <<EOF
SVM Astra AI API is running at https://$DOMAIN$PREFIX/  (the rest of $DOMAIN is untouched)

  Swagger docs:     https://$DOMAIN$PREFIX/docs   (use "Authorize" with a BONC admin token to try calls)
  Health (public):  https://$DOMAIN$PREFIX/api/health
  Every other $PREFIX/api call needs the header  Authorization: Bearer <BONC admin token>

  Logs:     sudo docker compose -f deploy/docker-compose.yml logs -f app
  Update:   sudo bash deploy/update.sh
EOF
  exit 0
fi

say "Adding the nginx site for $DOMAIN"
# Another site already answering for $DOMAIN would get SVM Astra AI's certificate (certbot edits
# whichever site holds the name), and nginx would ignore one of the two. Stop instead.
others="$(other_sites_for_domain)"
if [[ -n "$others" ]]; then
  die "$DOMAIN is already served by another nginx site: $(echo $others). Either set URL_PREFIX=/svm in deploy/.env to put SVM Astra AI under a path of that domain, or give SVM Astra AI its own name (a new DNS A record) in DOMAIN."
fi
conf="/etc/nginx/sites-available/$SITE"
if [[ -f "$conf" ]] && grep -q "ssl_certificate" "$conf"; then
  echo "Site already has HTTPS from an earlier run; leaving it as is."
else
  sed -e "s/__DOMAIN__/$DOMAIN/g" -e "s/__APP_PORT__/$APP_PORT/g" -e "s/__MAX_BODY__/$((MAX_MB + 5))m/g" \
    "$REPO_DIR/deploy/nginx-bonc-legal.conf" > "$conf"
fi
ln -sf "$conf" "/etc/nginx/sites-enabled/$SITE"
if ! nginx -t; then
  rm -f "/etc/nginx/sites-enabled/$SITE"
  die "nginx rejected the new site (other sites are untouched). See the error above."
fi
systemctl reload nginx

say "Getting the HTTPS certificate"
server_ip="$(hostname -I | awk '{print $1}')"
dns_ip="$(getent ahostsv4 "$DOMAIN" | awk 'NR==1 {print $1}')"
if [[ -z "$dns_ip" ]]; then
  die "$DOMAIN has no DNS A record yet. Point it at $server_ip, wait for DNS, then re-run this script."
elif [[ "$dns_ip" != "$server_ip" ]]; then
  warn "$DOMAIN points at $dns_ip, but this server's first address is $server_ip. If that's wrong, certbot will fail."
fi
if [[ -n "$EMAIL" ]]; then
  email_args=(-m "$EMAIL")
else
  email_args=(--register-unsafely-without-email)
  warn "No CERTBOT_EMAIL: no expiry notices will be sent. Renewal is still automatic."
fi
certbot --nginx -d "$DOMAIN" --non-interactive --agree-tos "${email_args[@]}" --redirect --keep-until-expiring

if command -v ufw >/dev/null && ufw status | grep -q "Status: active"; then
  ufw allow 'Nginx Full' >/dev/null && echo "Firewall (ufw): allowed HTTP and HTTPS."
fi

say "Done"
cat <<EOF
SVM Astra AI API is running at https://$DOMAIN

  Swagger docs:     https://$DOMAIN/docs   (use "Authorize" with a BONC admin token to try calls)
  Health (public):  https://$DOMAIN/api/health
  Every other /api call needs the header  Authorization: Bearer <BONC admin token>

  Logs:     sudo docker compose -f deploy/docker-compose.yml logs -f app
  Update:   sudo bash deploy/update.sh
EOF
