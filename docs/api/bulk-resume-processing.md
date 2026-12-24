# Bulk resume processing: fill the profiles of users who already uploaded a resume

Job seekers upload a resume on the BONC profile page ("Looking for Job"). The website stores the file in the BONC database (`CandidateResumes`), but nothing reads it.

Bulk processing does that for everyone at once: it reads each stored resume with the AI, fills the profile from it, and saves it to that user's profile tables. That's the same save as an upload on the profile page ([resume autofill](prod-resume-jobs.md)).

[Back to the overview](README.md) · The single-upload endpoints: [Profile endpoints](profile-endpoints.md) · Production: [Production resume autofill](prod-resume-jobs.md)

## The short version: one command

On the AI server, in the production copy's folder:

```bash
cd /opt/bonc-legal-prod
sudo bash deploy/process-all-resumes.sh          # start: runs in the background, you can log out
sudo bash deploy/process-all-resumes.sh status   # how far it is
sudo bash deploy/process-all-resumes.sh stop     # stop: profiles saved so far stay saved
```

That processes **every pending resume**, then stops by itself. A resume is *pending* when its user's profile hasn't been saved since the upload. Running the command again later only does what is still left: new uploads, and anything a stop or restart interrupted.

Follow it live with `tail -f /opt/bonc-legal-prod/deploy/process-all-resumes.log`.

## What gets processed, and what is left alone

| Stored resume | What happens |
|---|---|
| Profile never saved, or last saved at the upload itself | **Processed**: the profile is filled from the resume and saved |
| Profile saved *after* the upload (already autofilled, or the user edited it) | **Left alone**: the user's own data is never overwritten |
| Resume being processed by a batch that is still running | Left out of new batches, so it is never done twice |
| Resume that failed earlier in the same run | Left out of later batches (no endless retries); listed at the end of the log |

**What a save changes:** the same as a single upload. Experience, education, skills, certifications, languages, social links, total experience and current company/title are **replaced** by what the resume says. Name, phone, email, date of birth, bio and address are **never emptied**. Details: [What a save changes](prod-resume-jobs.md#what-a-save-changes).

**Order and speed:**
- Oldest upload first, one resume at a time: about **1–1.5 minutes per resume** on the server's CPU. 100 resumes take roughly 2 hours; 300 about 7.5 hours.
- Uploads from the website still get their turn in between, so a user uploading during a run waits at most one resume longer.

## How many are pending

In SSMS:

```sql
USE RN_BoncNetwork_Prod;
SELECT COUNT(*) AS stored_resumes,
       SUM(CASE WHEN p.UpdatedAt IS NULL OR p.UpdatedAt <= r.UploadedAt THEN 1 ELSE 0 END) AS pending
FROM dbo.CandidateResumes r LEFT JOIN dbo.CandidateProfiles p ON p.UserId = r.UserId
WHERE r.Data IS NOT NULL;
```

Run it before a run to estimate the time (`pending × 1.5` minutes) and afterwards to confirm `pending` went down to the number of failures.

## The command in detail (`deploy/process-all-resumes.sh`)

| Command | What it does |
|---|---|
| `sudo bash deploy/process-all-resumes.sh` (or `start`) | Starts the run in the background (survives logging out). If a run is already going, it only shows its status |
| `… status` | Running or not; the last batches finished; the latest log line |
| `… stop` | Cancels the batch in progress and ends the run. Profiles saved so far stay saved |
| `… start --dry-run` | Reads **one** batch and saves nothing: shows in the log what would be filled |
| `… start --batch 50` | Batches of 50 instead of 100 (at most 500) |
| `… start --max 200` | Stop after about 200 resumes |
| `… refill "2026-12-19 17:00" "2026-12-19 23:00"` | Fill **again** the profiles last saved in that window (UTC). See [Refill after an improvement](#refill-after-an-improvement) |
| `… applications` | The resumes attached to **job applications**, for users who never uploaded one on the profile page. See [Resumes from job applications](#resumes-from-job-applications) |
| `… attach` | Only **store** the job application resumes on the profiles already filled from them (no AI; `attach --dry-run` only checks the files). See [The resume file on the profile](#the-resume-file-on-the-profile) |

How it works: it calls the bulk API below on `http://127.0.0.1:<APP_PORT>`, using the copy's `APP_PORT` from `deploy/.env` (8601 on production):
1. Start a batch.
2. Check it every 30 seconds until it ends, logging progress.
3. Start the next batch, with the resumes that failed so far left out.
4. Repeat until a new batch has nothing to do.

The log is `deploy/process-all-resumes.log`, one line per check, with a summary per batch. At the end:
```
2026-12-19 22:46:22  Nothing left to do: every stored resume is filled, edited by its user, or failed before.
2026-12-19 22:46:22  Finished. Saved 312, failed 4.
2026-12-19 22:46:22    failed  <user id>  <file name>: <error code> <message>
```

## Refill after an improvement

When the AI's rules improve after a run, the profiles that run saved can be filled again with the new
code. Select them by **when they were last saved**: the run's window, in UTC (`CandidateProfiles.UpdatedAt`).

1. Find the window: the hours with many saves are the run.
   ```sql
   SELECT CONVERT(varchar(13), p.UpdatedAt, 120) AS hour_utc, COUNT(*) AS profiles
   FROM dbo.CandidateResumes r JOIN dbo.CandidateProfiles p ON p.UserId = r.UserId
   WHERE p.UpdatedAt > r.UploadedAt
   GROUP BY CONVERT(varchar(13), p.UpdatedAt, 120) ORDER BY hour_utc;
   ```
2. Deploy the new code, then run, in the copy's folder:
   ```bash
   sudo bash deploy/process-all-resumes.sh refill "2026-12-19 17:00" "2026-12-19 23:00"
   ```
   It works like the normal run (batches of 100, in the background, `status` and `stop` work the same)
   and ends with `Nothing left to do: every profile in the window is refilled, or failed before.`

Why this is safe for users' own edits: a refilled profile's save time moves to *now*, out of the window,
so it is done once. A user who edited their profile after the run has a later save time, outside the
window, and is left alone. Keep the window tight around the run: a user who edited during it would be
refilled.

**Don't deploy while it runs.** `deploy/update.sh` restarts the app, which ends the batch in progress. That resume is simply not saved. Start the command again after the deploy; it carries on with what's left.

## Resumes from job applications

The profile page only stores resumes since 8 Dec 2026 (`CandidateResumes`). Before that, and still
today, a job seeker who applies for a job attaches a resume to the application: its link is in
`JobApplications.ResumeUrl` (`/uploads/...`), and the file is on the BONC site
(`https://api.boncnetwork.com/uploads/...`). In December 2026 that was about 3,850 job seekers, 3,400 of
them with no profile yet.

```bash
cd /opt/bonc-legal-prod
sudo bash deploy/process-all-resumes.sh applications   # then status / stop as usual
```

| Application resume | What happens |
|---|---|
| The job seeker's **newest** application with an `/uploads/` file | **Processed**: downloaded, read, profile filled and saved (created if there is none) |
| Older applications of the same job seeker | Not taken: only the newest resume counts |
| Job seeker who has a profile-page resume (`CandidateResumes`) | Left out: the normal run (`start`) covers them, with the newer resume |
| Profile saved *after* the newest application (filled or edited by the user) | **Left alone**, as in the normal run |
| Deleted application (`IsDeleted = 1`), or a link not under `/uploads/` | Left out |

Newest application first: recent applicants are the likeliest to come back to the site. At about
1.5 minutes per resume, 3,400 resumes take **about 3½–4 days**; `stop` pauses it and the next
`applications` carries on with what is left. The same rules as the normal run apply: don't deploy
while it runs, and resumes that fail are listed at the end of the log.

How many are left:
```sql
WITH j AS (SELECT ApplicantUserId, CreatedOn,
                  ROW_NUMBER() OVER (PARTITION BY ApplicantUserId ORDER BY CreatedOn DESC) AS rn
           FROM dbo.JobApplications
           WHERE ResumeUrl LIKE '/uploads/%' AND ISNULL(IsDeleted, 0) = 0 AND ApplicantUserId IS NOT NULL)
SELECT COUNT(*) AS pending
FROM j LEFT JOIN dbo.CandidateProfiles p ON p.UserId = j.ApplicantUserId
WHERE j.rn = 1
  AND NOT EXISTS (SELECT 1 FROM dbo.CandidateResumes r WHERE r.UserId = j.ApplicantUserId)
  AND (p.UpdatedAt IS NULL OR p.UpdatedAt <= j.CreatedOn);
```

**Set up (once):** the AI login may read four columns of the applications (names, emails, phones and
cover letters stay hidden), and the app needs the site address, in `deploy/.env`:
```sql
GRANT SELECT ON dbo.JobApplications (ApplicantUserId, ResumeUrl, CreatedOn, IsDeleted) TO bonc_autofill;
```
```bash
LEGAL_JOB_APPLICATION_FILES_URL=https://api.boncnetwork.com
```
then `sudo bash deploy/update.sh`.

### The resume file on the profile

Filling a profile from an application resume doesn't put the **file** on the profile: the profile page
keeps an uploaded file in `CandidateResumes` and describes it on the profile (`ResumeFileName`,
`ResumeContentType`, `ResumeSizeBytes`, `ResumeUploadedAt`). The `applications` run also does that:
before its first batch and after each one, it stores the resume on every profile filled so far, so the
profile shows it like an upload (log line `Stored N resume files on filled profiles`). To do only that:

```bash
sudo bash deploy/process-all-resumes.sh attach             # about a second per profile
sudo bash deploy/process-all-resumes.sh attach --dry-run   # only download and check the files
```

| Job seeker | What happens |
|---|---|
| Profile saved *after* their newest application (filled from it, or by them), no stored resume | **Stored**: that application's file, with its time as the upload time. Nothing else on the profile changes |
| Profile still waiting for autofill (saved before applying), or no profile | Left alone: `applications` fills it first, then stores the file |
| Already has a stored resume (uploaded on the profile page, even a moment ago) | Left alone: theirs is kept |
| File gone from the site, or not a PDF / Word file | Not stored; listed at the end of the log (`file not stored`) |

The upload time is the application's, older than the profile's save, so the normal run (`start`) does
not take these profiles as new uploads. **Set up (once):** the AI login may add stored resumes:
```sql
GRANT INSERT ON dbo.CandidateResumes TO bonc_autofill;
```
Without it, `attach` stops with `DB_PERMISSION_DENIED`, and the `applications` run goes on filling
profiles without storing files. A storing pass that fails (the database or the site briefly down) is
tried again after the next batch (log line `Could not store resume files on profiles this time`); only
after 3 failures in a row does the run stop storing files (`Not storing resume files on profiles`).
The next `applications` run, or `attach`, stores the ones left.

## The API behind it

The command is a convenience; the API can also be called directly (e.g. by the .NET backend on staging).

| Method | Path | What it does |
|---|---|---|
| POST | `/api/profile/stored-resumes/process` | Start a batch |
| GET | `/api/profile/stored-resumes/batches/{batch_id}` | The batch's progress and each resume's result (poll) |
| DELETE | `/api/profile/stored-resumes/batches/{batch_id}` | Cancel the batch |
| POST | `/api/profile/stored-resumes/attach` | Store job application resumes on the profiles filled from them (below) |

**Where it can be called:**

| Server | Base URL | Who may call |
|---|---|---|
| Staging copy | `https://boncaistageapi.boncnetwork.com/svm` | Anyone (open, like the upload endpoints) |
| Production copy | `http://127.0.0.1:8601` **on the AI server only** | Only calls made on the server itself. Through `https://boncaiprodapi.boncnetwork.com/svm` the answer is `403 STORED_RESUMES_LOCAL_ONLY` |

On the server, call the app directly: no `/svm` prefix, and no HTTPS (the call never leaves the machine).

### POST `/process`: start a batch

JSON body; every field is optional. `{}` processes the next 100 pending resumes.

| Field | Default | What it is |
|---|---|---|
| `source` | `profile` | `profile`: resumes uploaded on the profile page (`CandidateResumes`). `job_applications`: resumes attached to job applications, see [Resumes from job applications](#resumes-from-job-applications) |
| `limit` | `100` | At most this many resumes (max 500). Counts **pending** resumes only: profiles already saved aren't taken |
| `save` | `true` | `false` = only read the resumes and return the profiles, save nothing (a dry run; then the oldest resumes are taken, saved or not) |
| `user_ids` | all | Only these users (`UserRowId` list). Their profiles saved since upload are listed as `skipped` |
| `exclude_user_ids` | — | Leave these users out (at most 1500), e.g. resumes that failed in an earlier batch |
| `uploaded_after` | — | Only resumes uploaded at or after this time (e.g. `"2026-12-19T00:00:00"`): only new uploads since the last run |
| `overwrite` | `false` | Also redo profiles saved *after* their upload, **replacing what users edited**. Don't use on production unless that's intended |
| `refill_saved_after`, `refill_saved_before` | — | Both together: only profiles last saved in this window (`UpdatedAt`, UTC, e.g. `"2026-12-19T17:00:00"`), done again as with `overwrite`. Each refill moves the save time to now, so repeated batches move through the window |
| `wait` | `false` | `true` answers only when the batch is finished (at most 5 resumes) |
| `schema_id` | active | Which database layout to save with |
| `layout` | `configured` | Shape of each `profile` in the answers: `configured` (the profile page's tabs) or `canonical` |

Answer: `202` at once (or `200` when finished, with `wait: true`):

```json
{
  "batch_id": "9c1d2e3f4a5b46c7d8e9f0a1b2c3d4e5",
  "status": "running",
  "save_requested": true,
  "total": 100,
  "counts": {"queued": 99, "fetching": 0, "processing": 1, "done": 0, "failed": 0, "skipped": 0, "cancelled": 0},
  "created_at": 1797698399.85,
  "finished_at": null,
  "seconds": 2.1,
  "items": [
    {
      "user_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
      "file_name": "resume.pdf",
      "size_bytes": 182344,
      "uploaded_at": "2026-12-08T17:19:22",
      "profile_saved_at": "2026-12-08T17:19:22",
      "item_status": "processing",
      "resume_job_id": "3f2b0c6e9a514d8e8f1c2b7a6d5e4f30",
      "stage": "extracting",
      "outcome": {"code": "WILL_SAVE", "message": "Resume accepted. When it has been read, the profile is saved to BONC user aaaaaaaa-…."},
      "seconds": 41.2,
      "sql": null,
      "error": null,
      "warnings": []
    }
  ]
}
```

With nothing pending, the answer is a batch with `"total": 0`: nothing to do (the one-command run stops there).

### GET `/batches/{batch_id}`: follow the batch

The same object, updated. Poll it every 30–60 seconds until `status` is `done` or `cancelled`. Finished items also carry the `profile` that was read.

| Field | Meaning |
|---|---|
| `status` | `running` → `done` (every item finished) / `cancelled` |
| `counts` | How many items are in each state (below) |
| `items[].item_status` | `queued` → `fetching` (reading the file from the database) → `processing` (AI reading, then saving) → `done` / `failed`; or `skipped` / `cancelled` |
| `items[].outcome` | The item's resume job outcome: `SAVED` when the profile is in the database ([all codes](prod-resume-jobs.md#3-check-the-outcome)) |
| `items[].sql` | The save result, e.g. `{"saved": true, ...}` |
| `items[].error` | Why it failed: `{code, message, status, stage}` |
| `items[].resume_job_id` | The resume job behind the item: `GET /api/profile/resume-jobs/{id}` on the same server shows it in detail |

Batches are kept in the app's memory for 24 hours after they end, and **not across a restart**: after a deploy, an old `batch_id` answers `404 BATCH_NOT_FOUND`. The profiles saved are in the database regardless.

### DELETE `/batches/{batch_id}`: cancel

The resume being processed is cancelled (nothing saved if it hadn't reached saving), and the rest aren't started. Finished items keep their results. Answers `202`.

### POST `/attach`: store application resumes on filled profiles

Synchronous: answers when the page is done (about a second per job seeker). Body fields, all optional:
`limit` (default 25, max 100), `after_user_id` (send the last answer's `next_after_user_id` to go on),
`user_ids` (only these), `dry_run` (download and check, store nothing).

```json
{
  "checked": 25,
  "counts": {"attached": 24, "would_attach": 0, "already": 0, "failed": 1},
  "next_after_user_id": "0b3c…",
  "done": false,
  "items": [{"user_id": "…", "source": "job_applications", "file_name": "cv.pdf", "size_bytes": 182344,
             "uploaded_at": "2026-09-01T10:00:00", "profile_saved_at": "2026-12-22T09:12:40",
             "status": "attached", "error": null}]
}
```

`items[].status`: `attached`, `would_attach` (dry run), `already` (a resume was stored meanwhile; kept) or
`failed` with `error.code` `RESUME_NOT_FOUND`, `RESUME_DOWNLOAD_FAILED`, `NOT_A_DOCUMENT` (the site sent
something other than a PDF / Word file), `UNSUPPORTED_FILE_TYPE` or `FILE_TOO_LARGE`. Call again until
`done` is `true`.

### Calling it by hand (on the production server)

One line each, so a terminal paste can't break them:

```bash
# start a batch of 100
curl -s -X POST http://127.0.0.1:8601/api/profile/stored-resumes/process -H "Content-Type: application/json" -d '{"limit": 100}' -o /tmp/batch.json; python3 -c "import json; d=json.load(open('/tmp/batch.json')); print(d['batch_id'], d['status'], d['counts'])"

# follow it (put the batch_id in)
curl -s http://127.0.0.1:8601/api/profile/stored-resumes/batches/<batch_id> -o /tmp/batch.json; python3 -c "import json; d=json.load(open('/tmp/batch.json')); print(d['status'], d['counts'], round(d['seconds']/60), 'min')"

# the finished resumes that were not saved, and why
python3 -c "import json; d=json.load(open('/tmp/batch.json')); bad=[i for i in d['items'] if i['item_status'] in ('done','failed','cancelled') and (i.get('outcome') or {}).get('code') != 'SAVED']; print(len(bad), 'not saved'); [print(i['file_name'], '|', i['item_status'], '|', (i.get('error') or {}).get('code'), (i.get('error') or {}).get('message')) for i in bad]"

# a dry run of 3: read, save nothing
curl -s -X POST http://127.0.0.1:8601/api/profile/stored-resumes/process -H "Content-Type: application/json" -d '{"save": false, "limit": 3}' -o /tmp/batch.json; python3 -c "import json; d=json.load(open('/tmp/batch.json')); print(d['batch_id'], d['counts'])"
```

## Errors

**Starting a batch:**

| HTTP | `error.code` | Why, and what to do |
|---|---|---|
| 403 | `STORED_RESUMES_LOCAL_ONLY` | Called through the public address of the production copy. Call `http://127.0.0.1:8601/...` on the server instead |
| 404 | `STORED_RESUMES_DISABLED` | Bulk processing is turned off on this copy (`LEGAL_STORED_RESUMES_ENABLED=false`) |
| 404 | `SQL_SCHEMA_NOT_FOUND` | Unknown `schema_id` |
| 422 | `TOO_MANY_TO_WAIT` | `wait: true` with more than 5 resumes: leave `wait` out and poll |
| 422 | `REFILL_WINDOW_INCOMPLETE` | Only one of `refill_saved_after` / `refill_saved_before` sent: send both |
| 503 | `DB_NOT_CONFIGURED` / `DB_UNREACHABLE` | No BONC database set up, or it can't be reached (also: the login may lack `SELECT` on `CandidateResumes`, or on `JobApplications` for `source: job_applications`) |
| 503 | `FILES_URL_NOT_SET` | `source: job_applications` (or `/attach`) without `LEGAL_JOB_APPLICATION_FILES_URL` in `deploy/.env` |
| 503 | `DB_PERMISSION_DENIED` | `/attach`: the login may not add stored resumes. Run `GRANT INSERT ON dbo.CandidateResumes TO bonc_autofill;` as `sa` |

**One resume failing** (`items[].error.code`; the rest of the batch carries on):

| `error.code` | Why |
|---|---|
| `USER_NOT_FOUND` | No BONC user with that id any more (deleted account): nothing written |
| `RESUME_NOT_FOUND` | The stored file was removed while the batch ran; for job applications, the file is no longer on the BONC site (HTTP 404) |
| `RESUME_DOWNLOAD_FAILED` | Job applications only: the BONC site couldn't be reached or answered with an error. Tried again (see below) |
| `DOCUMENT_UNREADABLE` | The file is empty, damaged or not a resume the reader can open |
| `FILE_TOO_LARGE` | Bigger than the upload limit (10 MB) |
| `DB_WRITE_FAILED` | The database refused the save (the message says which column or rule) |

A failed resume stays pending. The one-command run leaves it out for the rest of that run and lists it at the end of the log. A later run tries it once more.

**Outages.** `RESUME_DOWNLOAD_FAILED`, `DB_UNREACHABLE`, `MODEL_UNAVAILABLE` and `SERVER_BUSY` mean
something was unreachable, not that the resume is bad. After each batch the log shows
`failed by reason: …`. When 10 or more resumes of a batch fail that way, more than it saved, the
one-command run stops that batch, logs `Looks like an outage …`, waits (5 minutes, then 10, 15 … up
to 30) and tries those resumes again. After 8 such tries in a row it ends; start it again later. A
resume that fails that way 3 times is left out like any other. `RESUME_NOT_FOUND` counts the same way:
one missing file is that resume's fault, but most of a batch missing means the site serving the files
is down (a stopped IIS site answers 404 for every file), so those resumes are tried again too. Calls
to the app itself (e.g. while it restarts) are retried for about 10 minutes.

## Set up (once per server)

| Step | Staging copy | Production copy |
|---|---|---|
| The AI login may read stored resumes | `GRANT SELECT ON dbo.CandidateResumes TO bonc_autofill;` in `RN_BoncNetwork_Staging` | The same in `RN_BoncNetwork_Prod` |
| Job application resumes (optional) | Grant and `LEGAL_JOB_APPLICATION_FILES_URL` with the staging site's address | See [Resumes from job applications](#resumes-from-job-applications) |
| Store their files on the profiles (optional) | `GRANT INSERT ON dbo.CandidateResumes TO bonc_autofill;` | The same in `RN_BoncNetwork_Prod`. See [The resume file on the profile](#the-resume-file-on-the-profile) |
| Turn it on (`deploy/.env`) | On by default | `LEGAL_STORED_RESUMES_ENABLED=true` |
| Who may call it | Anyone (open) | `LEGAL_STORED_RESUMES_LOCAL_ONLY=true`: only calls made on the server |
| Apply | `sudo bash deploy/update.sh` | `sudo bash deploy/update.sh` |

Why production is "on the server only": the bulk endpoints have no sign-in yet, and one call can rewrite many real profiles. Calls made on the server need no token. Calls from outside always come through nginx, which adds `X-Real-IP`, and are refused.

## Checking the result

- **Log on the server:** `sudo bash deploy/api-hits.sh 3h` (in the copy's folder) lists each batch and each save ("SAVED to the PRODUCTION database").
- **A user's profile** in SSMS:
  ```sql
  USE RN_BoncNetwork_Prod;
  DECLARE @u uniqueidentifier = '<UserRowId>';
  SELECT UpdatedAt, ResumeFileName, CurrentCompany, CurrentDesignation FROM dbo.CandidateProfiles WHERE UserId = @u;
  SELECT CompanyName, Designation, FromDate, ToDate FROM dbo.UserExperiences WHERE UserId = @u AND IsDeleted = 0;
  SELECT Kind, Name FROM dbo.CandidateSkills WHERE UserId = @u ORDER BY Kind, SortOrder;
  ```
- **On the website:** sign in as a test account whose resume was processed and open Work & Details.

## Good to know

- **The AI fills what the resume says.** A resume without jobs (a student's, with only projects) gets no experience. A resume with no languages leaves languages empty.
- **Quality checks found so far** are fixed in the rules. Before the first production run (three real resumes): company lines like `Pickl.AI – TransOrg Analytics`, numeric date ranges `05/2025 – 06/2025`, a work mode taken for a company, filler like "None specified", a grade taken for a degree. From the first production run: a job's description now keeps every bullet (BONC saves no separate outcomes per job), skills the model wrote inside one string, a long list of links mistaken for a repetition loop, a job at a company that also issued a certificate, a place or a wanted role saved as a job, job simulations and courses saved as jobs. Profiles saved before these fixes can be [refilled](#refill-after-an-improvement).
- **Dates the resume writes unclearly stay unclear** (e.g. a typo like `01/072022`).
- **Processed users can still edit** their profile on the website. A later run leaves an edited profile alone, because it is no longer pending.
