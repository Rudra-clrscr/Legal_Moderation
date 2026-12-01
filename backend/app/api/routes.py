"""HTTP API. Chat and risk analysis stream Server-Sent Events over a POST response."""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from fastapi import APIRouter, Depends, File, Form, Path as ApiPath, Query, Request, Response, UploadFile
from fastapi.responses import StreamingResponse

from app.container import Container
from app.errors import DocumentUnreadableError, FileTooLargeError, LegalBotError
from app.profile_schemas import BONCProfileExtraction
from app.schemas import (
    ChatRequest,
    DocumentChunk,
    DocumentInfo,
    EngineSelectRequest,
    EngineStatusResponse,
    EngineUpdateResponse,
    ErrorResponse,
    HealthResponse,
    RiskAnalysisRequest,
    SummaryJob,
    SummaryRequest,
    WarmupResponse,
)
from app.services.analysis_service import StreamEvent
from app.services.profile_extractor import (
    PROFILE_SYSTEM_PROMPT,
    ProfileExtractionService,
    build_profile_prompt,
    profile_output_schema,
)
from app.services.profile_fields import (
    FormLayout,
    ProfileFieldConfig,
    ProfileFieldConfigUpdate,
    ProfileFieldStore,
    PromptPreview,
    apply_layout,
    form_layout,
    normalise,
)

logger = logging.getLogger(__name__)
router = APIRouter()

_UPLOAD_READ_SIZE = 1024 * 1024
_SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}


class EventStreamResponse(StreamingResponse):
    """StreamingResponse with ``text/event-stream`` media type for accurate OpenAPI docs."""

    media_type = "text/event-stream"

_DOC_ID_PARAM = ApiPath(
    ...,
    description="32-character hexadecimal document identifier returned by `POST /api/documents`.",
    examples=["4f41dd0584854c85975a75fde4d27946"],
)


def _err(description: str) -> dict[str, Any]:
    return {"model": ErrorResponse, "description": description}


def _sse_response(description: str, example: str) -> dict[int | str, dict[str, Any]]:
    return {
        200: {
            "description": description,
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                    "example": example,
                }
            },
        }
    }


def get_container(request: Request) -> Container:
    return request.app.state.container


def format_sse(event: str, data: dict[str, Any]) -> str:
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False, default=str)}\n\n"


async def _sse(events: AsyncIterator[StreamEvent]) -> AsyncIterator[str]:
    try:
        async for event in events:
            yield format_sse(event.event, event.data)
    except LegalBotError as exc:
        yield format_sse("error", exc.to_dict())
    except Exception:
        logger.exception("Stream failed")
        yield format_sse("error", {"code": "INTERNAL_ERROR", "message": "Unexpected error during analysis."})


# --- Health & Engine ------------------------------------------------------------------
@router.get(
    "/health",
    tags=["Health & Engine"],
    summary="Service health & capabilities",
    description=(
        "Reports API availability, **BONC Astra AI** model readiness, the active vision model, "
        "installed document parsers, and available Word-to-PDF converters."
    ),
    response_model=HealthResponse,
)
async def health(c: Container = Depends(get_container)) -> dict[str, Any]:
    return {
        "status": "ok",
        "llm": c.llm.status,
        "vision_model": c.settings.vision_model_name,
        # The SVM parsers appear under the product name (see app.branding.public_parser_name).
        "parsers_available": c.parser.public_strategies(),
        "word_converters": c.parser.available_office_backends(),
    }


@router.get(
    "/engine",
    tags=["Health & Engine"],
    summary="Get active inference engine",
    description="Returns the current default inference engine preference (`auto`, `gpu`, or `cpu`) and active provider.",
    response_model=EngineStatusResponse,
)
async def get_engine(c: Container = Depends(get_container)) -> dict[str, str]:
    return {
        "engine": getattr(c.llm, "default_engine", "auto"),
        "provider": c.llm.status.get("provider", "unknown") or "unknown",
    }


@router.post(
    "/engine",
    tags=["Health & Engine"],
    summary="Set default inference engine",
    description="Updates the default execution engine (`auto`, `gpu`, or `cpu`) used when analysis requests omit `engine`.",
    response_model=EngineUpdateResponse,
)
async def set_engine(body: EngineSelectRequest, c: Container = Depends(get_container)) -> dict[str, str]:
    c.llm.default_engine = body.engine
    return {"engine": body.engine, "status": "ok"}


# --- Documents ------------------------------------------------------------------------
@router.post(
    "/documents",
    status_code=202,
    tags=["Documents"],
    summary="Upload and ingest a document",
    description=(
        "Accepts PDF, Word (`.doc`/`.docx`), or image (`.png`, `.jpg`, `.jpeg`, `.tif`, `.tiff`) files. "
        "File validation, PDF decryption, and format conversion run synchronously before returning `202 Accepted`; "
        "OCR/text extraction, chunking, and vector indexing proceed in the background. Poll `GET /api/documents/{doc_id}` "
        "until `status` becomes `ready` or `failed`."
    ),
    response_model=DocumentInfo,
    responses={
        413: _err("File exceeds the configured `max_upload_mb` limit (`FILE_TOO_LARGE`)."),
        415: _err("Unsupported file type (`UNSUPPORTED_FILE_TYPE`)."),
        422: _err(
            "Encrypted PDF requires a password (`PASSWORD_REQUIRED`), password failed (`INVALID_PASSWORD`), "
            "page limit exceeded (`TOO_MANY_PAGES`), or file is unreadable (`DOCUMENT_UNREADABLE`)."
        ),
        500: _err("Empty file or unexpected ingestion failure (`INTERNAL_ERROR`)."),
    },
)
async def upload_document(
    file: UploadFile = File(..., description="Document file to ingest (PDF, Word, or image)."),
    password: str | None = Form(default=None, description="Optional password for encrypted PDF or Word files."),
    doc_type: str | None = Form(
        default=None,
        description="Document workspace type: `legal` (contracts/clauses) or `normal` (general documents).",
    ),
    category: str | None = Form(
        default=None,
        description="Optional document category tag (e.g. `auto`, `nda`, `msa`, `payment`, `employment`, `compliance`).",
    ),
    c: Container = Depends(get_container),
) -> DocumentInfo:
    c.settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = c.settings.tmp_dir / uuid.uuid4().hex
    try:
        size = 0
        with tmp_path.open("wb") as out:
            while chunk := await file.read(_UPLOAD_READ_SIZE):
                size += len(chunk)
                if size > c.settings.max_upload_bytes:
                    raise FileTooLargeError(f"The file exceeds the {c.settings.max_upload_mb} MB limit.")
                out.write(chunk)
        if size == 0:
            raise LegalBotError("The uploaded file is empty.")
        info = await c.ingestion.ingest(tmp_path, file.filename, password or None)
        if doc_type or category:
            info = c.registry.update(
                info.doc_id,
                doc_type=doc_type or "legal",
                category=category or "auto",
            )
        return info
    finally:
        tmp_path.unlink(missing_ok=True)


@router.get(
    "/documents",
    tags=["Documents"],
    summary="List all documents",
    description="Returns metadata and processing status for all uploaded documents.",
    response_model=list[DocumentInfo],
)
async def list_documents(c: Container = Depends(get_container)) -> list[DocumentInfo]:
    return c.registry.list()


@router.get(
    "/documents/{doc_id}",
    tags=["Documents"],
    summary="Get document status and parse report",
    description="Returns the document record, processing status (`processing`, `ready`, `failed`), chunk count, and parse report.",
    response_model=DocumentInfo,
    responses={404: _err("Document ID not found (`DOCUMENT_NOT_FOUND`).")},
)
async def get_document(doc_id: str = _DOC_ID_PARAM, c: Container = Depends(get_container)) -> DocumentInfo:
    return c.registry.get(doc_id)


@router.delete(
    "/documents/{doc_id}",
    status_code=204,
    tags=["Documents"],
    summary="Delete a document",
    description="Cancels any active summary job, removes indexed vectors from ChromaDB, and deletes the document record and stored files.",
    responses={404: _err("Document ID not found (`DOCUMENT_NOT_FOUND`).")},
)
async def delete_document(doc_id: str = _DOC_ID_PARAM, c: Container = Depends(get_container)) -> Response:
    c.registry.get(doc_id)
    c.summaries.cancel(doc_id)
    await c.vector_store.delete_document(doc_id)
    c.registry.delete(doc_id)
    return Response(status_code=204)


@router.get(
    "/documents/{doc_id}/chunks",
    tags=["Documents"],
    summary="Inspect document chunks",
    description="Returns the clause- and heading-aware Markdown chunks indexed for the document (useful when inspecting parsing/chunking quality).",
    response_model=list[DocumentChunk],
    responses={
        404: _err("Document ID not found (`DOCUMENT_NOT_FOUND`)."),
        409: _err("Document is still processing or failed ingestion (`DOCUMENT_NOT_READY`)."),
    },
)
async def list_chunks(doc_id: str = _DOC_ID_PARAM, c: Container = Depends(get_container)) -> list[dict[str, Any]]:
    """Inspect how a document was chunked (useful when tuning parsing/chunking)."""
    c.registry.require_ready(doc_id)
    chunks = await c.vector_store.get_document_chunks(doc_id)
    return [{"chunk_id": ch.chunk_id, "text": ch.text, **ch.to_metadata()} for ch in chunks]


# --- Analysis (SSE) ----------------------------------------------------------------------
@router.post(
    "/documents/{doc_id}/chat",
    tags=["Analysis (SSE)"],
    summary="Ask a question about a document (SSE)",
    description=(
        "Retrieves relevant chunks and streams a citation-grounded answer via Server-Sent Events (`text/event-stream`).\n\n"
        "**SSE events emitted in order:**\n"
        "- `sources`: `{ \"sources\": SourceChunk[] }` — all excerpts passed to the model\n"
        "- `token`: `{ \"text\": string }` — streamed response tokens\n"
        "- `citations`: `{ \"citations\": SourceChunk[], \"invalid_source_ids\": string[] }` — validated `[S#]` citations\n"
        "- `done`: `{ \"disclaimer\": string, \"uncited\": boolean }`\n"
        "- `error`: `{ \"code\": string, \"message\": string }` (if an error occurs mid-stream)"
    ),
    response_class=EventStreamResponse,
    responses={
        **_sse_response(
            "Server-Sent Events stream for citation-grounded Q&A.",
            'event: sources\ndata: {"sources": [{"source_id": "S1", "section_label": "Section 3.1"}]}\n\n'
            'event: token\ndata: {"text": "The Supplier may terminate [S1]."}\n\n'
            'event: citations\ndata: {"citations": [{"source_id": "S1"}], "invalid_source_ids": []}\n\n'
            'event: done\ndata: {"disclaimer": "...", "uncited": false}\n\n',
        ),
        404: _err("Document ID not found (`DOCUMENT_NOT_FOUND`)."),
        409: _err("Document is not ready (`DOCUMENT_NOT_READY`)."),
        503: _err("LLM model is not loaded or unavailable (`MODEL_UNAVAILABLE`)."),
    },
)
async def chat(
    body: ChatRequest, doc_id: str = _DOC_ID_PARAM, c: Container = Depends(get_container)
) -> EventStreamResponse:
    c.registry.require_ready(doc_id)
    await c.llm.ensure_ready()  # fail with a proper HTTP status before the stream starts
    events = c.analysis.stream_answer(doc_id, body.question, body.top_k, engine=body.engine)
    return EventStreamResponse(_sse(events), headers=_SSE_HEADERS)


@router.post(
    "/documents/{doc_id}/risk-analysis",
    tags=["Analysis (SSE)"],
    summary="Run contract risk or insights analysis (SSE)",
    description=(
        "Runs multi-query retrieval across key clause families (or general insights queries when `doc_type == \"normal\"`) "
        "and streams structured findings via Server-Sent Events (`text/event-stream`).\n\n"
        "**SSE events emitted in order:**\n"
        "- `sources`: `{ \"sources\": SourceChunk[] }`\n"
        "- `token`: `{ \"text\": string }`\n"
        "- `citations`: `{ \"citations\": SourceChunk[], \"invalid_source_ids\": string[] }`\n"
        "- `risks`: `{ \"risks\": RiskFinding[] }` — parsed findings with severity and `citation_missing` flags\n"
        "- `done`: `{ \"disclaimer\": string, \"uncited\": boolean }`\n"
        "- `error`: `{ \"code\": string, \"message\": string }`"
    ),
    response_class=EventStreamResponse,
    responses={
        **_sse_response(
            "Server-Sent Events stream for structured risk or insights analysis.",
            'event: sources\ndata: {"sources": [{"source_id": "S3", "section_label": "Section 3.1"}]}\n\n'
            'event: token\ndata: {"text": "### Risk 1: Termination for convenience..."}\n\n'
            'event: risks\ndata: {"risks": [{"title": "Termination for convenience", "severity": "High", "source_ids": ["S3"], "citation_missing": false}]}\n\n'
            'event: done\ndata: {"disclaimer": "...", "uncited": false}\n\n',
        ),
        404: _err("Document ID not found (`DOCUMENT_NOT_FOUND`)."),
        409: _err("Document is not ready (`DOCUMENT_NOT_READY`)."),
        503: _err("LLM model is not loaded or unavailable (`MODEL_UNAVAILABLE`)."),
    },
)
async def risk_analysis(
    body: RiskAnalysisRequest, doc_id: str = _DOC_ID_PARAM, c: Container = Depends(get_container)
) -> EventStreamResponse:
    doc = c.registry.require_ready(doc_id)
    await c.llm.ensure_ready()
    is_normal = (getattr(doc, "doc_type", "legal") == "normal")
    events = c.analysis.stream_risk_analysis(
        doc_id, body.party, body.focus, engine=body.engine, is_normal_doc=is_normal
    )
    return EventStreamResponse(_sse(events), headers=_SSE_HEADERS)


# --- Summary (background job) --------------------------------------------------------------
@router.post(
    "/documents/{doc_id}/summary",
    status_code=202,
    tags=["Summaries"],
    summary="Start map-reduce summary job",
    description=(
        "Starts (or returns an existing) background map-reduce summarization job for a ready document. "
        "Set `{\"force\": true}` to regenerate an already completed summary. Poll `GET /api/documents/{doc_id}/summary` for progress."
    ),
    response_model=SummaryJob,
    responses={
        404: _err("Document ID not found (`DOCUMENT_NOT_FOUND`)."),
        409: _err("Document is not ready (`DOCUMENT_NOT_READY`)."),
        503: _err("LLM model is not loaded or unavailable (`MODEL_UNAVAILABLE`)."),
    },
)
async def start_summary(
    doc_id: str = _DOC_ID_PARAM, body: SummaryRequest | None = None, c: Container = Depends(get_container)
) -> SummaryJob:
    c.registry.require_ready(doc_id)
    await c.llm.ensure_ready()
    return c.summaries.start(doc_id, force=bool(body and body.force))


@router.get(
    "/documents/{doc_id}/summary",
    tags=["Summaries"],
    summary="Get summary job status & result",
    description="Returns the current progress (`progress_done` / `progress_total`) and completed executive & per-section summaries.",
    response_model=SummaryJob,
    responses={
        404: _err("Document ID not found (`DOCUMENT_NOT_FOUND`) or no summary started yet (`SUMMARY_NOT_FOUND`)."),
    },
)
async def get_summary(doc_id: str = _DOC_ID_PARAM, c: Container = Depends(get_container)) -> SummaryJob:
    c.registry.get(doc_id)
    job = c.summaries.get(doc_id)
    if job is None:
        raise _NoSummary()
    return job


class _NoSummary(LegalBotError):
    code = "SUMMARY_NOT_FOUND"
    status_code = 404

    def __init__(self) -> None:
        super().__init__("No summary has been generated for this document yet.")


_RESUME_SUFFIXES = {".pdf", ".doc", ".docx", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp"}


# --- BONC Profile ---------------------------------------------------------------------
_warmups: set[asyncio.Task] = set()


@router.post(
    "/profile/warmup",
    status_code=202,
    tags=["BONC Profile"],
    summary="Warm up profile extraction model",
    description="Called when the profile page opens so **BONC Astra AI** is loaded before a resume is uploaded.",
    response_model=WarmupResponse,
)
async def warm_up_profile_model(c: Container = Depends(get_container)) -> dict[str, str]:
    """Called when the profile page opens, so the model is loaded before a resume is uploaded."""

    async def run() -> None:
        try:
            await _profile_extractor(c).warm_up(_field_store(c).get())
        except Exception as exc:  # best effort: the upload loads the model anyway
            logger.info("Profile model warm-up skipped: %s", exc)

    task = asyncio.create_task(run())
    _warmups.add(task)
    task.add_done_callback(_warmups.discard)
    return {"status": "warming"}


async def _save_resume_upload(file: UploadFile, c: Container) -> Path:
    c.settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    raw_suffix = Path(file.filename or "").suffix.lower()
    suffix = raw_suffix if raw_suffix in _RESUME_SUFFIXES else ""
    tmp_path = c.settings.tmp_dir / f"resume_{uuid.uuid4().hex}{suffix}"
    try:
        size = 0
        with tmp_path.open("wb") as out:
            while chunk := await file.read(_UPLOAD_READ_SIZE):
                size += len(chunk)
                if size > c.settings.max_resume_upload_bytes:
                    raise FileTooLargeError(
                        f"Resumes must be {c.settings.max_resume_upload_mb} MB or smaller."
                    )
                out.write(chunk)
        if size == 0:
            raise DocumentUnreadableError("The uploaded resume file is empty.")
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return tmp_path


def _profile_extractor(c: Container) -> ProfileExtractionService:
    return c.profile_extractor or ProfileExtractionService(c.parser, c.llm, c.settings)


def _field_store(c: Container) -> ProfileFieldStore:
    if c.profile_fields is None:
        c.profile_fields = ProfileFieldStore(c.settings.profile_fields_file)
    return c.profile_fields


Layout = Literal["configured", "canonical"]
_LAYOUT_QUERY = Query(
    "configured",
    description="`configured` (default): grouped by the admin's tabs and keys, with custom fields "
    "(see `GET /api/profile/fields`); by default the BONC profile page's tabs: `basic_details`, `networking`, "
    "`work_details` (Work & Details) and `career_preferences`. `canonical`: the fixed `BONCProfileExtraction` shape, "
    "without custom fields.",
)


def _shape(profile: BONCProfileExtraction, custom: dict[str, Any] | None, fields: ProfileFieldConfig,
           layout: Layout, *, partial: bool = False) -> dict[str, Any]:
    data = profile.model_dump(mode="json", exclude={"profile_image"} if partial else None)
    return data if layout == "canonical" else apply_layout(data, custom or {}, fields)


def _actor(request: Request) -> str | None:
    admin = getattr(request.state, "admin", None)
    return str(admin.get("adminId")) if isinstance(admin, dict) and admin.get("adminId") else None


@router.post(
    "/profile/extract-resume",
    tags=["BONC Profile"],
    summary="Extract BONC profile from resume (JSON)",
    description=(
        "Parses an uploaded resume (PDF, `.doc`/`.docx`, or image), applies deterministic text-grounding corrections, "
        "extracts any embedded portrait photo, and returns a validated `BONCProfileExtraction` JSON payload.\n\n"
        "`primary_phone_number` (optional) is the user's registered number; an alternate number on the resume that matches it is omitted."
    ),
    response_model=None,
    responses={
        200: {
            "model": BONCProfileExtraction,
            "description": "The profile, grouped by the field layout's tabs (see `GET /api/profile/fields`): by default "
            "Basic Details, Networking, Work & Details and Career Preferences. With `layout=canonical` it has exactly "
            "this shape.",
        },
        413: _err("Resume exceeds `max_resume_upload_mb` (`FILE_TOO_LARGE`)."),
        415: _err("Unsupported resume file type (`UNSUPPORTED_FILE_TYPE`)."),
        422: _err("Resume could not be read or decrypted (`DOCUMENT_UNREADABLE`, `PASSWORD_REQUIRED`, `INVALID_PASSWORD`)."),
        500: _err("LLM output could not be parsed (`GENERATION_FAILED`)."),
        503: _err("LLM model is unavailable (`MODEL_UNAVAILABLE`)."),
    },
)
async def extract_resume(
    file: UploadFile = File(..., description="Resume file (PDF, Word `.doc`/`.docx`, or image)."),
    primary_phone_number: str | None = Form(
        default=None,
        description="Optional registered primary phone number used to suppress duplicate alternate phone numbers.",
    ),
    layout: Layout = _LAYOUT_QUERY,
    c: Container = Depends(get_container),
) -> dict[str, Any]:
    tmp_path = await _save_resume_upload(file, c)
    fields = _field_store(c).get()
    try:
        profile, custom = await _profile_extractor(c).extract_with_custom(
            tmp_path, primary_phone=primary_phone_number, fields=fields
        )
    finally:
        tmp_path.unlink(missing_ok=True)
    return _shape(profile, custom, fields, layout)


@router.post(
    "/profile/extract-resume/stream",
    tags=["BONC Profile"],
    summary="Extract BONC profile from resume (SSE)",
    description=(
        "Streams resume extraction progress and partial `BONCProfileExtraction` snapshots via Server-Sent Events (`text/event-stream`).\n\n"
        "**SSE events:**\n"
        "- `stage`: `{\"stage\": \"reading\" | \"extracting\"}`\n"
        "- `partial`: the profile so far, without `profile_image`, while the model is generating\n"
        "- `result`: the full profile (identical to `POST /api/profile/extract-resume`)\n"
        "- `error`: `{\"code\", \"message\", \"status\"}`\n\n"
        "`primary_phone_number` works the same as in `/api/profile/extract-resume`."
    ),
    response_class=EventStreamResponse,
    responses={
        **_sse_response(
            "Server-Sent Events stream for live resume profile extraction.",
            'event: stage\ndata: {"stage": "reading"}\n\n'
            'event: stage\ndata: {"stage": "extracting"}\n\n'
            'event: partial\ndata: {"basic_details": {"first_name": "Aarav"}}\n\n'
            'event: result\ndata: {"basic_details": {"first_name": "Aarav", "last_name": "Mehta"}}\n\n',
        ),
        413: _err("Resume exceeds `max_resume_upload_mb` (`FILE_TOO_LARGE`)."),
        422: _err("Empty resume upload (`DOCUMENT_UNREADABLE`)."),
    },
)
async def extract_resume_stream(
    file: UploadFile = File(..., description="Resume file (PDF, Word `.doc`/`.docx`, or image)."),
    primary_phone_number: str | None = Form(
        default=None,
        description="Optional registered primary phone number used to suppress duplicate alternate phone numbers.",
    ),
    layout: Layout = _LAYOUT_QUERY,
    c: Container = Depends(get_container),
) -> EventStreamResponse:
    tmp_path = await _save_resume_upload(file, c)
    extractor = _profile_extractor(c)
    fields = _field_store(c).get()

    async def events() -> AsyncIterator[str]:
        stream = extractor.extract_events(tmp_path, primary_phone=primary_phone_number, fields=fields)
        try:
            async for event in stream:
                if event.kind == "stage":
                    yield format_sse("stage", {"stage": event.stage})
                else:
                    data = _shape(event.profile, event.custom, fields, layout, partial=event.kind == "partial")
                    yield format_sse(event.kind, data)
        except LegalBotError as exc:
            yield format_sse("error", {**exc.to_dict(), "status": exc.status_code})
        except Exception:
            logger.exception("Resume extraction stream failed")
            yield format_sse("error", {"code": "INTERNAL_ERROR", "message": "Unexpected error while reading the resume.", "status": 500})
        finally:
            await stream.aclose()
            tmp_path.unlink(missing_ok=True)

    return EventStreamResponse(events(), headers=_SSE_HEADERS)


# --- Autofill field layout (admin) ------------------------------------------------------------
@router.get(
    "/profile/fields",
    tags=["BONC Profile"],
    summary="Autofill form layout",
    description=(
        "The tabs and fields the autofill result contains, in order, as set by an admin: each field's key, label, "
        "type (`text`, `number`, `date`, `boolean`, `select`, `multiselect`, `list`, `group_list`) and allowed values. "
        "A frontend draws the profile form from this, so renamed, moved, turned-off and new fields need no code change."
    ),
    response_model=FormLayout,
)
async def get_profile_form(c: Container = Depends(get_container)) -> dict[str, Any]:
    return form_layout(_field_store(c).get())


_ADMIN_TAG = "Admin: Autofill fields"


@router.get(
    "/admin/profile-fields",
    tags=[_ADMIN_TAG],
    summary="Get the field layout",
    description="Every autofill field (also the turned-off ones), with its tab, key, label, model hint and read-only details.",
    response_model=ProfileFieldConfig,
)
async def get_field_config(c: Container = Depends(get_container)) -> ProfileFieldConfig:
    return _field_store(c).get()


@router.put(
    "/admin/profile-fields",
    tags=[_ADMIN_TAG],
    summary="Save the field layout",
    description=(
        "Saves the whole layout: tabs (order, names) and fields (order, tab, key, label, on/off, model hint). "
        "Add a field with an ID starting with `custom.` and a type; remove a custom field by leaving it out. "
        "Built-in fields can't be deleted (turn them off). Send the `version` you loaded: if someone saved since, "
        "the answer is 409 and nothing changes. Takes effect on the next resume."
    ),
    response_model=ProfileFieldConfig,
    responses={
        409: _err("Someone saved a newer version first (`FIELD_CONFIG_CONFLICT`). Reload and apply your changes again."),
        422: _err("The layout has problems (`INVALID_FIELD_CONFIG`); `details.problems` lists them all."),
    },
)
async def save_field_config(
    body: ProfileFieldConfigUpdate, request: Request, c: Container = Depends(get_container)
) -> ProfileFieldConfig:
    saved = _field_store(c).save(body, actor=_actor(request))
    logger.info("Profile field layout saved: version %d by %s", saved.version, saved.updated_by or "unknown")
    return saved


@router.post(
    "/admin/profile-fields/reset",
    tags=[_ADMIN_TAG],
    summary="Reset the field layout",
    description="Back to the built-in layout (the profile page's tabs, keys, labels and on/off settings), with no hints and no custom fields.",
    response_model=ProfileFieldConfig,
)
async def reset_field_config(request: Request, c: Container = Depends(get_container)) -> ProfileFieldConfig:
    return _field_store(c).reset(actor=_actor(request))


@router.post(
    "/admin/profile-fields/prompt-preview",
    tags=[_ADMIN_TAG],
    summary="Preview the model prompt",
    description=(
        "The prompt and output schema the model would get with this layout, without saving it. "
        "Send the layout being edited (its `version` is ignored)."
    ),
    response_model=PromptPreview,
    responses={422: _err("The layout has problems (`INVALID_FIELD_CONFIG`).")},
)
async def preview_field_prompt(body: ProfileFieldConfigUpdate) -> PromptPreview:
    tabs, fields = normalise(body.tabs, body.fields)
    config = ProfileFieldConfig(tabs=tabs, fields=fields)
    return PromptPreview(
        system=PROFILE_SYSTEM_PROMPT,
        user=build_profile_prompt("<the resume text goes here>", config),
        output_schema=profile_output_schema(config),
    )
