# Profile endpoints: what each one does

Every endpoint of the profile feature (resume autofill) on one page: who uses it, what it does, what to send and what comes back. The details of the profile object are in [Profile: resume autofill](profile.md). The admin field layout is described fully in [Admin: autofill fields](admin.md).

[Back to the overview](README.md) · Staging `https://boncaistageapi.boncnetwork.com/svm` · Production `https://boncaiprodapi.boncnetwork.com/svm` (same paths) · Try them in Swagger: https://boncaistageapi.boncnetwork.com/svm/docs, https://boncaiprodapi.boncnetwork.com/svm/docs

## At a glance

| Method | Path | Used by | What it does | Sign-in |
|---|---|---|---|---|
| POST | `/api/profile/resume-jobs` | Profile page | Takes one resume, fills the profile from it and saves it, in the background | **Open** |
| GET | `/api/profile/resume-jobs/{job_id}` | Profile page | The job's status and the profile so far (poll) | **Open** |
| GET | `/api/profile/resume-jobs/{job_id}/events` | Profile page | The same job, live: fields arrive while the AI writes them (SSE) | **Open** |
| DELETE | `/api/profile/resume-jobs/{job_id}` | Profile page | Cancels the job | **Open** |
| POST, GET, DELETE | `/api/prod/profile/resume-jobs[/{job_id}[/events]]` | Staging server only, **temporary** | The old way to reach production from the staging server; turned off after the production site switches to `boncaiprodapi` | **Open** |
| POST | `/api/profile/stored-resumes/process` | Backend team | Processes the resumes job seekers already uploaded and saves them to their profiles | **Open** |
| GET | `/api/profile/stored-resumes/batches/{batch_id}` | Backend team | The batch's progress and results (poll) | **Open** |
| DELETE | `/api/profile/stored-resumes/batches/{batch_id}` | Backend team | Cancels the batch | **Open** |
| POST | `/api/profile/stored-resumes/attach` | Backend team | Stores job application resumes on the profiles filled from them ([details](bulk-resume-processing.md#post-attach-store-application-resumes-on-filled-profiles)) | **Open** |
| POST | `/api/profile/extract-resume` | Testing / older clients | Same work as `resume-jobs`, but the answer waits for the result (JSON or SSE) | Admin |
| GET | `/api/profile/fields` | Profile page | The form layout: tabs and fields in order | Admin |
| GET | `/api/admin/profile-fields` | Admin | Every field, including the ones turned off | Admin |
| PUT | `/api/admin/profile-fields` | Admin | Saves the field layout | Admin |
| POST | `/api/admin/profile-fields/reset` | Admin | Back to the built-in layout | Admin |
| POST | `/api/admin/profile-fields/prompt-preview` | Admin | Shows the AI prompt a layout would produce | Admin |
| GET | `/api/admin/sql-schemas` | Admin | The database layouts the profile can be saved into | Admin |
| POST | `/api/admin/sql-schemas/import` | Admin | Adds a database layout from SQL, CSV or JSON | Admin |
| POST | `/api/admin/sql-schemas/{schema_id}/activate` | Admin | Picks the database layout saves use | Admin |
| DELETE | `/api/admin/sql-schemas/{schema_id}` | Admin | Deletes a custom database layout | Admin |
| POST | `/api/admin/sql-schemas/preview` | Admin | Shows the rows a profile would be saved as, or saves into a test database | Admin |

**Sign-in.** *Open* endpoints need no token for now. Every other endpoint needs `Authorization: Bearer <AuthToken>` from a BONC Admin or SuperAdmin account (see [Sign-in](README.md#sign-in)). The open ones can be locked again with `LEGAL_RESUME_ENDPOINTS_OPEN=false` in the server's `.env`.

**Which one should I call?**
- A job seeker uploads a resume on the profile page: `POST /api/profile/resume-jobs`. From stage.boncnetwork.com on `boncaistageapi` (saves to the staging database), from www.boncnetwork.com on `boncaiprodapi` (saves to the production database). See [Production](#production-boncaiprodapiboncnetworkcom).
- The backend team wants profiles filled from resumes that are already stored: `POST /api/profile/stored-resumes/process`.
- Everything under `/api/admin/...` is set up once by an admin; the other two don't depend on it changing.

**Speed.** The AI runs on the server's CPU and handles one resume at a time. A resume usually takes 20–90 seconds, depending on its length and on whether it is a scan. The first fields appear after about 10 seconds.

**Accepted files.** PDF, Word (`.doc`, `.docx`), or a photo or scan (PNG, JPEG, TIFF, WEBP, BMP), up to 10 MB.

### Calling from a browser (CORS)

A web page can call this API only if its address (its *origin*, e.g. `https://www.boncnetwork.com`) is listed in `LEGAL_CORS_ORIGINS` on the API server. Calls from servers, such as the .NET backend or `curl`, don't need it.

When the page's origin isn't listed, the browser blocks the answer. The page's JavaScript can't read why: it only gets `TypeError: Failed to fetch`. The reason shows up in four places:

| Where | What you see |
|---|---|
| The page's code | Call `GET /api/cors-check` (any page may read it, no token): `allowed`, `code`, `message`, `how_to_fix` |
| DevTools > Network > the `OPTIONS` request > Response | `{"error": {"code": "CORS_ORIGIN_NOT_ALLOWED", "message": "...", "details": {"origin": "...", "how_to_fix": "..."}}}` |
| DevTools > Network > the call > Response headers | `X-CORS-Error: CORS_ORIGIN_NOT_ALLOWED` |
| The server log | `WARNING app.cors: CORS CORS_ORIGIN_NOT_ALLOWED origin=https://... POST /svm/api/profile/resume-jobs (...)`, once per origin every 10 minutes |

| `code` | Meaning | Who fixes it |
|---|---|---|
| `CORS_OK` | This page may call the API (only from `/api/cors-check`). | — |
| `CORS_ORIGIN_NOT_ALLOWED` | The page's origin isn't in `LEGAL_CORS_ORIGINS`. It must match exactly: `https` vs `http`, `www` vs no `www`, and the port all count. `Origin: null` means the page was opened from a file. | Server: add the origin and restart the app |
| `CORS_NOT_CONFIGURED` | `LEGAL_CORS_ORIGINS` is empty, so no web page may call the API. | Server: set it |
| `CORS_HEADER_NOT_ALLOWED` | The page sends a header the API doesn't accept from browsers (`details.headers` names it). Allowed: `Authorization`, `Content-Type`, `Accept`, `Accept-Language`, `Content-Language`. | Frontend: stop sending it |
| `CORS_METHOD_NOT_ALLOWED` | A method other than GET, POST, PUT, PATCH, DELETE or OPTIONS. | Frontend |
| `NO_ORIGIN` | `/api/cors-check` was called without an `Origin` header (curl, a server), so CORS doesn't apply. | — |

> **Watch out:** a plain upload (`multipart/form-data`, no `Authorization` header) from a page whose origin isn't listed **still runs on the server**. The resume is processed and the profile saved (`202` in the server log), but the page can't read the `job_id`. Check `/api/cors-check` before you trust the save.

In the frontend, when a call fails with `TypeError`, ask why:

```js
async function corsReason(api) {             // api = 'https://boncaistageapi.boncnetwork.com/svm'
  try {
    const r = await fetch(api + '/api/cors-check?method=POST&headers=authorization');
    return await r.json();                    // {allowed, code, message, how_to_fix}
  } catch { return {code: 'API_UNREACHABLE', message: 'The API could not be reached at all (network, DNS or server down).'}; }
}
```

From a terminal, test an origin without a browser:

```bash
curl -s -H "Origin: https://www.boncnetwork.com" https://boncaistageapi.boncnetwork.com/svm/api/cors-check
```

---

## For the profile page: one resume

### POST `/api/profile/resume-jobs` — Start autofill for one resume

One call does the whole job:
1. warms up the AI if it isn't loaded yet;
2. reads the resume and fills the profile fields;
3. saves the profile to the job seeker's BONC profile when `user_id` is sent.

It answers **at once** (`202`) with a `job_id`, and the work continues on the server even if the page is closed or the connection drops. Resumes are handled one at a time in upload order; `ahead` says how many are before this one.

**Request:** `multipart/form-data`

| Field | Required | What it is |
|---|---|---|
| `file` | yes | The resume |
| `user_id` | **yes**, unless `save=false` | The job seeker's BONC `UserRowId` (UUID). The profile is saved to this user's BONC profile. Without it the upload is rejected with `422 USER_ID_REQUIRED` |
| `save` | no | `true` / `false`. Defaults to `true` when `user_id` is given. `false` = only read the resume and return the profile (then `user_id` can be left out) |
| `primary_phone_number` | no | The phone number the user registered with, so it isn't repeated as the alternate number |
| `sandbox` | no | `true` saves into a separate test database instead of the real one |
| `schema_id` | no | Which database layout to save with (default: the active one) |

Query options: `layout=configured` (default: grouped by the profile page's tabs) or `layout=canonical` (the fixed full shape); `include_sql_preview=true` adds the database rows it would write, without saving.

**Answer (`202`):**
```json
{
  "job_id": "3f2b0c6e9a514d8e8f1c2b7a6d5e4f30",
  "file_name": "aarav_resume.pdf",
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

**Errors before the job starts:** `413 FILE_TOO_LARGE`, `415 UNSUPPORTED_FILE_TYPE`, `422 DOCUMENT_UNREADABLE` (empty file), `422 USER_ID_REQUIRED` (no `user_id`, and `save=false` not sent), `503 DB_NOT_CONFIGURED`, `503 SERVER_BUSY` (20 resumes already waiting; try again in a few minutes).

```bash
curl -X POST "$BASE/api/profile/resume-jobs" \
  -F "file=@resume.pdf" -F "user_id=11111111-2222-3333-4444-555555555555"
```

**Always send `user_id`.** Before 12 Dec an upload without it was accepted (`202`), ran, and saved nothing, so a page that sometimes forgot the id looked like it worked. Now it gets `422 USER_ID_REQUIRED` straight away. To only read a resume without saving, send `save=false`. The server setting `LEGAL_RESUME_JOBS_REQUIRE_USER_ID=false` brings back the old behaviour.

```json
{
  "error": {
    "code": "USER_ID_REQUIRED",
    "message": "`user_id` is required: send the job seeker's BONC UserRowId so the profile is saved, or `save=false` to only extract it.",
    "details": {
      "user_id": "missing",
      "save": null,
      "how_to_fix": "Add the form field user_id=<the job seeker's UserRowId> (multipart/form-data, exactly this name), or save=false to only read the resume without saving."
    }
  }
}
```
`details.user_id` is `missing` (no field sent) or `blank` (sent empty).

#### `outcome`: what happens to the profile

Every job answer (the `202`, and every `GET` of the job) has `outcome`: a fixed `code` for code to check, and a `message` to show or log. While the job runs it says what **will** happen; once it ends, what **did** happen. Check `outcome.code`; don't parse the message.

| Upload sends | `outcome.code` while queued / running | `outcome.code` when it ends |
|---|---|---|
| `file` + `user_id` | `WILL_SAVE` | `SAVED`: the profile is in the database |
| `file` + `save=false` | `EXTRACT_ONLY` | `EXTRACT_ONLY`: profile returned, nothing saved |
| `file` only | Rejected at once with `422 USER_ID_REQUIRED` (above); no job is made | |
| `file` + `sandbox=true` | `WILL_SAVE_SANDBOX` | `SAVED_SANDBOX` (the test database, not BONC's) |
| `file` + `user_id`, but the server has no BONC database | `NOT_SAVING_NO_DATABASE` | `NOT_SAVED_NO_DATABASE` |
| `file` only, with `LEGAL_RESUME_JOBS_REQUIRE_USER_ID=false` | `NOT_SAVING_NO_USER_ID` | `NOT_SAVED_NO_USER_ID` |

When a job doesn't end normally:

| `outcome.code` | Meaning | `error.code` tells you why |
|---|---|---|
| `SAVE_FAILED` | The resume was read (the `profile` is there) but the save failed, e.g. no BONC user with that `user_id` | e.g. `USER_NOT_FOUND`, `DB_WRITE_FAILED`, `DB_UNREACHABLE` |
| `JOB_FAILED` | The resume couldn't be read, so nothing was saved | e.g. `DOCUMENT_UNREADABLE`, `MODEL_UNAVAILABLE` |
| `NOT_SAVED` | The resume was read, but the database didn't confirm the save | (rare) |
| `CANCELLED` | Cancelled before it finished; nothing was saved | `CANCELLED` |

Examples of `outcome.message`: `"Profile saved to BONC user 1111…."`, `"The profile was read, but saving it to BONC user 1111… failed: No BONC user with UserRowId '1111…'. Nothing was written. (USER_NOT_FOUND)."`

### GET `/api/profile/resume-jobs/{job_id}` — Check the job (poll)

Returns the same object as above, updated. Call it every few seconds until `status` is `done`, `failed` or `cancelled`.

| Field | Meaning |
|---|---|
| `status` | `queued` → `running` → `done` / `failed` / `cancelled` |
| `stage` | `queued`, `warming` (AI loading), `reading`, `extracting` (AI writing), `saving` |
| `outcome` | `{code, message}`: what happens / happened to the profile (see the tables above) |
| `profile` | While running: the fields finished so far (`partial: true`). When done: the full profile |
| `sql` | The save result, e.g. `{"saved": true, "target": "database", ...}` |
| `error` | `{code, message, status, stage}` when it failed. A failure at `saving` still has the `profile` |

With a save, `done` means the profile is already in the database, so the page can simply reload it from there. Jobs are kept for 1 hour after they end. An unknown or expired `job_id` gives `404 JOB_NOT_FOUND`.

### GET `/api/profile/resume-jobs/{job_id}/events` — Watch the job live (SSE)

The same job as a stream of events, so the form fills in while the AI writes. It can be opened (or reopened) at any time: it starts with the job's current state.

| Event | Data | What to do |
|---|---|---|
| `stage` | `{"stage": "extracting", "ahead": 0}` | Show the status |
| `partial` | The fields finished so far | Fill the form from it (sent many times) |
| `result` | The full profile | Done reading; replace the form values with it. Sent before the save |
| `saved` | `{"_sql": {...}}` | The save result |
| `error` | `{code, message, status, stage}` | It failed; the stream ends |

The stream ends when the job ends. Lines starting with `:` are keep-alives; ignore them. With curl, use `-N`. Browsers can read it with `EventSource`, because it is a GET.

### DELETE `/api/profile/resume-jobs/{job_id}` — Cancel the job

Stops a queued or running job. Nothing is saved if it hadn't reached `saving`. A finished job is left as it is. Answers `202` with the job object.

### Production: `boncaiprodapi.boncnetwork.com`

Production has its own address with the **same four endpoints** as above, saving to the BONC **production** database. The full guide for frontend and backend developers is [Production resume autofill](prod-resume-jobs.md).

| Site | Base URL | Upload |
|---|---|---|
| stage.boncnetwork.com | `https://boncaistageapi.boncnetwork.com/svm` | `POST /api/profile/resume-jobs` → staging database |
| www.boncnetwork.com | `https://boncaiprodapi.boncnetwork.com/svm` | `POST /api/profile/resume-jobs` → production database |

- **Same request and answers:** form fields, job object, events, outcome codes and errors are all the same. Only the base URL changes.
- **`user_id` is the production `UserRowId`:** a user's id in staging may not exist in production. Then the job fails at `saving` with `USER_NOT_FOUND`, and nothing is written.
- **A job belongs to the address it was uploaded to:** check a production job on `boncaiprodapi`. On `boncaistageapi` it is `404 JOB_NOT_FOUND`.
- **Sign-in:** open, like the staging endpoints.
- **Bulk processing:** the stored-resumes endpoints are turned off on production (`404 STORED_RESUMES_DISABLED`).
- **Old path, temporary:** `https://boncaistageapi.boncnetwork.com/svm/api/prod/profile/resume-jobs` also saves to production, from the staging server. It is turned off once www.boncnetwork.com uses `boncaiprodapi`; don't build on it.

---

## For the backend team: resumes already uploaded

The whole bulk case on one page (the one command, how resumes are picked, errors, setup): [Bulk resume processing](bulk-resume-processing.md).

### POST `/api/profile/stored-resumes/process` — Process stored resumes and save them

Takes the resumes job seekers uploaded on the BONC profile page (stored in the BONC database, `CandidateResumes`), fills each profile from its resume and saves it to that job seeker's profile, the same save as the profile page's autofill. Resumes are processed one at a time, oldest upload first; job seekers uploading on the profile page at the same time still get their turn in between.

**Profiles already saved are left alone.** A save replaces the job seeker's education and experience. So when a profile was saved *after* its resume was uploaded (it was already autofilled, or the job seeker edited it), it isn't taken: a batch without `user_ids` picks only the resumes still to do, and `limit` counts those. Repeated batches therefore move on through the backlog, and running the endpoint again is safe. Resumes a running batch is still processing are left out of a new batch, so none is done twice. With `user_ids`, such a profile is listed as `skipped`. `overwrite: true` processes those profiles anyway and replaces their data.

**Request:** JSON. Every field is optional; `{}` processes every stored resume (up to 100).

| Field | Default | What it is |
|---|---|---|
| `user_ids` | all | Only these job seekers (`UserRowId` list), e.g. right after one uploads |
| `uploaded_after` | — | Only resumes uploaded at or after this time, e.g. the time of the last run |
| `source` | `profile` | `profile`: resumes uploaded on the profile page. `job_applications`: resumes attached to job applications by job seekers with none on the profile page (newest application each; needs `LEGAL_JOB_APPLICATION_FILES_URL`). See [Resumes from job applications](bulk-resume-processing.md#resumes-from-job-applications) |
| `exclude_user_ids` | — | Leave these job seekers out (at most 1500), e.g. resumes that failed in an earlier batch |
| `refill_saved_after`, `refill_saved_before` | — | Both together: fill again the profiles last saved in this window (`UpdatedAt`, UTC), e.g. by an earlier run with older rules. Profiles edited later by their users are outside the window and left alone. On the server: `sudo bash deploy/process-all-resumes.sh refill "FROM" "TO"` ([details](bulk-resume-processing.md#refill-after-an-improvement)) |
| `limit` | `100` | At most this many resumes (max 500) |
| `save` | `true` | `false` only returns the profiles and saves nothing (the skip rule then doesn't apply) |
| `overwrite` | `false` | Also process profiles saved after their resume was uploaded, replacing their data |
| `wait` | `false` | `true` answers only when all are done (at most 5 resumes) |
| `schema_id` | active | Which database layout to save with |
| `layout` | `configured` | Shape of each `profile` in the answer: `configured` or `canonical` |

**Answer:** `202` straight away (or `200` when finished, with `wait: true`):
```json
{
  "batch_id": "9c1d2e3f4a5b46c7d8e9f0a1b2c3d4e5",
  "status": "running",
  "save_requested": true,
  "total": 2,
  "counts": {"queued": 0, "fetching": 0, "processing": 1, "done": 0, "failed": 0, "skipped": 1, "cancelled": 0},
  "created_at": 1796000000.0,
  "finished_at": null,
  "seconds": 21.4,
  "items": [
    {
      "user_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
      "file_name": "aarav_resume.pdf",
      "size_bytes": 182344,
      "uploaded_at": "2026-12-01T10:15:00",
      "profile_saved_at": null,
      "item_status": "processing",
      "resume_job_id": "3f2b0c6e9a514d8e8f1c2b7a6d5e4f30",
      "stage": "extracting",
      "seconds": 18.4,
      "sql": null,
      "error": null,
      "warnings": []
    },
    {
      "user_id": "bbbbbbbb-cccc-dddd-eeee-ffffffffffff",
      "file_name": "cv.pdf",
      "size_bytes": 95012,
      "uploaded_at": "2026-11-28T07:17:52",
      "profile_saved_at": "2026-11-29T17:02:26",
      "item_status": "skipped",
      "resume_job_id": null,
      "stage": null,
      "seconds": null,
      "sql": null,
      "error": null,
      "warnings": ["The profile was saved after this resume was uploaded; send overwrite=true to replace it."]
    }
  ]
}
```

**Errors:** `422 TOO_MANY_TO_WAIT` (`wait: true` with more than 5 resumes to process), `404 SQL_SCHEMA_NOT_FOUND`, `503 DB_NOT_CONFIGURED` / `DB_UNREACHABLE`.

```bash
# Everything not processed yet
curl -X POST "$BASE/api/profile/stored-resumes/process" -H "Content-Type: application/json" -d '{}'

# One job seeker, answer when done
curl -X POST "$BASE/api/profile/stored-resumes/process" -H "Content-Type: application/json" \
  -d '{"user_ids": ["aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"], "wait": true}'
```

**Typical uses:**

| When | Body |
|---|---|
| First run: fill profiles from every resume already stored | `{}` (repeat, or `"limit": 500`, until nothing is left) |
| A job seeker has just uploaded a resume | `{"user_ids": ["<UserRowId>"]}` |
| Scheduled run, e.g. nightly | `{"uploaded_after": "<time of the last run>"}` |
| Look at the results without saving | `{"save": false, "user_ids": ["..."], "wait": true}` |
| Redo a profile on purpose | `{"user_ids": ["..."], "overwrite": true}` |

### GET `/api/profile/stored-resumes/batches/{batch_id}` — Check the batch (poll)

The batch object above, updated. Poll every 15–30 seconds until `status` is `done` (or `cancelled`). Add `?include_profiles=false` for a light progress check; otherwise each finished item also has its `profile`.

Each item's `item_status`:

| `item_status` | Meaning |
|---|---|
| `queued` | Waiting its turn |
| `fetching` | Reading the resume from the database |
| `processing` | The AI is filling the profile; `stage` says where it is |
| `done` | Finished; with a save, the profile is in the database (`sql.saved: true`) |
| `failed` | See `error.code`, e.g. `DOCUMENT_UNREADABLE`, `UNSUPPORTED_FILE_TYPE`, `FILE_TOO_LARGE`, `USER_NOT_FOUND` |
| `skipped` | The profile was saved after the resume was uploaded; left alone (see `warnings`) |
| `cancelled` | The batch (or this resume's job) was cancelled |

Each processing item is also an ordinary resume job: `resume_job_id` can be followed live with `GET /api/profile/resume-jobs/{resume_job_id}/events`. Once its job has started, an item also has that job's `outcome` (`{code, message}`, e.g. `SAVED`, `SAVE_FAILED`; see the resume-jobs tables above); `skipped` items and resumes that couldn't be fetched have `outcome: null`.

Batches are kept in memory for 24 hours after they end. They are lost if the server restarts; just send the request again, because profiles already saved are skipped.

### DELETE `/api/profile/stored-resumes/batches/{batch_id}` — Cancel the batch

Stops the batch: the resume being processed is cancelled (nothing saved if it hadn't reached `saving`), and the rest are not started. Finished items keep their results. Answers `202`.

### POST `/api/profile/stored-resumes/attach` — Store application resumes on filled profiles

Stores each job seeker's newest job application resume as their profile resume (`CandidateResumes` and the profile's `Resume*` columns), for profiles filled after that application that have no stored resume. No AI runs. Paged: send `next_after_user_id` back as `after_user_id` until `done`. Details: [bulk-resume-processing.md](bulk-resume-processing.md#post-attach-store-application-resumes-on-filled-profiles).

### On production: run it on the server

On the production copy (`boncaiprodapi`) the bulk endpoints answer **only calls made on the server itself**, straight to the app's port, because there is no sign-in yet and one call can overwrite many real profiles. Through the public address they answer `403 STORED_RESUMES_LOCAL_ONLY`.

**Set up once:**
1. In SSMS, as `sa`, let the autofill login read the stored resumes:
   ```sql
   USE RN_BoncNetwork_Prod;
   GRANT SELECT ON dbo.CandidateResumes TO bonc_autofill;
   ```
2. In `/opt/bonc-legal-prod/deploy/.env`:
   ```
   LEGAL_STORED_RESUMES_ENABLED=true
   LEGAL_STORED_RESUMES_LOCAL_ONLY=true
   ```
   Then `cd /opt/bonc-legal-prod && sudo bash deploy/update.sh`.

**How many are waiting** (SSMS):
```sql
USE RN_BoncNetwork_Prod;
SELECT COUNT(*) AS stored_resumes,
       SUM(CASE WHEN p.UpdatedAt IS NULL OR p.UpdatedAt < r.UploadedAt THEN 1 ELSE 0 END) AS not_filled_since_upload
FROM dbo.CandidateResumes r LEFT JOIN dbo.CandidateProfiles p ON p.UserId = r.UserId
WHERE r.Data IS NOT NULL;
```

**Process every pending resume, with one command** on the server:
```bash
cd /opt/bonc-legal-prod
sudo bash deploy/process-all-resumes.sh          # start; runs in the background, safe to log out
sudo bash deploy/process-all-resumes.sh status   # how far it is
sudo bash deploy/process-all-resumes.sh stop     # stop (profiles saved so far stay saved)
```

- **What it does:** runs batches of 100 one after another, oldest upload first, until no stored resume is left to do. Profiles users filled or edited themselves are left alone.
- **Failures:** a resume that fails is left out of later batches and listed at the end of the log, `deploy/process-all-resumes.log`.
- **Speed:** one resume at a time, about 1.5 minutes each, so 300 pending take about 7.5 hours. Uploads from the website still get their turn in between.
- **Stopping and repeating:** running it again later only does what's left. `status` shows the latest batches and the last log line; `tail -f deploy/process-all-resumes.log` follows it live.
- **Don't deploy while it runs.** `deploy/update.sh` restarts the app and ends the batch in progress; start it again after.
- **Dry run:** `sudo bash deploy/process-all-resumes.sh start --dry-run` reads one batch and saves nothing, to check the profiles first.

**One batch by hand**, if needed (`8601` is the production copy's `APP_PORT`; no `/svm` prefix here):
```bash
curl -s -X POST http://127.0.0.1:8601/api/profile/stored-resumes/process -H "Content-Type: application/json" -d '{"limit": 100}' -o /tmp/batch.json; python3 -c "import json; d=json.load(open('/tmp/batch.json')); print(d['batch_id'], d['status'], d['counts'])"
```

- **Logs:** `cd /opt/bonc-legal-prod && sudo bash deploy/api-hits.sh 3h` shows the batches and each save.

---

## The one-shot endpoint

### POST `/api/profile/extract-resume` — Resume to profile, answer waits

The same work as `POST /api/profile/resume-jobs` (warm up, read and fill, optional save), with the same form fields, but the answer comes only when it is finished: one JSON profile, or a live SSE stream with `stream=true` (events `stage`, `partial`, `result`, `error`). If the connection drops, the work is lost, so the profile page uses `resume-jobs` instead. Needs an admin token. Details: [Profile: resume autofill](profile.md).

---

## Admin: which fields the profile has

These decide which tabs and fields autofill fills, and what they are called. Full details and examples: [Admin: autofill fields](admin.md).

| Endpoint | What it does |
|---|---|
| GET `/api/profile/fields` | The form layout the profile page draws: tabs and fields in order, with each field's key, label, type and allowed values. Turned-off fields are left out |
| GET `/api/admin/profile-fields` | The full layout for the admin screen: every field, including turned-off ones, with its tab, key, label, AI hint and `version` |
| PUT `/api/admin/profile-fields` | Saves the whole layout: rename, move, turn off or add fields and tabs. Send the `version` you loaded; if someone saved in between, the answer is `409 FIELD_CONFIG_CONFLICT`. Takes effect on the next resume |
| POST `/api/admin/profile-fields/reset` | Back to the built-in layout (the profile page's tabs), with no hints or custom fields |
| POST `/api/admin/profile-fields/prompt-preview` | The prompt and output shape the AI would get with a layout you are editing, without saving it |

## Admin: where the profile is saved

These decide how a profile is written into the database tables. The built-in layout `bonc_mssql` matches the BONC database (`BoncUser`, `UserEducations`, `UserExperiences`, `CandidateProfiles`, `CandidateSkills`, `CareerPreferences`, …).

| Endpoint | What it does |
|---|---|
| GET `/api/admin/sql-schemas` | Lists the database layouts (the built-in `bonc_mssql` plus any imported), which one is active, and whether a database is connected |
| POST `/api/admin/sql-schemas/import` | Adds a layout from SQL `CREATE TABLE` statements, a SQL Server column export (CSV) or JSON, matches its columns to profile fields, and makes it active. With `sync_custom_fields=true`, columns with no match become new autofill fields |
| POST `/api/admin/sql-schemas/{schema_id}/activate` | Makes this layout the one saves use |
| DELETE `/api/admin/sql-schemas/{schema_id}` | Deletes an imported layout (the built-in one can't be deleted) |
| POST `/api/admin/sql-schemas/preview` | Shows the rows and SQL a profile would be saved as. With `execute_sandbox=true` it writes them into the separate test database and reads them back |
