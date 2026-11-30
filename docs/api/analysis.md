# Analysis: chat, risk analysis, summary

These work on a document whose `status` is `ready` (see [Documents](documents.md)). Answers come only from that document, and every claim is cited.

[Back to the overview](README.md) · Base URL `https://boncaistageapi.boncnetwork.com/svm` · All calls need `Authorization: Bearer <AuthToken>`

| Endpoint | Style | Use for |
|---|---|---|
| `POST /api/documents/{doc_id}/chat` | Streams (SSE) | A question about the document |
| `POST /api/documents/{doc_id}/risk-analysis` | Streams (SSE) | A risk review (legal) or key insights (normal documents) |
| `POST` + `GET /api/documents/{doc_id}/summary` | Background job, poll | A full summary with per-section summaries |

Errors before a stream or job starts:
- `404 DOCUMENT_NOT_FOUND`
- `409 DOCUMENT_NOT_READY` (still processing, or failed)
- `503 MODEL_UNAVAILABLE` (BONC Astra AI not loaded yet; retry shortly)

See [Errors](README.md#errors).

## `engine` (optional, all three)

`"auto"` (default), `"cpu"` or `"gpu"`. The server has no GPU, so leave it out.

---

## POST `/api/documents/{doc_id}/chat` — Ask a question

Finds the passages of the document most relevant to the question, and streams an answer that cites them as `[S1]`, `[S2]`, …

**Use it when** the user asks something about a document, e.g. "What is the notice period for termination?"

**Request:** `application/json`

| Field | Required | Description |
|---|---|---|
| `question` | yes | 1–2000 characters |
| `top_k` | no | How many passages to consider, 1–20 (default 3). More can help broad questions but makes the answer slower |
| `engine` | no | See above |

```json
{"question": "What is the notice period for termination?"}
```

**Response:** `200`, `text/event-stream`. Events arrive in this order:

| Event | Data | What to do |
|---|---|---|
| `sources` | `{"sources": [Source, ...]}` | The passages given to the model (`S1`, `S2`, …). Keep them to show citations |
| `token` | `{"text": "..."}` | A piece of the answer. Many arrive; append them in order |
| `citations` | `{"citations": [Source, ...], "invalid_source_ids": ["S9"]}` | The sources the answer actually cited. `invalid_source_ids` lists citation markers that didn't match a passage (ignore or hide those markers) |
| `done` | `{"disclaimer": "...", "uncited": false}` | Finished. `uncited: true` means the answer cites nothing, so treat it with care |
| `error` | `{"code": "...", "message": "..."}` | Generation failed part-way; this ends the stream |

If nothing in the document matches, the answer is "The provided text does not contain passages relevant to this request." In that case `sources` is empty and `uncited` is `true`.

**Source object:**

```json
{
  "source_id": "S1",
  "chunk_id": "3f6c2a9e8b7d4c1e:00007",
  "section_label": "Section 4.1",
  "section_title": "Termination for Convenience",
  "header_path": ["Master Services Agreement", "4. Term and Termination"],
  "page_start": 5,
  "page_end": 5,
  "text": "4.1 Either party may terminate this Agreement on thirty (30) days' written notice ...",
  "score": 0.83,
  "citation": "Source: Section 4.1 — Termination for Convenience, p. 5"
}
```

`citation` is a ready-made label to show next to the answer, and `text` is the exact passage, for a "view source" popup.

```bash
curl -N -X POST "$BASE/api/documents/3f6c2a9e8b7d4c1e/chat" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"question": "What is the notice period for termination?"}'
```

---

## POST `/api/documents/{doc_id}/risk-analysis` — Risk review

Searches the document for risk areas and streams a review with a severity for each finding. Examples of risk areas: termination, liability, indemnity, payment, IP, confidentiality, auto-renewal.

What it looks for depends on the document's `doc_type`, which you set at upload:
- **`legal`** (default): risks for the chosen party.
- **`normal`**: key insights and findings instead of contract risks.

**Use it when** the user wants a quick risk check of a contract, optionally from one side's point of view or about one topic.

**Request:** `application/json`. All fields are optional, so `{}` is valid.

| Field | Description |
|---|---|
| `party` | Whose side to take, e.g. `"Customer"`, `"Licensee"` (max 200 characters) |
| `focus` | One topic to concentrate on, e.g. `"termination"` (max 500 characters) |
| `engine` | See above |

```json
{"party": "Customer", "focus": "liability"}
```

**Response:** `200`, `text/event-stream`. The events are the same as [chat](#post-apidocumentsdoc_idchat--ask-a-question), with one more event, **`risks`**, between `citations` and `done`:

```json
{"risks": [
  {
    "title": "Uncapped indemnity for IP claims",
    "severity": "High",
    "analysis": "The Customer must indemnify the Supplier for all IP claims without a cap ...",
    "source_ids": ["S2"],
    "invalid_source_ids": [],
    "citation_missing": false
  }
]}
```

| Field | Meaning |
|---|---|
| `severity` | `High`, `Medium`, `Low` or `Unspecified` |
| `source_ids` | Which `sources` back this finding; use them to show citations |
| `citation_missing` | `true` if the model gave no valid source for it, so flag it as unverified |

The `token` events carry the full review as readable text. `risks` is the same review in structured form, for cards or tables.

```bash
curl -N -X POST "$BASE/api/documents/3f6c2a9e8b7d4c1e/risk-analysis" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"party": "Customer"}'
```

---

## POST `/api/documents/{doc_id}/summary` — Start a summary

Starts summarising the whole document in the background. It summarises each section first, then the document as a whole. This can take minutes for long documents. The call returns at once.

**Use it when** the user asks for a summary. Then poll [GET summary](#get-apidocumentsdoc_idsummary--summary-progress-and-result).

**Request:** `application/json`. The body is optional.

| Field | Description |
|---|---|
| `force` | `true` to regenerate a summary that already exists. Default `false` returns the existing one |
| `engine` | See above |

**Response:** `202` with a [summary job](#the-summary-job-summaryjob). Starting again while a job is running returns that job. Starting again after it completed returns the finished summary, unless `force` is `true`.

```bash
curl -X POST "$BASE/api/documents/3f6c2a9e8b7d4c1e/summary" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" -d '{}'
```

---

## GET `/api/documents/{doc_id}/summary` — Summary progress and result

**Use it when** polling every few seconds after starting a summary. Use `progress_done` / `progress_total` for a progress bar, and stop when `status` is `completed` or `failed`.

**Response:** `200` with a [summary job](#the-summary-job-summaryjob).

**Errors:**
- `404 DOCUMENT_NOT_FOUND`
- `404 SUMMARY_NOT_FOUND`: no summary was started, or the service restarted since. Summaries are kept in memory, so start it again.

### The summary job (`SummaryJob`)

```json
{
  "doc_id": "3f6c2a9e8b7d4c1e",
  "status": "completed",
  "progress_done": 6,
  "progress_total": 6,
  "summary": "• **Parties**: ... [S1]\n• **Term**: ...",
  "section_summaries": [
    {"label": "Section 4 — Term and Termination", "page_start": 5, "page_end": 6, "summary": "..."}
  ],
  "error": null,
  "started_at": "2026-11-30T05:20:01.000Z",
  "completed_at": "2026-11-30T05:23:47.000Z",
  "disclaimer": "This is an automated legal analysis based on the provided document text. It is not legal advice. Consult a qualified lawyer before relying on it."
}
```

| Field | Meaning |
|---|---|
| `status` | `running`, `completed` or `failed` |
| `progress_done` / `progress_total` | Steps finished / total steps |
| `summary` | The whole-document summary (Markdown bullets), once completed |
| `section_summaries` | One summary per section, with its pages |
| `error` | `{"code", "message"}` when `failed` |
