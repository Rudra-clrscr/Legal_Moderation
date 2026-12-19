# Production resume autofill: `boncaiprodapi.boncnetwork.com`

Resume autofill for **www.boncnetwork.com**: a job seeker uploads a resume, the AI reads it, and their profile is filled and saved to the BONC **production** database.

Production has its own address, a separate copy of the AI service with production settings. Its paths are exactly the same as staging's; only the base URL differs.

[Back to the overview](README.md) · All profile endpoints: [Profile endpoints](profile-endpoints.md) · Swagger: https://boncaiprodapi.boncnetwork.com/svm/docs (section **BONC Profile**)

## Which address for which site

| Site | Base URL | Saves to |
|---|---|---|
| **www.boncnetwork.com** (production) | `https://boncaiprodapi.boncnetwork.com/svm` | Production database (`RN_BoncNetwork_Prod`) |
| stage.boncnetwork.com (staging) | `https://boncaistageapi.boncnetwork.com/svm` | Staging database (`RN_BoncNetwork_Staging`) |

The endpoints, the same on both:

| Method | Path | What it does |
|---|---|---|
| POST | `/api/profile/resume-jobs` | Upload one resume. Answers at once with a `job_id`; the server reads the resume and saves the profile in the background |
| GET | `/api/profile/resume-jobs/{job_id}` | The job's status and the profile so far (poll this) |
| GET | `/api/profile/resume-jobs/{job_id}/events` | The same job live: fields arrive while the AI writes them (Server-Sent Events) |
| DELETE | `/api/profile/resume-jobs/{job_id}` | Cancel the job |

So the production upload is `POST https://boncaiprodapi.boncnetwork.com/svm/api/profile/resume-jobs`. The only change in the frontend between environments is the base URL.

**Sign-in:** none for now. These endpoints are open, like the staging ones.

**From a browser:** CORS allows www.boncnetwork.com, so the page can call them directly. Calls from a server (the .NET backend) don't need CORS.

**Health check (public):** `GET https://boncaiprodapi.boncnetwork.com/svm/api/health`.

## 1. Upload the resume

`POST /api/profile/resume-jobs`, as `multipart/form-data`:

| Field | Required | What it is |
|---|---|---|
| `file` | yes | The resume: PDF, Word (`.doc`, `.docx`) or an image (PNG, JPEG, TIFF, WEBP, BMP), up to 10 MB |
| `user_id` | **yes**, unless `save=false` | The job seeker's **production** `UserRowId` (UUID). The profile is saved to this user |
| `save` | no | `true` / `false`. Defaults to `true` when `user_id` is sent. `false` = only read the resume and return the profile; nothing is written |
| `primary_phone_number` | no | The number the user registered with, so it isn't also filled in as their alternate number |

The answer comes at once: `202 Accepted`, with the job.

```json
{
  "job_id": "3f2b0c6e9a514d8e8f1c2b7a6d5e4f30",
  "file_name": "resume.pdf",
  "status": "queued",
  "stage": "queued",
  "outcome": {
    "code": "WILL_SAVE",
    "message": "Resume accepted. When it has been read, the profile is saved to BONC user 11111111-2222-3333-4444-555555555555."
  },
  "ahead": 0,
  "save_requested": true,
  "created_at": 1796000000.0,
  "finished_at": null,
  "seconds": 0.0,
  "partial": false,
  "profile": null,
  "sql": null,
  "error": null
}
```

**`user_id` must be the production one.** A user's `UserRowId` on staging is not their id in production. With a staging id, or any id with no production user, the job fails at `saving` with `USER_NOT_FOUND`, and nothing is written.

## 2. Follow the job

Use either of these. Both are safe to call again at any time, for example after the page reloads.

**Poll** `GET /api/profile/resume-jobs/{job_id}` every 2–3 seconds until `status` is `done`, `failed` or `cancelled`.

| Field | Meaning |
|---|---|
| `status` | `queued` → `running` → `done` / `failed` / `cancelled` |
| `stage` | `queued`, `warming` (AI loading), `reading`, `extracting` (AI writing), `saving` |
| `ahead` | How many resumes are before this one |
| `outcome` | `{code, message}`: what will happen, or what happened, to the profile (see below) |
| `profile` | While running: the fields finished so far (`partial: true`). When done: the full profile |
| `sql` | The save result, e.g. `{"saved": true, "target": "database", ...}` |
| `error` | `{code, message, status, stage}` when it failed |

When `status` is `done` and `outcome.code` is `SAVED`, the profile is already in the production database, so the page can reload it from there.

**Or watch it live** with `GET /api/profile/resume-jobs/{job_id}/events`:

| Event | Data | What to do |
|---|---|---|
| `stage` | `{"stage": "extracting", "ahead": 0}` | Show the status |
| `partial` | The fields finished so far | Fill the form from it (sent many times) |
| `result` | The full profile | Reading is done. Sent before the save |
| `saved` | `{"_sql": {...}}` | The save result |
| `error` | `{code, message, status, stage}` | It failed; the stream ends |

Lines starting with `:` are keep-alives; ignore them. The stream ends when the job ends.

Jobs are kept for 1 hour after they end. After that, or for an unknown id, the answer is `404 JOB_NOT_FOUND`.

**A job belongs to the address it was uploaded to.** Check a production job on `boncaiprodapi`. On `boncaistageapi` it is `404 JOB_NOT_FOUND`, and the other way round.

## 3. Check the outcome

Check `outcome.code`, not the message text.

| `outcome.code` when the job ends | Meaning |
|---|---|
| `SAVED` | The profile is saved to the production user |
| `EXTRACT_ONLY` | Sent with `save=false`: the profile is in the answer, nothing was saved |
| `SAVE_FAILED` | The resume was read (the `profile` is there), but the save failed. `error.code` says why, e.g. `USER_NOT_FOUND` |
| `JOB_FAILED` | The resume couldn't be read, so nothing was saved. e.g. `DOCUMENT_UNREADABLE` |
| `NOT_SAVED` | Read, but the database did not confirm the save (rare) |
| `CANCELLED` | Cancelled before it finished; nothing was saved |

While the job runs, `outcome.code` is `WILL_SAVE` (it will save) or `EXTRACT_ONLY`.

**Errors before a job starts** (no `job_id`):

| HTTP | `error.code` | Why |
|---|---|---|
| 413 | `FILE_TOO_LARGE` | Over 10 MB |
| 415 | `UNSUPPORTED_FILE_TYPE` | Not a PDF, Word file or image |
| 422 | `DOCUMENT_UNREADABLE` | Empty file |
| 422 | `USER_ID_REQUIRED` | No `user_id`, and no `save=false` |
| 503 | `SERVER_BUSY` | 20 resumes already waiting; try again in a few minutes |

Errors look like `{"error": {"code": "...", "message": "...", "details": {...}}}`.

## What a save changes

A save **replaces the sections that come from the resume**. Sections the new resume doesn't have are emptied, so an old resume's details don't stay behind.

| Replaced by every save (emptied when the resume has none) | Never emptied (only changed when the resume has a value) |
|---|---|
| Experience, education, skills, certifications, languages, social links | First / middle / last name |
| Total experience, current company, current designation | Phone and alternate phone |
| Tools, industries, sub-domains, key outcomes, LinkedIn URL | Email, date of birth |
| | Bio / about, tag line, address |

Old experience and education rows are only marked deleted (`IsDeleted = 1`). Skills, languages, certifications and social links are deleted and rewritten.

**Speed:** production and staging share one AI model on the server, which handles one resume at a time, so their uploads take turns. A resume usually takes 20–90 seconds, depending on its length and whether it is a scan.

## Examples

**curl: read only (nothing is saved).** A safe first test:
```bash
BASE=https://boncaiprodapi.boncnetwork.com/svm
curl -s -X POST "$BASE/api/profile/resume-jobs" -F "file=@resume.pdf" -F "save=false"
# then, with the job_id from the answer:
curl -s "$BASE/api/profile/resume-jobs/<job_id>"
```

**curl: read and save** to a production user:
```bash
curl -s -X POST "$BASE/api/profile/resume-jobs" \
  -F "file=@resume.pdf" -F "user_id=<production UserRowId>"
```

**JavaScript: upload and poll** (www.boncnetwork.com):
```js
// Production; on stage.boncnetwork.com use https://boncaistageapi.boncnetwork.com/svm
const BASE = 'https://boncaiprodapi.boncnetwork.com/svm';

async function autofillFromResume(file, userRowId) {
  const form = new FormData();
  form.append('file', file);
  form.append('user_id', userRowId);           // the signed-in user's production UserRowId

  const start = await fetch(`${BASE}/api/profile/resume-jobs`, { method: 'POST', body: form });
  let job = await start.json();
  if (!start.ok) throw new Error(job.error?.message || `Upload failed (${start.status})`);

  while (!['done', 'failed', 'cancelled'].includes(job.status)) {
    await new Promise(r => setTimeout(r, 2500));
    job = await (await fetch(`${BASE}/api/profile/resume-jobs/${job.job_id}`)).json();
    // job.profile holds the fields finished so far: fill the form from it if you like
  }
  if (job.outcome.code !== 'SAVED') throw new Error(job.outcome.message);
  return job.profile;                          // saved: reload the profile from the database
}
```

**JavaScript: watch it live** instead of polling:
```js
const events = new EventSource(`${BASE}/api/profile/resume-jobs/${jobId}/events`);
events.addEventListener('partial', e => fillForm(JSON.parse(e.data)));
events.addEventListener('result',  e => fillForm(JSON.parse(e.data)));
events.addEventListener('saved',   e => { events.close(); reloadProfile(); });
events.addEventListener('error',   e => { events.close(); if (e.data) showError(JSON.parse(e.data).message); });
```

## Testing it

1. **Read only first:** upload with `save=false`. Check that `outcome.code` ends as `EXTRACT_ONLY` and `profile` is filled.
2. **Save to a test account:** use a production account that is yours or a test one, never a real job seeker's. Its experience, education, skills and so on are replaced.
3. **Check the result:** `outcome.code` should be `SAVED`. Sign in to www.boncnetwork.com as that account and look at Work & Details.
4. **Demo page:** `https://boncaiprodapi.boncnetwork.com/svm/profile.html` uploads to this server. After signing in it shows **Database: Production (RN_BoncNetwork_Prod)** in red, and asks for confirmation before a save.
5. **Server log:** on the AI server, `cd /opt/bonc-legal-prod && sudo bash deploy/api-hits.sh 30m` shows each upload and whether it was "SAVED to the PRODUCTION database".

## The old path on the staging server (until the switch)

Before this address existed, production was reached through the staging server: `https://boncaistageapi.boncnetwork.com/svm/api/prod/profile/resume-jobs` (and its `/{job_id}`, `/events`). It still works and saves to production, but is **temporary**. Once www.boncnetwork.com uses `boncaiprodapi`, it is turned off, so staging can no longer write to production. Don't build anything new on it.

## For the server admin

- **Where it runs:** the second copy on the AI server, in `/opt/bonc-legal-prod`, on port 8601 behind nginx. It shares the staging copy's AI model.
  - Update: `cd /opt/bonc-legal-prod && sudo bash deploy/update.sh`.
  - Logs: `sudo docker compose -f deploy/docker-compose.prod.yml logs -f app`.
- **Production database:** `LEGAL_PROFILE_DB_URL` in `/opt/bonc-legal-prod/deploy/.env`, pointing at `RN_BoncNetwork_Prod`.
- **Login:** use a login allowed only on the profile tables, not a server admin. After changing `.env`, run `deploy/update.sh`.
- **Bulk processing:** the "process stored resumes" endpoints fill the profiles of users who already uploaded a resume. On the production copy they answer only calls made on the server itself (`LEGAL_STORED_RESUMES_LOCAL_ONLY=true`); through the public address they answer `403 STORED_RESUMES_LOCAL_ONLY`. Setup and commands: [On production: run it on the server](profile-endpoints.md#on-production-run-it-on-the-server).
- **Retiring the old path:** after the frontend switch, remove `LEGAL_PROD_PROFILE_DB_URL` from `/opt/bonc-legal/deploy/.env` (the staging copy) and run `deploy/update.sh` there.
