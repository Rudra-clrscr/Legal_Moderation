# SVM Astra AI — API reference

SVM Astra AI is BONC's document AI: **BONC Astra AI - Structural Vision Model (SVM)**. It reads documents, including scanned ones, and answers questions about them with cited sources. It also flags risks, writes summaries, and fills a BONC user profile from a resume.

This folder describes every endpoint: what it does, what to send, what comes back, and when to use it. It follows the live Swagger docs, which also let you try each call:

| | Staging | Production |
|---|---|---|
| **Base URL** | `https://boncaistageapi.boncnetwork.com/svm` | `https://boncaiprodapi.boncnetwork.com/svm` |
| **Swagger (try it)** | https://boncaistageapi.boncnetwork.com/svm/docs | https://boncaiprodapi.boncnetwork.com/svm/docs |
| **OpenAPI spec** | https://boncaistageapi.boncnetwork.com/svm/openapi.json (snapshot: [openapi.json](openapi.json); import it into Postman) | https://boncaiprodapi.boncnetwork.com/svm/openapi.json |

Every path below is relative to the base URL. For example, `GET /api/documents` means `GET https://boncaistageapi.boncnetwork.com/svm/api/documents`.

## Pages

| Page | Covers |
|---|---|
| [Documents](documents.md) | Upload, list, get, delete documents; inspect chunks |
| [Analysis](analysis.md) | Chat (Q&A), risk analysis, document summary |
| [**Resume autofill guide**](../resume-autofill.md) | The whole feature on one page: every profile and admin endpoint, the result layout, admin how-tos |
| [**Profile endpoints**](profile-endpoints.md) | Every profile endpoint in one place: what each does, who calls it, sign-in |
| [Profile (resume autofill)](profile.md) | Fill the BONC user profile from a resume |
| [**Bulk resume processing**](bulk-resume-processing.md) | Fill the profiles of everyone who already uploaded a resume: the one command, the API, errors, setup |
| [**Production resume autofill**](prod-resume-jobs.md) | `https://boncaiprodapi.boncnetwork.com/svm/api/profile/resume-jobs` for www.boncnetwork.com: upload, follow, outcome codes, what a save replaces, examples |
| [Admin: autofill fields](admin.md) | Add and rename tabs; rename, move, turn off and add autofill fields; model instructions |
| [Admin: skills memory](field-memory.md) | The skills, tools and industries autofill knows: review names users added, block wrong ones, learn from BONC |
| [System](system.md) | Health check, engine setting |

## All endpoints

| Method | Path | What it does | Sign-in |
|---|---|---|---|
| GET | `/api/health` | Is the service up, is the AI model ready | Public |
| GET | `/api/engine` | Current generation engine setting | Admin |
| POST | `/api/engine` | Change the generation engine setting | Admin |
| POST | `/api/documents` | Upload a document; processing continues in the background | Admin |
| GET | `/api/documents` | List all documents | Admin |
| GET | `/api/documents/{doc_id}` | One document's status and parse report | Admin |
| DELETE | `/api/documents/{doc_id}` | Delete a document and everything derived from it | Admin |
| GET | `/api/documents/{doc_id}/chunks` | The text chunks the document was split into (debugging) | Admin |
| POST | `/api/documents/{doc_id}/chat` | Ask a question; the answer streams back with citations (SSE) | Admin |
| POST | `/api/documents/{doc_id}/risk-analysis` | Risk review with severity and citations (SSE) | Admin |
| POST | `/api/documents/{doc_id}/summary` | Start a summary job | Admin |
| GET | `/api/documents/{doc_id}/summary` | Summary job progress and result | Admin |
| POST | `/api/profile/resume-jobs` | One resume → profile, in the background: warm up, fill, save. Returns a `job_id` at once | **Open** |
| GET | `/api/profile/resume-jobs/{job_id}` | Resume job status and the profile so far (poll) | **Open** |
| GET | `/api/profile/resume-jobs/{job_id}/events` | The resume job live: fields arrive while the AI writes (SSE) | **Open** |
| DELETE | `/api/profile/resume-jobs/{job_id}` | Cancel a resume job | **Open** |
| POST, GET, DELETE | `/api/prod/profile/resume-jobs[/{job_id}[/events]]` | Staging server only, **temporary**: the old way to reach production. Production uses `boncaiprodapi` with the normal `/api/profile/resume-jobs` paths | **Open** |
| POST | `/api/profile/stored-resumes/process` | Backend team: process the resumes job seekers already uploaded and save them to their profiles. On production only from the server itself ([how](profile-endpoints.md#on-production-run-it-on-the-server)) | **Open** |
| GET | `/api/profile/stored-resumes/batches/{batch_id}` | Stored-resume batch progress and results (poll) | **Open** |
| DELETE | `/api/profile/stored-resumes/batches/{batch_id}` | Cancel a stored-resume batch | **Open** |
| POST | `/api/profile/stored-resumes/attach` | Store job application resumes on the profiles filled from them ([how](bulk-resume-processing.md#the-resume-file-on-the-profile)) | **Open** |
| POST | `/api/profile/extract-resume` | Unified endpoint: auto-warmup + resume → BONC profile fields (JSON or SSE via `stream=true` / `Accept: text/event-stream`), plus optional SQL DB save / sandbox | Admin |
| GET | `/api/profile/fields` | The autofill form layout: tabs and fields in order | Admin |
| GET | `/api/admin/profile-fields` | The full field layout, including fields that are off | Admin |
| PUT | `/api/admin/profile-fields` | Save the field layout | Admin |
| POST | `/api/admin/profile-fields/prompt-preview` | Preview the model prompt for a layout | Admin |
| POST | `/api/admin/profile-fields/reset` | Back to the built-in layout | Admin |
| GET | `/api/admin/field-memory` | Skills memory summary | Admin |
| GET, POST | `/api/admin/field-memory/terms` | List or add known skills and tools | Admin |
| PATCH | `/api/admin/field-memory/terms/{term_id}` | Rename, make a skill or tool, approve or block | Admin |
| GET, POST | `/api/admin/field-memory/industry-terms` | List or add employer → industry mappings | Admin |
| PATCH | `/api/admin/field-memory/industry-terms/{term_id}` | Change or approve an industry mapping | Admin |
| POST | `/api/admin/field-memory/sync` | Learn from BONC's lists and users' edits now (read only) | Admin |
| POST | `/api/admin/field-memory/preview` | The known names a resume text contains | Admin |
| GET | `/api/admin/sql-schemas` | List registered target SQL schemas (including `bonc_mssql` preset) and DB configuration status | Admin |
| POST | `/api/admin/sql-schemas/import` | Import a custom SQL DDL, MSSQL CSV, or JSON schema and auto-map columns | Admin |
| POST | `/api/admin/sql-schemas/{schema_id}/activate` | Set the active target SQL schema | Admin |
| DELETE | `/api/admin/sql-schemas/{schema_id}` | Delete a custom SQL schema | Admin |
| POST | `/api/admin/sql-schemas/preview` | Preview mapped SQL or run against the isolated SQLite sandbox DB | Admin |

## Sign-in

This service has no login of its own. Users sign in on BONC (`POST https://api.boncnetwork.com/api/userService/login`) and send the `AuthToken` from that response with every call:

```
Authorization: Bearer <AuthToken>
```

Each token is checked with BONC .NET (`getUserDetail`). A request is allowed only when the token is valid, the account is active, and the user has the **Admin** or **SuperAdmin** role. An accepted token is trusted for 60 seconds before it is checked again, so signing out of BONC takes up to a minute to reach this API.

| Status | Body | Meaning |
|---|---|---|
| 401 | `{"detail": "Invalid or inactive token."}` | Missing, invalid, expired or signed-out token, or a deactivated account |
| 403 | `{"detail": "Admin access required."}` | Signed in, but not Admin or SuperAdmin |
| 503 | `{"detail": "Authentication service unavailable."}` | BONC .NET could not be reached, or answered unexpectedly. Retry later |

Public, no token needed: `/api/health`, `/docs`, `/redoc`, `/openapi.json`, and for now the resume endpoints marked **Open** above (`/api/profile/resume-jobs/...`, `/api/profile/stored-resumes/...` and, temporarily on the staging server, `/api/prod/profile/resume-jobs/...`). Those can be locked again with `LEGAL_RESUME_ENDPOINTS_OPEN=false` in the server's `.env`.

**In Swagger:** click **Authorize**, paste the `AuthToken` (without the word `Bearer`), then use **Try it out**.

**From a browser:** the BONC sites can call the API directly. CORS allows `https://www.boncnetwork.com`, `https://boncnetwork.com`, `https://stage.boncnetwork.com`, `https://admin.boncnetwork.com`, `https://stageadmin.boncnetwork.com` and `http://localhost:5173`, with the `Authorization` and `Content-Type` headers and no cookies. Calls from servers (e.g. the .NET backend) don't need CORS. When a browser blocks a call, `GET /api/cors-check` (readable from any page, no token) says why, with a code such as `CORS_ORIGIN_NOT_ALLOWED`. See [Calling from a browser (CORS)](profile-endpoints.md#calling-from-a-browser-cors).

## Errors

The service's own errors have this shape:

```json
{"error": {"code": "DOCUMENT_NOT_FOUND", "message": "Document 'abc' not found."}}
```

| HTTP | `code` | When |
|---|---|---|
| 404 | `DOCUMENT_NOT_FOUND` | Unknown `doc_id` |
| 404 | `SUMMARY_NOT_FOUND` | No summary was started for this document |
| 409 | `FIELD_CONFIG_CONFLICT` | Someone saved the field layout after you loaded it |
| 409 | `DOCUMENT_NOT_READY` | The document is still processing (or failed); wait for `status: "ready"` |
| 413 | `FILE_TOO_LARGE` | Over 50 MB (documents) or 10 MB (resumes) |
| 415 | `UNSUPPORTED_FILE_TYPE` | Not a PDF, Word (`.doc`/`.docx`) or image file |
| 422 | `PASSWORD_REQUIRED` | The PDF is password-protected; upload again with `password` |
| 422 | `INVALID_PASSWORD` | The password is wrong |
| 422 | `DOCUMENT_UNREADABLE` | Empty, damaged, or no text could be read |
| 422 | `TOO_MANY_PAGES` | Over 500 pages |
| 422 | `PROMPT_TOO_LONG` | The input is too long for the model |
| 422 | `INVALID_FIELD_CONFIG` | The field layout has problems (`details.problems` lists them) |
| 503 | `MODEL_UNAVAILABLE` | BONC Astra AI is not loaded yet (e.g. just after a restart). Retry shortly |
| 500 | `GENERATION_FAILED` / `INTERNAL_ERROR` | Unexpected failure |

Other shapes:
- **Request validation errors** (a missing field, a value out of range) are FastAPI's `422` with `{"detail": [ ... ]}`, which lists each bad field.
- **Sign-in errors** use `{"detail": "..."}` (see above).
- **Streaming endpoints** that fail after the stream has started send an `error` event instead of an HTTP status (see [Streaming](#streaming-server-sent-events)).

## Streaming (Server-Sent Events)

Chat, risk analysis and the streaming resume endpoint answer with `Content-Type: text/event-stream` over a **POST**. Each event looks like this:

```
event: token
data: {"text": "The notice period is "}

```

The browser's `EventSource` only supports GET, so read the stream with `fetch`:

```js
async function postSSE(url, { token, json, form }, onEvent) {
  const res = await fetch(url, {
    method: "POST",
    headers: { Authorization: `Bearer ${token}`, ...(json ? { "Content-Type": "application/json" } : {}) },
    body: json ? JSON.stringify(json) : form,
  });
  if (!res.ok) throw await res.json();            // 401/403/404/409/503 arrive before the stream starts
  const reader = res.body.pipeThrough(new TextDecoderStream()).getReader();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += value;
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const block = buf.slice(0, i); buf = buf.slice(i + 2);
      const event = /^event: (.*)$/m.exec(block)?.[1];
      const data = /^data: (.*)$/m.exec(block)?.[1];
      if (event && data) onEvent(event, JSON.parse(data));
    }
  }
}
```

With curl, add `-N` to see the events as they arrive.

## Good to know

- **Speed.** The AI runs on the server's CPU:
  - Chat answers start in a few seconds and stream word by word.
  - Resume autofill takes about 1.5 minutes, with the first fields after about 10 seconds.
  - Summaries of long documents take minutes.
  - Keep HTTP timeouts at least 15 minutes for streaming and summary calls.
- **One at a time.** The model answers one request at a time; others wait their turn.
- **First scanned document after a restart is slow.** The Structural Vision Model loads on first use.
- **Upload limits.** Documents up to 50 MB and 500 pages; resumes up to 10 MB.
- **Answers are grounded.** Chat and risk analysis only use the uploaded document, and cite it with `[S1]`, `[S2]`, … markers that map to the `sources` / `citations` events. Analysis results carry a disclaimer (not legal advice).
