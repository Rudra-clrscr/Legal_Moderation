# Deploying SVM Astra AI on a Linux server

This sets up the SVM Astra AI **API** on one Ubuntu server (written for Ubuntu 24.04, CPU only, no GPU needed) behind HTTPS, with BONC admin sign-in. The server serves the API endpoints, their Swagger docs (`/docs`), and the web pages: the profile page with resume autofill (`/profile.html`, with its Admin and SQL Sandbox tabs) and the document demo (`/`). The pages ask for a BONC Admin AuthToken, keep it for that browser tab only, and send it with every API call. `DEMO_OPEN=true` lets the pages work without signing in (only requests made from the pages; Swagger and other callers still need a token, but anyone imitating the pages gets the same access). `SERVE_UI=false` in `deploy/.env` turns the pages off, which also ends `DEMO_OPEN`; `/` then redirects to `/docs`.

```
internet ──HTTPS──▶ nginx (:443, Let's Encrypt) ──▶ app container (127.0.0.1:8600) ──▶ ollama container (internal only)
```

- **app**: the FastAPI API with Swagger docs (`backend/Dockerfile`). It includes the Structural Vision Model (SVM) document reader and LibreOffice for `.doc`/`.docx` files.
- **ollama**: runs BONC Astra AI. It has no published port, so only the app can reach it.
- **nginx**: the server's existing nginx, or a new one. The script adds one site and leaves other sites alone.
- **Data**: uploaded documents, the search index and downloaded models live in Docker volumes (`bonc-legal_data`, `bonc-legal_cache`, `bonc-legal_ollama`). Updates keep them.

## What you need first

| | |
|---|---|
| Server | Ubuntu 22.04/24.04 with root (sudo). **About 7 GB of free RAM**, 4+ CPU cores, 20 GB free disk |
| Domain | A DNS **A record** (e.g. `legal.yourcompany.com`) pointing at the server's IP, used by **no other site** on the server. Let's Encrypt needs it before setup. Or share another app's domain under a path: see [Sharing a domain](#sharing-a-domain-with-another-app) |
| Sign-in endpoint | The BONC .NET URL that checks tokens (HTTPS): `getUserDetail` or a verify-admin endpoint. See [Sign-in](#sign-in) |
| Ports | 80 and 443 free, or already used by nginx. If another web server (Apache, Caddy) owns them, the script stops and tells you |

## First install

On the server:

```bash
sudo git clone https://github.com/Rudra-clrscr/Legal_Moderation.git /opt/bonc-legal
cd /opt/bonc-legal
sudo cp deploy/.env.example deploy/.env
sudo nano deploy/.env        # DOMAIN, LEGAL_AUTH_*, LEGAL_CORS_ORIGINS, optional CERTBOT_EMAIL (and APP_PORT if 8600 is taken)
sudo bash deploy/setup.sh
```

`setup.sh` does the following, and is safe to re-run:

1. Checks free RAM, disk, and who uses ports 80/443 and `APP_PORT`.
2. Installs Docker, nginx and certbot if they are missing.
3. Starts Ollama and pulls the model (~2 GB).
4. Builds and starts the app. The first build downloads ~3 GB and can take 10–20 minutes.
5. Adds the nginx site, gets the certificate and turns on the HTTP → HTTPS redirect.

The first document upload also downloads the SVM vision models (~3 GB) into the cache volume, so it is slow once.

## Sharing a domain with another app

If another app on the server already has an nginx site and certificate for your domain (e.g. the moderation API), SVM Astra AI can live under a path of it instead of needing its own name. Set this in `deploy/.env`:

```
DOMAIN=<the shared domain>
URL_PREFIX=/svm
```

Then run `sudo bash deploy/setup.sh`. SVM Astra AI is then at `https://<DOMAIN>/svm/docs` and `https://<DOMAIN>/svm/api/...`, and the other app keeps everything else. The script:

- writes `/etc/nginx/snippets/bonc-legal.conf` (a `location /svm/` block that forwards to SVM Astra AI);
- doesn't request a certificate (the other site's certificate covers the domain);
- doesn't edit the other site. It prints the one line to add to that site's HTTPS (`listen 443`) server block yourself: `include snippets/bonc-legal.conf;`.

After adding the line, run `sudo nginx -t && sudo systemctl reload nginx`, then run `setup.sh` again to check it.

## Sign-in

This app has no login of its own. Users sign in on BONC (the .NET backend, `POST /api/userService/login`) and send the `AuthToken` from that response as `Authorization: Bearer <token>`. The app checks the token with .NET at `LEGAL_AUTH_VERIFY_URL` on each request. `LEGAL_AUTH_STYLE` sets how:

- **`user-detail`** (what BONC staging uses). The app calls .NET's existing `GET /api/userService/getUserDetail?userRowId=<the token's UserRowId>` with the token. It lets the request in only if the record returned is the **same user**, is active, and has one of `LEGAL_AUTH_ADMIN_ROLES` (default `Admin,SuperAdmin`) in `UserRoles`.
- **`verify-admin`**. A purpose-built .NET endpoint, called through [bonc-auth](https://github.com/Shreyansh2025/bonc-auth), that answers `200 {adminId, role, sessionId}`, `401` or `403`.

Either way:

| Answer | Meaning |
|---|---|
| **401** | Missing, invalid, expired or signed-out token, or a deactivated account |
| **403** | Signed in, but not an admin |
| **503** | .NET unreachable, or an unexpected answer. The app blocks access; it never lets a request through |

An accepted token is trusted for `LEGAL_AUTH_CACHE_SECONDS` (default 60) before .NET is asked again, so signing out of BONC takes up to a minute to reach this API.

- `/api/health`, `/docs`, `/redoc` and `/openapi.json` are public. They describe the API but return no data.
- **Swagger:** open `https://<DOMAIN>/docs`, click **Authorize**, paste a BONC admin `AuthToken`, then use **Try it out**.
- **Browser frontends on another domain** (the BONC admin site) need their origin in `LEGAL_CORS_ORIGINS`, e.g. `https://admin.example.com,https://stageadmin.example.com`. Calls from servers (the .NET backend) don't need CORS.

After changing any of these in `deploy/.env`, run `sudo docker compose -f deploy/docker-compose.yml up -d app`.

## Day to day

Run these from `/opt/bonc-legal`:

| Task | Command |
|---|---|
| Update to the latest `main` | `sudo bash deploy/update.sh` |
| Follow the app logs | `sudo docker compose -f deploy/docker-compose.yml logs -f app` |
| Is the resume API being called, and were the profiles saved? Calls to the 2 upload APIs and their 2 check APIs, who called (IP), each upload's save result, CORS blocks | `sudo bash deploy/api-hits.sh` (last 24h; or `2h`, `30m`, `2026-12-12`, `all`). Logs only go back to the last deploy/restart |
| Restart | `sudo docker compose -f deploy/docker-compose.yml restart app` |
| Status | `sudo docker compose -f deploy/docker-compose.yml ps` |
| Stop everything | `sudo docker compose -f deploy/docker-compose.yml down` (keeps the data volumes) |
| Back up documents | `sudo docker run --rm -v bonc-legal_data:/d -v "$PWD":/b alpine tar czf /b/bonc-data-$(date +%F).tgz -C /d .` |

The certificate renews automatically (certbot's systemd timer). Containers restart on their own after a reboot.

## Troubleshooting

- **`LLM not loaded` in the logs / chat returns 503.** Check that Ollama has the model: `sudo docker compose -f deploy/docker-compose.yml exec ollama ollama list`.
- **Everything returns 503 "Authentication service unavailable".** The app can't reach `LEGAL_AUTH_VERIFY_URL`, or .NET answered something unexpected (the reason is in the app logs). Test it from the server: `curl -i -H "Authorization: Bearer <token>" "<url>?userRowId=<id>"`. Check `LEGAL_AUTH_STYLE` matches the endpoint.
- **Out of memory / the container restarts during large PDFs.** The server needs more free RAM, or a swap file (`fallocate -l 8G /swapfile && chmod 600 /swapfile && mkswap /swapfile && swapon /swapfile`, plus an `/etc/fstab` line).
- **Slow answers.** Generation runs on the CPU: resume autofill takes about 1.5 minutes, and the first fields appear after ~10 s. More CPU cores help; more RAM alone does not.
