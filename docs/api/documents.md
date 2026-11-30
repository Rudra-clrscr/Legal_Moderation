# Documents

Upload a document once. The service reads it, splits it into chunks and indexes them; chat, risk analysis and summaries then work on its `doc_id`.

[Back to the overview](README.md) · Base URL `https://boncaistageapi.boncnetwork.com/svm` · All calls need `Authorization: Bearer <AuthToken>`

**Typical flow:** `POST /api/documents` → poll `GET /api/documents/{doc_id}` every 2–3 s until `status` is `ready` (or `failed`) → use the [analysis endpoints](analysis.md).

## The document object (`DocumentInfo`)

Returned by upload, list and get.

```json
{
  "doc_id": "3f6c2a9e8b7d4c1e",
  "filename": "service-agreement.pdf",
  "status": "ready",
  "doc_type": "legal",
  "category": "auto",
  "created_at": "2026-11-30T05:12:44.120Z",
  "updated_at": "2026-11-30T05:13:20.981Z",
  "chunk_count": 42,
  "parse_report": {
    "parser_used": "BONC Astra AI - Structural Vision Model (SVM)",
    "page_count": 12,
    "quality_score": 0.97,
    "low_text_pages": [],
    "warnings": []
  },
  "error": null
}
```

| Field | Meaning |
|---|---|
| `doc_id` | ID to use in every other call |
| `filename` | The uploaded file's name |
| `status` | `processing` → `ready`, or `failed` (then `error` says why) |
| `doc_type` | `legal` (default) or `normal`. Changes how risk analysis treats the document (see [Analysis](analysis.md#post-apidocumentsdoc_idrisk-analysis--risk-review)) |
| `category` | Free label you set at upload (default `auto`); stored and returned, not used by the AI |
| `chunk_count` | Number of indexed chunks (0 until ready) |
| `parse_report.parser_used` | How the text was read: `pypdf` (PDF with a text layer) or the Structural Vision Model (scans, images, poor text layers) |
| `parse_report.quality_score` | 0–1, how readable the extracted text is |
| `parse_report.low_text_pages` | Pages with little or no readable text |
| `parse_report.warnings` | Anything the reader wants you to know |
| `error` | `{"code", "message"}` when `status` is `failed` (e.g. `DOCUMENT_UNREADABLE`) |

---

## POST `/api/documents` — Upload a document

Accepts a file and starts reading it in the background. Returns at once with `status: "processing"`. The password check happens before the response, so a wrong or missing password fails straight away.

**Use it when** the user adds a contract or other document to analyse.

**Request:** `multipart/form-data`

| Field | Required | Description |
|---|---|---|
| `file` | yes | PDF, Word (`.doc`, `.docx`) or image (PNG, JPEG, TIFF). Type is detected from the content, not the name. Max 50 MB, 500 pages |
| `password` | no | Password for an encrypted PDF |
| `doc_type` | no | `legal` (default) or `normal` |
| `category` | no | Your own label, e.g. `NDA`, `invoice` |

**Response:** `202 Accepted` with a [document object](#the-document-object-documentinfo) (`status: "processing"`).

**Errors:**
- `413 FILE_TOO_LARGE`
- `415 UNSUPPORTED_FILE_TYPE`
- `422 PASSWORD_REQUIRED`, `INVALID_PASSWORD`, `DOCUMENT_UNREADABLE`, `TOO_MANY_PAGES`

Problems found later while reading appear as `status: "failed"` with `error`.

```bash
curl -X POST "$BASE/api/documents" -H "Authorization: Bearer $TOKEN" \
  -F "file=@service-agreement.pdf" -F "doc_type=legal" -F "category=MSA"
```

---

## GET `/api/documents` — List documents

All uploaded documents, with their status.

**Use it when** showing the user's document list.

**Response:** `200` with an array of [document objects](#the-document-object-documentinfo).

```bash
curl "$BASE/api/documents" -H "Authorization: Bearer $TOKEN"
```

---

## GET `/api/documents/{doc_id}` — Get one document

**Use it when** polling after an upload until `status` is `ready` or `failed`, or showing a document's details.

**Response:** `200` with a [document object](#the-document-object-documentinfo).

**Errors:** `404 DOCUMENT_NOT_FOUND`

```bash
curl "$BASE/api/documents/3f6c2a9e8b7d4c1e" -H "Authorization: Bearer $TOKEN"
```

---

## DELETE `/api/documents/{doc_id}` — Delete a document

Removes the file, its extracted text, its search index entries and any summary. A summary still running for it is stopped. This can't be undone.

**Use it when** the user removes a document.

**Response:** `204 No Content`.

**Errors:** `404 DOCUMENT_NOT_FOUND`

```bash
curl -X DELETE "$BASE/api/documents/3f6c2a9e8b7d4c1e" -H "Authorization: Bearer $TOKEN"
```

---

## GET `/api/documents/{doc_id}/chunks` — Inspect chunks

The pieces the document was split into, with section and page information. Chat and risk analysis search these.

**Use it when** checking why an answer missed something, or how a document was read. Not needed for normal app use.

**Response:** `200` with an array:

```json
[
  {
    "chunk_id": "3f6c2a9e8b7d4c1e:00007",
    "text": "4.1 Either party may terminate this Agreement ...",
    "doc_id": "3f6c2a9e8b7d4c1e",
    "chunk_index": 7,
    "header_path": "Master Services Agreement > 4. Term and Termination",
    "section_label": "Section 4.1",
    "section_title": "Termination for Convenience",
    "page_start": 5,
    "page_end": 5,
    "token_estimate": 180
  }
]
```

**Errors:**
- `404 DOCUMENT_NOT_FOUND`
- `409 DOCUMENT_NOT_READY`
