"""HTTP API. Chat and risk analysis stream Server-Sent Events over a POST response."""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, AsyncIterator, Literal

from fastapi import APIRouter, Depends, File, Form, Path as ApiPath, Query, Request, Response, UploadFile
from fastapi.responses import JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from app.container import Container, prod_writer
from app.errors import (
    DocumentUnreadableError,
    FileTooLargeError,
    LegalBotError,
    LLMGenerationError,
    UnsupportedFileTypeError,
)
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
)
from app.services.analysis_service import StreamEvent
from app.services.document_parser import detect_file_type
from app.services.profile_extractor import (
    PROFILE_SYSTEM_PROMPT,
    ProfileExtractionService,
    build_profile_prompt,
    profile_output_schema,
)
from app.services.resume_jobs import ResumeJob, ResumeJobManager, SaveMode, Target
from app.services.stored_resumes import (
    MAX_ATTACH_BATCH,
    MAX_BATCH_SIZE,
    BatchItem,
    JobApplicationResumes,
    ResumeBatchManager,
    StoredResumes,
)
from app.services.field_memory import (
    FieldMemory,
    FieldMemoryError,
    IndustryTerm,
    IndustryTermInput,
    IndustryTermUpdate,
    MemorySummary,
    MemorySyncReport,
    MemoryTerm,
    MemoryTermInput,
    MemoryTermUpdate,
    TermPage,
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
from app.services.sql_gateway import (
    ProfileDbWriter,
    SqlExecutionResult,
    SqlGatewayError,
    SqlSchemaImportRequest,
    SqlSchemaSpec,
    SqlSchemaStore,
    SqliteSandboxRunner,
    map_profile_to_tables,
)

logger = logging.getLogger(__name__)
router = APIRouter()
class StoredResumesLocalOnlyError(LegalBotError):
    code = "STORED_RESUMES_LOCAL_ONLY"
    status_code = 403


def _on_the_server_only(request: Request) -> None:
    """With LEGAL_STORED_RESUMES_LOCAL_ONLY, the bulk endpoints answer only calls made on the server
    itself. The app listens on 127.0.0.1 only, so every outside call comes through nginx, which always
    adds X-Real-IP / X-Forwarded-For; a call straight to the app's port has neither."""
    settings = request.app.state.container.settings
    if not settings.stored_resumes_local_only:
        return
    if request.headers.get("x-real-ip") or request.headers.get("x-forwarded-for"):
        raise StoredResumesLocalOnlyError(
            "Bulk processing of stored resumes runs only on the server itself on this copy.",
            details={"how_to_fix": "On the server, call http://127.0.0.1:<APP_PORT>/api/profile/stored-resumes/... "
                     "(APP_PORT from deploy/.env, e.g. 8601), not the public address."},
        )


# Bulk processing of the resumes users uploaded on the profile page (backend team).
stored_resumes_router = APIRouter(dependencies=[Depends(_on_the_server_only)])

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
async def health(request: Request, c: Container = Depends(get_container)) -> dict[str, Any]:
    llm_status = dict(c.llm.status)
    if getattr(request.app.state, "llm_warming", False) and llm_status.get("state") != "error":
        llm_status["state"] = "loading"
    return {
        "status": "ok",
        "llm": llm_status,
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


def _sql_store(c: Container) -> SqlSchemaStore:
    if c.sql_schemas is None:
        c.sql_schemas = SqlSchemaStore(c.settings.sql_schemas_file)
    return c.sql_schemas


def _sandbox_runner(c: Container) -> SqliteSandboxRunner:
    if c.sandbox_runner is None:
        c.sandbox_runner = SqliteSandboxRunner(c.settings.sandbox_db_file)
    return c.sandbox_runner


def _db_writer(c: Container) -> ProfileDbWriter:
    if c.profile_db_writer is None:
        c.profile_db_writer = ProfileDbWriter(c.settings)
    return c.profile_db_writer


def _prod_db_writer(c: Container) -> ProfileDbWriter:
    """The production database's writer (LEGAL_PROD_PROFILE_DB_URL)."""
    url = c.settings.prod_profile_db_url
    if c.prod_db_writer is None or c.prod_db_writer._settings.profile_db_url != url:
        c.prod_db_writer = prod_writer(c.settings)
    return c.prod_db_writer


def _target_writer(c: Container, target: Target) -> ProfileDbWriter:
    return _prod_db_writer(c) if target == "prod" else _db_writer(c)


_DB_SETTING = {"staging": "LEGAL_PROFILE_DB_URL", "prod": "LEGAL_PROD_PROFILE_DB_URL"}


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


def _client_ip(request: Request) -> str | None:
    """The caller's IP (the real one behind nginx: uvicorn runs with --proxy-headers)."""
    return request.client.host if request.client else None


def _actor(request: Request) -> str | None:
    admin = getattr(request.state, "admin", None)
    return str(admin.get("adminId")) if isinstance(admin, dict) and admin.get("adminId") else None


def _attach_resume_filename(profile: BONCProfileExtraction, filename: str | None) -> None:
    """Record the uploaded resume file name so direct SQL writes persist CandidateProfiles.ResumeFileName."""
    clean = Path(filename).name.strip() if filename else ""
    if not clean:
        return
    if not profile.job_profile.resume_file_name:
        profile.job_profile.resume_file_name = clean[:260]


def _persist_or_preview_sql(
    c: Container,
    profile: BONCProfileExtraction,
    custom: dict[str, Any] | None,
    *,
    schema_id: str | None,
    spec: SqlSchemaSpec | None = None,
    user_id: str | None,
    do_save: bool,
    sandbox: bool,
    include_sql_preview: bool,
    writer: ProfileDbWriter | None = None,
    target: Target = "staging",
) -> SqlExecutionResult | None:
    if not (do_save or sandbox or include_sql_preview):
        return None
    resolved_spec = spec or _sql_store(c).get(schema_id)
    canonical = profile.model_dump(mode="json", exclude={"profile_image"})
    uid = user_id or "00000000-0000-0000-0000-000000000001"
    if do_save:
        result = (writer or _db_writer(c)).write(canonical, custom, resolved_spec, user_id=uid)
        if result.saved and user_id and c.field_memory is not None:
            try:  # what autofill saved: the field memory learns from what the user changes later
                c.field_memory.record_autofill(user_id, profile, target=target)
            except Exception:
                logger.warning("Field memory: could not record the saved profile", exc_info=True)
        return result
    if sandbox:
        return _sandbox_runner(c).execute(canonical, custom, resolved_spec, user_id=uid)
    summaries, statements, warnings = map_profile_to_tables(canonical, custom, resolved_spec, user_id=uid)
    return SqlExecutionResult(
        schema_id=resolved_spec.id,
        schema_name=resolved_spec.name,
        dialect=resolved_spec.dialect,
        target="preview_only",
        saved=False,
        user_id=user_id,
        tables=summaries,
        statements=statements,
        unmapped_profile_fields=resolved_spec.unmapped_profile_fields,
        warnings=warnings,
    )


def _resume_save_plan(
    c: Container, user_id: str | None, save: bool | None, sandbox: bool, target: Target = "staging"
) -> tuple[str | None, ProfileDbWriter, bool]:
    """(target user id, DB writer, write to the database?) for a resume upload; rejects a save it can't do."""
    # Only an explicit user_id: falling back to the signed-in admin would write the resume into the admin's own profile.
    effective_user_id = (user_id or "").strip() or None
    writer = _target_writer(c, target)
    do_save = (save is True) or (save is None and not sandbox and bool(effective_user_id) and writer.is_configured)
    if do_save:
        if not effective_user_id:
            raise SqlGatewayError("`user_id` is required when `save=true`.", "USER_ID_REQUIRED", 422)
        if not writer.is_configured:
            raise SqlGatewayError(
                f"Direct database persistence is not configured (set {_DB_SETTING[target]}).",
                "DB_NOT_CONFIGURED",
                503,
            )
    return effective_user_id, writer, do_save


@router.post(
    "/profile/extract-resume",
    tags=["BONC Profile"],
    summary="Warm up, extract BONC profile from resume, and optionally save to SQL (JSON or SSE)",
    description=(
        "Single unified endpoint for resume autofill. Automatically warms up **BONC Astra AI** if needed, "
        "parses the uploaded resume (PDF, `.doc`/`.docx`, or image), applies deterministic text-grounding corrections, "
        "extracts any embedded portrait photo, optionally saves directly to the configured SQL database (or local sandbox), "
        "and returns the profile.\n\n"
        "- **JSON mode (default):** returns `BONCProfileExtraction` (shaped by `layout`).\n"
        "- **Streaming mode (`stream=true` or `Accept: text/event-stream`):** streams SSE events: "
        "`stage` (`warming` | `reading` | `extracting` | `saving`), `partial`, `result`, and `error`.\n"
        "- **Database persistence:** pass `user_id` (BONC `UserRowId`) with `save=true` (or automatic when `LEGAL_PROFILE_DB_URL` is configured), "
        "or pass `sandbox=true` to test against the isolated SQLite sandbox."
    ),
    response_model=None,
    responses={
        200: {
            "model": BONCProfileExtraction,
            "description": "Extracted BONC profile (JSON) or live SSE progress & result stream (`text/event-stream`).",
            "content": {
                "text/event-stream": {
                    "schema": {"type": "string"},
                    "example": (
                        'event: stage\ndata: {"stage": "reading"}\n\n'
                        'event: stage\ndata: {"stage": "extracting"}\n\n'
                        'event: partial\ndata: {"basic_details": {"first_name": "Aarav"}}\n\n'
                        'event: result\ndata: {"basic_details": {"first_name": "Aarav", "last_name": "Mehta"}}\n\n'
                    ),
                },
            },
        },
        413: _err("Resume exceeds `max_resume_upload_mb` (`FILE_TOO_LARGE`)."),
        415: _err("Unsupported resume file type (`UNSUPPORTED_FILE_TYPE`)."),
        422: _err("Resume could not be read/decrypted or required `user_id` missing (`DOCUMENT_UNREADABLE`, `PASSWORD_REQUIRED`, `INVALID_PASSWORD`, `USER_ID_REQUIRED`)."),
        500: _err("LLM output could not be parsed (`GENERATION_FAILED`)."),
        502: _err("Database write failed (`DB_WRITE_FAILED`)."),
        503: _err("LLM model or target database is unavailable (`MODEL_UNAVAILABLE`, `DB_NOT_CONFIGURED`)."),
    },
)
async def extract_resume(
    request: Request,
    file: UploadFile = File(..., description="Resume file (PDF, Word `.doc`/`.docx`, or image)."),
    primary_phone_number: str | None = Form(
        default=None,
        description="Optional registered primary phone number used to suppress duplicate alternate phone numbers.",
    ),
    user_id: str | None = Form(
        default=None,
        description="Optional BONC UserRowId (UUID) to write mapped rows directly to SQL.",
    ),
    save: bool | None = Form(
        default=None,
        description="Write mapped profile rows to the configured SQL database. Defaults to true when `user_id` is provided and `LEGAL_PROFILE_DB_URL` is set.",
    ),
    sandbox: bool = Form(
        default=False,
        description="Run SQL mapping against the isolated local SQLite sandbox DB instead of production.",
    ),
    schema_id: str | None = Form(
        default=None,
        description="Target SQL schema ID (defaults to active schema, e.g. `bonc_mssql`).",
    ),
    stream_form: bool | None = Form(
        default=None,
        alias="stream",
        description="Stream SSE events instead of waiting for a single JSON response.",
    ),
    stream_query: bool | None = Query(
        default=None,
        alias="stream",
        description="Stream SSE events when true (can also be requested via `Accept: text/event-stream`).",
    ),
    include_sql_preview: bool = Query(
        default=False,
        description="Attach mapped SQL table rows and parameterized statements under `_sql` in the result.",
    ),
    layout: Layout = _LAYOUT_QUERY,
    c: Container = Depends(get_container),
) -> Response:
    accept = (request.headers.get("accept") or "").lower()
    wants_stream = (
        stream_query
        if stream_query is not None
        else stream_form
        if stream_form is not None
        else "text/event-stream" in accept
    )
    effective_user_id, writer, do_save = _resume_save_plan(c, user_id, save, sandbox)
    t_req_start = time.perf_counter()
    sql_spec: SqlSchemaSpec | None = None
    if do_save or sandbox or include_sql_preview:
        sql_spec = _sql_store(c).get(schema_id)
    preflight_s = 0.0
    if do_save and sql_spec is not None and effective_user_id is not None:
        t_pre = time.perf_counter()
        await asyncio.to_thread(writer.preflight, sql_spec, user_id=effective_user_id)
        preflight_s = time.perf_counter() - t_pre

    tmp_path = await _save_resume_upload(file, c)
    extractor = _profile_extractor(c)
    fields = _field_store(c).get()

    if not wants_stream:
        t_ext = time.perf_counter()
        try:
            profile, custom = await extractor.extract_with_custom(
                tmp_path, primary_phone=primary_phone_number, fields=fields
            )
        finally:
            tmp_path.unlink(missing_ok=True)
        extract_s = time.perf_counter() - t_ext
        _attach_resume_filename(profile, file.filename)
        shaped = _shape(profile, custom, fields, layout)
        t_sql = time.perf_counter()
        sql_res = await asyncio.to_thread(
            _persist_or_preview_sql,
            c,
            profile,
            custom,
            schema_id=schema_id,
            spec=sql_spec,
            user_id=effective_user_id,
            do_save=do_save,
            sandbox=sandbox,
            include_sql_preview=include_sql_preview,
        )
        sql_s = time.perf_counter() - t_sql
        if sql_res is not None:
            shaped["_sql"] = sql_res.model_dump(mode="json")
        logger.info(
            "extract_resume(json) completed in %.2fs (preflight=%.3fs extract=%.2fs sql=%.3fs save=%s)",
            time.perf_counter() - t_req_start,
            preflight_s,
            extract_s,
            sql_s,
            do_save,
        )
        return JSONResponse(shaped)

    async def events() -> AsyncIterator[str]:
        t_ext = time.perf_counter()
        stage_at: dict[str, float] = {}  # when each stage began, for the timing log
        stream_iter = extractor.extract_events(tmp_path, primary_phone=primary_phone_number, fields=fields)
        try:
            async for event in stream_iter:
                if event.kind == "stage":
                    stage_at.setdefault(event.stage or "", time.perf_counter())
                    yield format_sse("stage", {"stage": event.stage})
                elif event.kind == "partial":
                    data = _shape(event.profile, event.custom, fields, layout, partial=True)
                    yield format_sse("partial", data)
                else:
                    t_done = time.perf_counter()
                    extract_s = t_done - t_ext
                    t_read, t_model = stage_at.get("reading", t_ext), stage_at.get("extracting", t_done)
                    _attach_resume_filename(event.profile, file.filename)
                    shaped = _shape(event.profile, event.custom, fields, layout)
                    sql_s = 0.0
                    if do_save or sandbox or include_sql_preview:
                        if do_save or sandbox:
                            yield format_sse("stage", {"stage": "saving"})
                        t_sql = time.perf_counter()
                        sql_res = await asyncio.to_thread(
                            _persist_or_preview_sql,
                            c,
                            event.profile,
                            event.custom,
                            schema_id=schema_id,
                            spec=sql_spec,
                            user_id=effective_user_id,
                            do_save=do_save,
                            sandbox=sandbox,
                            include_sql_preview=include_sql_preview,
                        )
                        sql_s = time.perf_counter() - t_sql
                        if sql_res is not None:
                            shaped["_sql"] = sql_res.model_dump(mode="json")
                    logger.info(
                        "extract_resume(sse) completed in %.2fs (preflight=%.3fs extract=%.2fs "
                        "[warm=%.2fs read=%.2fs model=%.2fs] sql=%.3fs save=%s)",
                        time.perf_counter() - t_req_start,
                        preflight_s,
                        extract_s,
                        t_read - t_ext,
                        t_model - t_read,
                        t_done - t_model,
                        sql_s,
                        do_save,
                    )
                    yield format_sse("result", shaped)
        except LegalBotError as exc:
            yield format_sse("error", {**exc.to_dict(), "status": exc.status_code})
        except Exception:
            logger.exception("Resume extraction stream failed")
            yield format_sse("error", {"code": "INTERNAL_ERROR", "message": "Unexpected error while reading the resume.", "status": 500})
        finally:
            await stream_iter.aclose()
            tmp_path.unlink(missing_ok=True)

    return EventStreamResponse(events(), headers=_SSE_HEADERS)

# --- Resume autofill as a background job ------------------------------------------------------
def _resume_jobs(c: Container) -> ResumeJobManager:
    if c.resume_jobs is None:
        c.resume_jobs = ResumeJobManager()
    return c.resume_jobs


def _remove_upload(path: Path) -> None:
    """Delete a job's uploaded resume. On Windows a reader thread of a cancelled job can still hold
    the file open for a moment; then keep trying in the background."""
    try:
        path.unlink(missing_ok=True)
        return
    except PermissionError:
        pass

    async def retry() -> None:
        for _ in range(120):
            await asyncio.sleep(0.5)
            try:
                path.unlink(missing_ok=True)
                return
            except PermissionError:
                continue
        logger.warning("Could not delete the uploaded resume %s", path.name)

    task = asyncio.get_running_loop().create_task(retry())
    _cleanup_tasks.add(task)
    task.add_done_callback(_cleanup_tasks.discard)


_cleanup_tasks: set[asyncio.Task] = set()

_JOB_ID_PARAM = ApiPath(..., pattern=r"^[0-9a-f]{32}$", description="The `job_id` returned when the resume was uploaded.")

_JOB_SNAPSHOT_EXAMPLE = {
    "job_id": "3f2b0c6e9a514d8e8f1c2b7a6d5e4f30",
    "file_name": "aarav_resume.pdf",
    "status": "running",
    "stage": "extracting",
    "outcome": {
        "code": "WILL_SAVE",
        "message": "Resume accepted. When it has been read, the profile is saved to BONC user 11111111-2222-3333-4444-555555555555.",
    },
    "ahead": 0,
    "save_requested": True,
    "created_at": 1796000000.0,
    "finished_at": None,
    "seconds": 21.4,
    "partial": True,
    "profile": {"basic_details": {"first_name": "Aarav", "last_name": "Mehta"}},
    "sql": None,
    "error": None,
}


def _save_mode(do_save: bool, sandbox: bool, save: bool | None, user_id: str | None) -> SaveMode:
    """What an accepted upload does with the profile (the job's ``outcome.code``)."""
    if sandbox:
        return "sandbox"
    if do_save:
        return "save"
    if save is False:
        return "extract"
    # Not saved without having asked for that: only when LEGAL_RESUME_JOBS_REQUIRE_USER_ID is off,
    # or a user_id came but there is no database.
    return "no_database" if user_id else "no_user_id"


@dataclass(frozen=True)
class _SqlPlan:
    """What a resume job does with the profile once it is extracted."""

    user_id: str | None
    writer: ProfileDbWriter
    do_save: bool
    sandbox: bool
    schema_id: str | None
    spec: SqlSchemaSpec | None
    include_sql_preview: bool
    target: Target = "staging"  # the database: staging (/api/profile/...) or prod (/api/prod/profile/...)


def _resume_job_work(
    c: Container,
    tmp_path: Path,
    *,
    file_name: str | None,
    primary_phone: str | None,
    layout: Layout,
    plan: _SqlPlan,
) -> Callable[[ResumeJob], Awaitable[None]]:
    """The work of one resume job: extract (with live partials), then save / preview per ``plan``."""
    extractor = _profile_extractor(c)
    fields = _field_store(c).get()
    jobs = _resume_jobs(c)

    async def work(job: ResumeJob) -> None:
        t_start = time.perf_counter()
        stage_at: dict[str, float] = {}
        final = None

        async def extract() -> None:
            nonlocal final
            stream_iter = extractor.extract_events(tmp_path, primary_phone=primary_phone, fields=fields)
            try:
                async for event in stream_iter:
                    if event.kind == "stage":
                        stage_at.setdefault(event.stage or "", time.perf_counter())
                        jobs.set_stage(job, event.stage or "")
                    elif event.kind == "partial":
                        jobs.set_partial(job, _shape(event.profile, event.custom, fields, layout, partial=True))
                    else:
                        final = event
            finally:
                await stream_iter.aclose()

        # The database check (target user, tables) runs alongside the extraction instead of before it;
        # a wrong user id still stops the job within a second or two.
        check = None
        if plan.do_save and plan.spec is not None and plan.user_id is not None:
            check = asyncio.create_task(asyncio.to_thread(plan.writer.preflight, plan.spec, user_id=plan.user_id))
        extraction = asyncio.create_task(extract())
        try:
            if check is not None:
                await asyncio.wait({extraction, check}, return_when=asyncio.FIRST_EXCEPTION)
                if check.done() and check.exception() is not None:
                    raise check.exception()
            await extraction
            if check is not None:
                await check
        finally:
            pending = [t for t in (extraction, check) if t is not None and not t.done()]
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        if final is None or final.profile is None:
            raise LLMGenerationError("Resume extraction ended without a result.")

        t_done = time.perf_counter()
        _attach_resume_filename(final.profile, file_name)
        jobs.set_result(job, _shape(final.profile, final.custom, fields, layout))  # shown before the save
        sql_s = 0.0
        if plan.do_save or plan.sandbox or plan.include_sql_preview:
            if plan.do_save or plan.sandbox:
                jobs.set_stage(job, "saving")
            t_sql = time.perf_counter()
            sql_res = await asyncio.to_thread(
                _persist_or_preview_sql,
                c,
                final.profile,
                final.custom,
                schema_id=plan.schema_id,
                spec=plan.spec,
                user_id=plan.user_id,
                do_save=plan.do_save,
                sandbox=plan.sandbox,
                include_sql_preview=plan.include_sql_preview,
                writer=plan.writer,
                target=plan.target,
            )
            sql_s = time.perf_counter() - t_sql
            jobs.set_sql(job, sql_res.model_dump(mode="json") if sql_res is not None else None)
        t_ext = stage_at.get("warming", stage_at.get("reading", t_start))
        t_read, t_model = stage_at.get("reading", t_ext), stage_at.get("extracting", t_done)
        logger.info(
            "resume_job %s completed in %.2fs (queued=%.2fs extract=%.2fs [warm=%.2fs read=%.2fs model=%.2fs] "
            "sql=%.3fs save=%s mode=%s db_saved=%s ip=%s db=%s)",
            job.id,
            time.time() - job.created_at,
            (job.started_at or job.created_at) - job.created_at,
            t_done - t_start,
            t_read - t_ext,
            t_model - t_read,
            t_done - t_model,
            sql_s,
            plan.do_save,
            job.save_mode,
            bool((job.sql or {}).get("saved")),
            job.client_ip or "?",
            plan.target,
        )

    return work


def _for(target: Target, text: str) -> str:
    """An endpoint's text for the production copy: its paths under /api/prod/profile."""
    return text.replace("/api/profile/", "/api/prod/profile/") if target == "prod" else text


_PROD_NOTE = (
    "**Temporary: the old way to reach production.** Saves to the BONC **production** database "
    "(`LEGAL_PROD_PROFILE_DB_URL`) from this server. Use `https://boncaiprodapi.boncnetwork.com/svm"
    "/api/profile/resume-jobs` (same paths) instead; this is turned off once www.boncnetwork.com has switched. "
    "Same fields, answers and outcome codes; a job is only found through the endpoints it was uploaded to.\n\n"
)


def _add_resume_job_routes(base: str, target: Target, tag: str) -> None:
    """Upload, status, live events and cancel for one database: ``base`` /profile (staging) or /prod/profile."""
    note = _PROD_NOTE if target == "prod" else ""

    @router.post(
        f"{base}/resume-jobs",
        status_code=202,
        tags=[tag],
        summary="Start resume autofill in the background (returns at once with a job id)",
        description=note + _for(target, (
            "Uploads a resume and returns **immediately** (`202`) with a `job_id`. The backend then reads the resume, "
            "extracts the profile with **BONC Astra AI** and, when asked, saves it to SQL, and finishes even if the page "
            "is closed or the connection drops. Same form fields and checks as `POST /api/profile/extract-resume`.\n\n"
            "Then either:\n"
            "- **follow it live:** `GET /api/profile/resume-jobs/{job_id}/events` (SSE): fields arrive while the model "
            "writes them, then `result` (the full profile, sent before the save), then `saved` (the SQL outcome); or\n"
            "- **poll:** `GET /api/profile/resume-jobs/{job_id}` every few seconds until `status` is `done` or `failed`. "
            "With `save=true`, `done` means the profile is in the database, so the frontend can load it from there.\n\n"
            "Jobs run one at a time in upload order (`ahead` = uploads before this one) and are kept for 1 hour."
        )),
        response_model=None,
        responses={
            202: {"description": "Accepted: the job is queued or running.", "content": {"application/json": {"example": {**_JOB_SNAPSHOT_EXAMPLE, "status": "queued", "stage": "queued", "partial": False, "profile": None, "seconds": 0.0}}}},
            413: _err("Resume exceeds `max_resume_upload_mb` (`FILE_TOO_LARGE`)."),
            415: _err("Unsupported resume file type (`UNSUPPORTED_FILE_TYPE`)."),
            422: _err("Empty file (`DOCUMENT_UNREADABLE`), or no `user_id` and no `save=false` (`USER_ID_REQUIRED`)."),
            503: _err("Too many resumes waiting (`SERVER_BUSY`) or no database configured for `save=true` (`DB_NOT_CONFIGURED`)."),
        },
    )
    async def start_resume_job(
        request: Request,
        file: UploadFile = File(..., description="Resume file (PDF, Word `.doc`/`.docx`, or image)."),
        primary_phone_number: str | None = Form(
            default=None,
            description="Optional registered primary phone number used to suppress duplicate alternate phone numbers.",
        ),
        user_id: str | None = Form(
            default=None,
            description="BONC UserRowId (UUID) of the job seeker whose profile is saved. **Required** unless `save=false` "
            "(`LEGAL_RESUME_JOBS_REQUIRE_USER_ID`, on by default): without it the upload gets `422 USER_ID_REQUIRED`.",
        ),
        save: bool | None = Form(
            default=None,
            description="Write the profile to the configured SQL database. Defaults to true when `user_id` is given and "
            "`LEGAL_PROFILE_DB_URL` is set. `false` = only extract (then `user_id` may be left out).",
        ),
        sandbox: bool = Form(default=False, description="Write to the isolated local SQLite sandbox instead."),
        schema_id: str | None = Form(default=None, description="Target SQL schema ID (defaults to the active schema)."),
        include_sql_preview: bool = Query(
            default=False, description="Attach mapped SQL rows and statements under `sql` without saving."
        ),
        layout: Layout = _LAYOUT_QUERY,
        c: Container = Depends(get_container),
    ) -> JSONResponse:
        if c.settings.resume_jobs_require_user_id and not (user_id or "").strip() and save is not False and not sandbox:
            # Without this a page that forgets the id gets 202, the job "succeeds", and nothing is saved.
            raise SqlGatewayError(
                "`user_id` is required: send the job seeker's BONC UserRowId so the profile is saved, "
                "or `save=false` to only extract it.",
                "USER_ID_REQUIRED",
                422,
                details={
                    "user_id": "blank" if user_id is not None else "missing",
                    "save": save,
                    "how_to_fix": "Add the form field user_id=<the job seeker's UserRowId> (multipart/form-data, exactly "
                    "this name), or save=false to only read the resume without saving.",
                },
            )
        effective_user_id, writer, do_save = _resume_save_plan(c, user_id, save, sandbox, target)
        sql_spec: SqlSchemaSpec | None = None
        if do_save or sandbox or include_sql_preview:
            sql_spec = _sql_store(c).get(schema_id)

        tmp_path = await _save_resume_upload(file, c)
        try:  # reject a wrong file type now, not a minute later in the job
            file_type = await asyncio.to_thread(detect_file_type, tmp_path)
        except BaseException:
            tmp_path.unlink(missing_ok=True)
            raise
        if file_type not in {"pdf", "word", "image"}:
            tmp_path.unlink(missing_ok=True)
            raise UnsupportedFileTypeError(
                "Supported resume formats: PDF, DOC, DOCX and images (PNG, JPEG, TIFF, BMP, WEBP)."
            )

        file_name = Path(file.filename or "").name.strip() or "resume"
        jobs = _resume_jobs(c)
        plan = _SqlPlan(effective_user_id, writer, do_save, sandbox, schema_id, sql_spec, include_sql_preview, target)
        work = _resume_job_work(
            c, tmp_path, file_name=file_name, primary_phone=primary_phone_number, layout=layout, plan=plan
        )
        job = jobs.submit(
            work,
            file_name=file_name,
            owner=_actor(request),
            save_requested=do_save or sandbox,
            cleanup=lambda: _remove_upload(tmp_path),
            save_mode=_save_mode(do_save, sandbox, save, effective_user_id),
            user_id=effective_user_id,
            client_ip=_client_ip(request),
            target=target,
        )
        logger.info("resume_job %s accepted from %s (mode=%s, %d ahead, db=%s)", job.id, job.client_ip or "?", job.save_mode,
                    jobs.snapshot(job).get("ahead") or 0, target)
        return JSONResponse(jobs.snapshot(job), status_code=202)

    @router.get(
        f"{base}/resume-jobs/{{job_id}}",
        tags=[tag],
        summary="Resume autofill job status (poll this)",
        description=note + _for(target, (
            "`status`: `queued` → `running` → `done` | `failed` | `cancelled`. `stage`: `queued`, `warming`, `reading`, "
            "`extracting`, `saving`. `profile` holds the fields finished so far while the model writes (`partial: true`), "
            "then the full profile. `sql` is the save outcome; `error` says what failed and at which `stage` "
            "(a failure at `saving` still has the extracted `profile`)."
        )),
        response_model=None,
        responses={
            200: {"description": "The job's current state.", "content": {"application/json": {"example": _JOB_SNAPSHOT_EXAMPLE}}},
            404: _err("Unknown or expired job (`JOB_NOT_FOUND`)."),
        },
    )
    async def get_resume_job(request: Request, job_id: str = _JOB_ID_PARAM, c: Container = Depends(get_container)) -> JSONResponse:
        jobs = _resume_jobs(c)
        return JSONResponse(jobs.snapshot(jobs.get(job_id, _actor(request), target)))


    @router.get(
        f"{base}/resume-jobs/{{job_id}}/events",
        tags=[tag],
        summary="Follow a resume autofill job live (SSE)",
        response_class=EventStreamResponse,
        description=note + _for(target, (
            "Starts with the job's current state, so it can be (re)opened at any time. Events: `stage` "
            "(`{stage, ahead}`), `partial` (the fields finished so far), `result` (the full profile, as soon as the "
            "extraction ends and before the save), `saved` (`{_sql}`: the SQL outcome) and `error` (`{code, message, "
            "status, stage}`). The stream ends when the job ends; comment lines keep it open while waiting."
        )),
        response_model=None,
        responses={
            200: {
                "description": "Live job events.",
                "content": {
                    "text/event-stream": {
                        "schema": {"type": "string"},
                        "example": (
                            'event: stage\ndata: {"stage": "extracting", "ahead": 0}\n\n'
                            'event: partial\ndata: {"basic_details": {"first_name": "Aarav"}}\n\n'
                            'event: result\ndata: {"basic_details": {"first_name": "Aarav", "last_name": "Mehta"}}\n\n'
                            'event: saved\ndata: {"_sql": {"saved": true, "target": "database"}}\n\n'
                        ),
                    }
                },
            },
            404: _err("Unknown or expired job (`JOB_NOT_FOUND`)."),
        },
    )
    async def follow_resume_job(request: Request, job_id: str = _JOB_ID_PARAM, c: Container = Depends(get_container)) -> Response:
        jobs = _resume_jobs(c)
        job = jobs.get(job_id, _actor(request), target)

        async def events() -> AsyncIterator[str]:
            async for item in jobs.follow(job):
                yield ": keep-alive\n\n" if item is None else format_sse(*item)

        return EventStreamResponse(events(), headers=_SSE_HEADERS)


    @router.delete(
        f"{base}/resume-jobs/{{job_id}}",
        status_code=202,
        tags=[tag],
        summary="Cancel a resume autofill job",
        description=note + "Stops a queued or running job (nothing is saved if it hasn't reached `saving`). A finished job is left as it is.",
        response_model=None,
        responses={404: _err("Unknown or expired job (`JOB_NOT_FOUND`).")},
    )
    async def cancel_resume_job(request: Request, job_id: str = _JOB_ID_PARAM, c: Container = Depends(get_container)) -> JSONResponse:
        jobs = _resume_jobs(c)
        return JSONResponse(jobs.snapshot(jobs.cancel(job_id, _actor(request), target)), status_code=202)


_add_resume_job_routes("/profile", "staging", "BONC Profile")
_add_resume_job_routes("/prod/profile", "prod", "BONC Profile (production)")


# --- Resumes uploaded on the profile page: process and save in bulk (backend team) -------------
_BATCH_TAG = "Backend: process stored resumes"
_BATCH_ID_PARAM = ApiPath(..., pattern=r"^[0-9a-f]{32}$", description="The `batch_id` returned by `POST /api/profile/stored-resumes/process`.")
_MAX_WAIT_RESUMES = 5


ResumeSource = Literal["profile", "job_applications"]


def _stored_resumes(c: Container, kind: ResumeSource = "profile") -> StoredResumes | JobApplicationResumes:
    source = (JobApplicationResumes if kind == "job_applications" else StoredResumes)(c.settings, _db_writer(c))
    if not source.is_configured:
        raise SqlGatewayError(
            "Stored resumes are read from the BONC database; set LEGAL_PROFILE_DB_URL.", "DB_NOT_CONFIGURED", 503
        )
    if kind == "job_applications" and not c.settings.job_application_files_url:
        raise SqlGatewayError(
            "Job application resumes are downloaded from the BONC site; set LEGAL_JOB_APPLICATION_FILES_URL "
            "(e.g. https://api.boncnetwork.com).",
            "FILES_URL_NOT_SET",
            503,
        )
    return source


def _resume_batches(c: Container) -> ResumeBatchManager:
    if c.resume_batches is None:
        c.resume_batches = ResumeBatchManager(_resume_jobs(c), c.settings.tmp_dir)
    return c.resume_batches


class StoredResumesRequest(BaseModel):
    source: ResumeSource = Field(
        default="profile",
        description="Where the resumes come from. `profile`: uploaded on the profile page (`CandidateResumes`). "
        "`job_applications`: attached when applying for a job (`JobApplications.ResumeUrl`, files under `/uploads/` "
        "on the BONC site), for job seekers with no profile-page resume; each one's newest application counts, "
        "newest first. Needs `LEGAL_JOB_APPLICATION_FILES_URL`.",
    )
    user_ids: list[uuid.UUID] | None = Field(
        default=None,
        max_length=MAX_BATCH_SIZE,
        description="Only these job seekers (`UserId`). Leave out to take every stored resume (oldest upload first).",
    )
    exclude_user_ids: list[uuid.UUID] | None = Field(
        default=None,
        max_length=1500,  # SQL Server takes at most 2100 parameters in one query
        description="Leave these job seekers out (at most 1500), e.g. resumes that failed in an earlier batch, so they "
        "aren't retried every time.",
    )
    uploaded_after: datetime | None = Field(default=None, description="Only resumes uploaded at or after this time (`UploadedAt`, as stored).")
    refill_saved_after: datetime | None = Field(
        default=None,
        description="With `refill_saved_before`: fill again the profiles last saved in this window (`CandidateProfiles."
        "UpdatedAt`, UTC as stored), e.g. by an earlier autofill run, so they get the current extraction. Implies "
        "`overwrite` for them; a profile saved outside the window (edited by its user later) is left alone. A refilled "
        "profile's save time moves to now, so repeated batches move through the window.",
    )
    refill_saved_before: datetime | None = Field(default=None, description="End of the refill window (exclusive); see `refill_saved_after`.")
    limit: int = Field(default=100, ge=1, le=MAX_BATCH_SIZE, description=f"At most this many resumes (max {MAX_BATCH_SIZE}).")
    save: bool = Field(default=True, description="Save each profile to its job seeker's BONC profile tables. `false` = only return the profiles.")
    overwrite: bool = Field(
        default=False,
        description="Also process profiles saved after their resume was uploaded (already autofilled, or edited by the job "
        "seeker). A save replaces their education and experience rows, so these are skipped by default.",
    )
    wait: bool = Field(
        default=False,
        description=f"Answer only when the batch has finished (at most {_MAX_WAIT_RESUMES} resumes; about 20-60 s each). "
        "Default: answer at once (`202`) and poll `GET /api/profile/stored-resumes/batches/{batch_id}`.",
    )
    schema_id: str | None = Field(default=None, description="Target SQL schema ID (defaults to the active schema).")
    layout: Layout = Field(default="configured", description="Profile shape, as the `layout` query of the resume endpoints.")


_BATCH_EXAMPLE = {
    "batch_id": "9c1d2e3f4a5b46c7d8e9f0a1b2c3d4e5",
    "status": "running",
    "save_requested": True,
    "total": 2,
    "counts": {"queued": 0, "fetching": 0, "processing": 1, "done": 0, "failed": 0, "skipped": 1, "cancelled": 0},
    "created_at": 1796000000.0,
    "finished_at": None,
    "seconds": 21.4,
    "items": [
        {
            "user_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
            "file_name": "aarav_resume.pdf",
            "size_bytes": 182344,
            "uploaded_at": "2026-12-01T10:15:00",
            "profile_saved_at": None,
            "item_status": "processing",
            "resume_job_id": "3f2b0c6e9a514d8e8f1c2b7a6d5e4f30",
            "stage": "extracting",
            "seconds": 18.4,
            "sql": None,
            "error": None,
            "warnings": [],
            "profile": None,
        },
        {
            "user_id": "bbbbbbbb-cccc-dddd-eeee-ffffffffffff",
            "file_name": "cv.pdf",
            "size_bytes": 95012,
            "uploaded_at": "2026-11-28T07:17:52",
            "profile_saved_at": "2026-11-29T17:02:26",
            "item_status": "skipped",
            "resume_job_id": None,
            "stage": None,
            "seconds": None,
            "sql": None,
            "error": None,
            "warnings": ["The profile was saved after this resume was uploaded; send overwrite=true to replace it."],
            "profile": None,
        },
    ],
}


@stored_resumes_router.post(
    "/profile/stored-resumes/process",
    status_code=202,
    tags=[_BATCH_TAG],
    summary="Process the resumes job seekers uploaded on their BONC profile page and save them to the database",
    description=(
        "For the backend team. Takes the resumes job seekers uploaded on the BONC profile page (stored in "
        "`CandidateResumes`), runs resume autofill on each with **BONC Astra AI**, one at a time, oldest upload "
        "first, and saves each profile to that job seeker's BONC profile tables, the same save as the profile page's "
        "autofill. The live autofill on the profile page stays `POST /api/profile/resume-jobs`.\n\n"
        "- **Source:** `source=profile` (default) takes the profile-page uploads; `source=job_applications` the "
        "resumes attached to job applications by job seekers who never uploaded one on the profile page.\n"
        "- **All or some:** leave `user_ids` out for every stored resume, or list the job seekers to process "
        "(e.g. right after one uploads).\n"
        "- **Profiles already saved:** a profile saved after its resume was uploaded (already autofilled, or edited "
        "by the job seeker) is `skipped`, because a save replaces its education and experience rows. "
        "`overwrite=true` processes it anyway.\n"
        "- **Answer:** at once (`202`) with a `batch_id`; poll `GET /api/profile/stored-resumes/batches/{batch_id}` "
        f"until `status` is `done`. With `wait=true` (up to {_MAX_WAIT_RESUMES} resumes) the answer (`200`) comes "
        "when all are done.\n\n"
        "Each item has its `profile`, the save outcome `sql`, and `error` / `warnings`. Each resume is also an "
        "ordinary resume job (`resume_job_id`) that can be followed live. Uploads made on the profile page keep "
        "their turn between the batch's resumes. Batches are kept in memory for 24 hours after they end."
    ),
    response_model=None,
    responses={
        200: {"description": "`wait=true`: the finished batch.", "content": {"application/json": {"example": _BATCH_EXAMPLE}}},
        202: {"description": "Accepted: the batch is running.", "content": {"application/json": {"example": _BATCH_EXAMPLE}}},
        404: _err("Unknown SQL schema (`SQL_SCHEMA_NOT_FOUND`)."),
        422: _err(f"Invalid request, or `wait=true` for more than {_MAX_WAIT_RESUMES} resumes (`TOO_MANY_TO_WAIT`)."),
        503: _err("No BONC database configured (`DB_NOT_CONFIGURED`) or it can't be reached (`DB_UNREACHABLE`), or "
                 "`source=job_applications` without `LEGAL_JOB_APPLICATION_FILES_URL` (`FILES_URL_NOT_SET`)."),
    },
)
async def process_stored_resumes(
    body: StoredResumesRequest, request: Request, c: Container = Depends(get_container)
) -> JSONResponse:
    source = _stored_resumes(c, body.source)
    refill = body.refill_saved_after is not None or body.refill_saved_before is not None
    if refill and (body.refill_saved_after is None or body.refill_saved_before is None):
        raise SqlGatewayError(
            "Send both refill_saved_after and refill_saved_before: an open window would take profiles refilled a moment ago.",
            "REFILL_WINDOW_INCOMPLETE",
            422,
        )
    overwrite = body.overwrite or refill
    writer = _db_writer(c)
    sql_spec = _sql_store(c).get(body.schema_id) if body.save else None
    # Without user_ids, a saving batch takes the resumes still to do: the limit then counts new work,
    # so repeated batches move through the whole backlog instead of re-reading the oldest (skipped)
    # ones. Resumes a running batch is still processing are left out, so two batches never do one twice.
    resumes = await asyncio.to_thread(
        source.list,
        user_ids=[str(u) for u in body.user_ids] if body.user_ids else None,
        uploaded_after=body.uploaded_after,
        limit=body.limit,
        pending_only=body.save and not overwrite and not body.user_ids,
        exclude_user_ids=(_resume_batches(c).in_progress_user_ids() | {str(u).lower() for u in body.exclude_user_ids or []}) or None,
        saved_after=body.refill_saved_after,
        saved_before=body.refill_saved_before,
    )
    items = [BatchItem(resume=r) for r in resumes]
    if body.save and not overwrite:
        for item in items:
            if item.resume.profile_saved_since_upload:
                item.status = "skipped"
                item.warnings.append("The profile was saved after this resume was uploaded; send overwrite=true to replace it.")
    to_run = sum(1 for i in items if i.status == "queued")
    if body.wait and to_run > _MAX_WAIT_RESUMES:
        raise SqlGatewayError(
            f"wait=true takes at most {_MAX_WAIT_RESUMES} resumes ({to_run} selected); leave wait out and poll instead.",
            "TOO_MANY_TO_WAIT",
            422,
        )
    owner = _actor(request)
    caller_ip = _client_ip(request)
    jobs = _resume_jobs(c)

    def start_job(item: BatchItem, path: Path) -> ResumeJob:
        user_id = item.resume.user_id
        plan = _SqlPlan(user_id, writer, body.save, False, body.schema_id, sql_spec, False)
        work = _resume_job_work(c, path, file_name=item.file_name, primary_phone=None, layout=body.layout, plan=plan)
        job = jobs.submit(
            work,
            file_name=item.file_name or "resume",
            owner=owner,
            save_requested=body.save,
            cleanup=lambda: _remove_upload(path),
            user_id=user_id,
            client_ip=caller_ip,
        )
        logger.info("resume_job %s accepted from %s (mode=%s, stored resume)", job.id, caller_ip or "?", job.save_mode)
        return job

    batches = _resume_batches(c)
    batch = batches.start(items, fetch=source.fetch, start_job=start_job, owner=owner, save_requested=body.save)
    logger.info(
        "resume_batch %s started from %s: %d %s resumes, %d to process (save=%s overwrite=%s)",
        batch.id, caller_ip or "?", len(items), body.source, to_run, body.save, overwrite,
    )
    if body.wait:
        await batches.wait(batch)
        return JSONResponse(batches.snapshot(batch))
    return JSONResponse(batches.snapshot(batch, include_profiles=False), status_code=202)


class AttachResumesRequest(BaseModel):
    user_ids: list[uuid.UUID] | None = Field(
        default=None, max_length=MAX_ATTACH_BATCH, description="Only these job seekers (`UserId`). Leave out for all."
    )
    after_user_id: uuid.UUID | None = Field(
        default=None,
        description="Go on after this job seeker: send the previous answer's `next_after_user_id` to move through all of them.",
    )
    limit: int = Field(default=25, ge=1, le=MAX_ATTACH_BATCH, description=f"At most this many job seekers (max {MAX_ATTACH_BATCH}).")
    dry_run: bool = Field(default=False, description="Download and check each file, but store nothing.")


_ATTACH_EXAMPLE = {
    "checked": 2,
    "counts": {"attached": 1, "would_attach": 0, "already": 0, "failed": 1},
    "next_after_user_id": "bbbbbbbb-cccc-dddd-eeee-ffffffffffff",
    "done": True,
    "items": [
        {"user_id": "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee", "source": "job_applications", "file_name": "cv.pdf",
         "size_bytes": 182344, "uploaded_at": "2026-09-01T10:00:00", "profile_saved_at": "2026-12-22T09:12:40",
         "status": "attached", "error": None},
        {"user_id": "bbbbbbbb-cccc-dddd-eeee-ffffffffffff", "source": "job_applications", "file_name": "old.pdf",
         "size_bytes": None, "uploaded_at": "2026-08-01T10:00:00", "profile_saved_at": "2026-12-22T09:14:02",
         "status": "failed", "error": {"code": "RESUME_NOT_FOUND", "message": "The resume file is no longer on the BONC site."}},
    ],
}


@stored_resumes_router.post(
    "/profile/stored-resumes/attach",
    tags=[_BATCH_TAG],
    summary="Store job application resumes on the profiles filled from them",
    description=(
        "For job seekers whose profile is filled but who have no resume stored on it (no `CandidateResumes` row): "
        "stores the resume of their newest job application (`JobApplications.ResumeUrl`, downloaded from the BONC "
        "site) as their profile resume, as the profile page does: the file in `CandidateResumes`, its name, type, "
        "size and upload time on `CandidateProfiles`. The upload time is the application's. Nothing else on the "
        "profile changes, and no autofill runs.\n\n"
        "- Only profiles saved after that application (filled by `source=job_applications`, or by the job seeker); "
        "profiles still waiting for autofill are left alone.\n"
        "- PDF and Word files only; a file that is not one (`NOT_A_DOCUMENT`) or is gone (`RESUME_NOT_FOUND`) is "
        "reported as `failed`. `already`: a resume was stored by the profile page meanwhile (kept).\n"
        "- Takes `limit` job seekers in `UserId` order; send `next_after_user_id` back as `after_user_id` until "
        "`done` is true.\n\n"
        "The database login needs `INSERT` on `CandidateResumes` (`DB_PERMISSION_DENIED` otherwise)."
    ),
    response_model=None,
    responses={
        200: {"description": "What was stored.", "content": {"application/json": {"example": _ATTACH_EXAMPLE}}},
        503: _err("No BONC database (`DB_NOT_CONFIGURED`, `DB_UNREACHABLE`), no `LEGAL_JOB_APPLICATION_FILES_URL` "
                 "(`FILES_URL_NOT_SET`), or the login may not store files (`DB_PERMISSION_DENIED`)."),
    },
)
async def attach_application_resumes(
    body: AttachResumesRequest, request: Request, c: Container = Depends(get_container)
) -> JSONResponse:
    source = _stored_resumes(c, "job_applications")
    assert isinstance(source, JobApplicationResumes)
    resumes = await asyncio.to_thread(
        source.list_attachable,
        user_ids=[str(u) for u in body.user_ids] if body.user_ids else None,
        after_user_id=str(body.after_user_id) if body.after_user_id else None,
        limit=body.limit,
    )
    items = []
    for resume in resumes:
        items.append(await asyncio.to_thread(source.attach, resume, dry_run=body.dry_run))
    counts = {k: sum(1 for i in items if i["status"] == k) for k in ("attached", "would_attach", "already", "failed")}
    logger.info(
        "attach_resumes from %s: %d checked, %s%s", _client_ip(request) or "?", len(items), counts,
        " (dry run)" if body.dry_run else "",
    )
    return JSONResponse({
        "checked": len(items),
        "counts": counts,
        "next_after_user_id": resumes[-1].user_id if resumes else None,
        "done": len(resumes) < body.limit,
        "items": items,
    })


@stored_resumes_router.get(
    "/profile/stored-resumes/batches/{batch_id}",
    tags=[_BATCH_TAG],
    summary="Stored-resume batch status and results (poll this)",
    description=(
        "`status`: `running` → `done` | `cancelled`. `counts` per item status. Each item: the job seeker "
        "(`user_id`), the resume, `item_status` (`queued`, `fetching`, `processing`, `done`, `failed`, `skipped`, "
        "`cancelled`), `resume_job_id`, `stage` while processing, `profile`, `sql` (the save outcome), `error` "
        "(`{code, message, status, stage}`) and `warnings`. `include_profiles=false` leaves the profiles out."
    ),
    response_model=None,
    responses={
        200: {"description": "The batch's current state.", "content": {"application/json": {"example": _BATCH_EXAMPLE}}},
        404: _err("Unknown or expired batch (`BATCH_NOT_FOUND`)."),
    },
)
async def get_resume_batch(
    request: Request,
    batch_id: str = _BATCH_ID_PARAM,
    include_profiles: bool = Query(default=True, description="Include each item's extracted profile."),
    c: Container = Depends(get_container),
) -> JSONResponse:
    batches = _resume_batches(c)
    return JSONResponse(batches.snapshot(batches.get(batch_id, _actor(request)), include_profiles=include_profiles))


@stored_resumes_router.delete(
    "/profile/stored-resumes/batches/{batch_id}",
    status_code=202,
    tags=[_BATCH_TAG],
    summary="Cancel a stored-resume batch",
    description="Stops the batch: the resume being processed is cancelled (nothing saved if it hasn't reached `saving`) and the rest are not started. Finished items keep their results.",
    response_model=None,
    responses={404: _err("Unknown or expired batch (`BATCH_NOT_FOUND`).")},
)
async def cancel_resume_batch(
    request: Request, batch_id: str = _BATCH_ID_PARAM, c: Container = Depends(get_container)
) -> JSONResponse:
    batches = _resume_batches(c)
    batch = batches.cancel(batch_id, _actor(request))
    return JSONResponse(batches.snapshot(batch, include_profiles=False), status_code=202)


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


# --- Field memory (admin) -----------------------------------------------------------------------
_MEMORY_TAG = "Admin: Field memory"


def _memory(c: Container) -> FieldMemory:
    if c.field_memory is None:
        raise FieldMemoryError("FIELD_MEMORY_OFF", "The field memory is turned off (LEGAL_FIELD_MEMORY_ENABLED=false).", 503)
    return c.field_memory


class MemoryHintPreviewRequest(BaseModel):
    resume_text: str = Field(min_length=1, max_length=200_000)


class MemoryHintPreview(BaseModel):
    hint: str | None = Field(description="The lines added to the model's prompt for this text (null: none).")
    found: list[dict[str, str]] = Field(description="Known names in the text: name, kind, as written.")


@router.get(
    "/admin/field-memory",
    tags=[_MEMORY_TAG],
    summary="Field memory summary",
    description="How many names it knows (by status, skill or tool, and source), industry words, users whose "
    "autofill it follows, and the last sync with BONC.",
    response_model=MemorySummary,
)
async def field_memory_summary(c: Container = Depends(get_container)) -> MemorySummary:
    return _memory(c).summary()


@router.get(
    "/admin/field-memory/terms",
    tags=[_MEMORY_TAG],
    summary="List known skills and tools",
    description="Filter by `query` (name or spelling), `kind` (skill, tool), `status` (active, pending, blocked) and "
    "`source` (seed, bonc_taxonomy, user_edit, admin). Names users added (pending) come first, then names users "
    "removed most often.",
    response_model=TermPage,
)
async def field_memory_terms(
    query: str | None = Query(default=None, max_length=100),
    kind: Literal["skill", "tool"] | None = None,
    status: Literal["active", "pending", "blocked"] | None = None,
    source: Literal["seed", "bonc_taxonomy", "user_edit", "admin"] | None = None,
    limit: int = Query(default=100, ge=1, le=500),
    offset: int = Query(default=0, ge=0),
    c: Container = Depends(get_container),
) -> TermPage:
    return _memory(c).list_terms(query=query, kind=kind, status=status, source=source, limit=limit, offset=offset)


@router.post(
    "/admin/field-memory/terms",
    tags=[_MEMORY_TAG],
    summary="Add a skill or tool",
    description="With its other spellings (`aliases`). Used from the next resume.",
    response_model=MemoryTerm,
    status_code=201,
    responses={409: _err("The name, or one of its spellings, is already known (`TERM_EXISTS`, `ALIAS_TAKEN`).")},
)
async def field_memory_add_term(body: MemoryTermInput, c: Container = Depends(get_container)) -> MemoryTerm:
    return _memory(c).add_term(body)


@router.patch(
    "/admin/field-memory/terms/{term_id}",
    tags=[_MEMORY_TAG],
    summary="Change a skill or tool",
    description="Rename it, make it a skill or a tool, approve (`active`) or block it (`blocked`: autofill removes it "
    "from profiles), or replace its spellings. An admin's change is never overwritten by a sync.",
    response_model=MemoryTerm,
    responses={404: _err("No such name (`TERM_NOT_FOUND`)."), 409: _err("Name or spelling already known.")},
)
async def field_memory_update_term(
    body: MemoryTermUpdate, term_id: int = ApiPath(ge=1), c: Container = Depends(get_container)
) -> MemoryTerm:
    return _memory(c).update_term(term_id, body)


@router.get(
    "/admin/field-memory/industry-terms",
    tags=[_MEMORY_TAG],
    summary="List industry words and employers",
    description="Words in an employer's name (`keyword`), whole employer names (`employer`, learned from users or added "
    "by admins) and the UN ISIC sections (`isic`, for reference) mapped to the 17 industry clusters.",
    response_model=list[IndustryTerm],
)
async def field_memory_industry_terms(
    industry: str | None = None,
    kind: Literal["keyword", "employer", "isic"] | None = None,
    status: Literal["active", "pending", "blocked"] | None = None,
    query: str | None = Query(default=None, max_length=100),
    c: Container = Depends(get_container),
) -> list[IndustryTerm]:
    return _memory(c).list_industry_terms(industry=industry, kind=kind, status=status, query=query)


@router.post(
    "/admin/field-memory/industry-terms",
    tags=[_MEMORY_TAG],
    summary="Map an employer or a word to an industry",
    response_model=IndustryTerm,
    status_code=201,
    responses={409: _err("Already mapped (`TERM_EXISTS`)."), 422: _err("Not an industry cluster (`UNKNOWN_INDUSTRY`).")},
)
async def field_memory_add_industry_term(body: IndustryTermInput, c: Container = Depends(get_container)) -> IndustryTerm:
    return _memory(c).add_industry_term(body)


@router.patch(
    "/admin/field-memory/industry-terms/{term_id}",
    tags=[_MEMORY_TAG],
    summary="Change an industry mapping",
    description="Move it to another industry, approve (`active`) or block it.",
    response_model=IndustryTerm,
    responses={404: _err("No such mapping (`TERM_NOT_FOUND`).")},
)
async def field_memory_update_industry_term(
    body: IndustryTermUpdate, term_id: int = ApiPath(ge=1), c: Container = Depends(get_container)
) -> IndustryTerm:
    return _memory(c).update_industry_term(term_id, body)


@router.post(
    "/admin/field-memory/sync",
    tags=[_MEMORY_TAG],
    summary="Learn from BONC now",
    description="Reads BONC's skill and tool lists (`CandidateTaxonomy`) and, for each user autofill saved, what they "
    "changed since (read only), in each configured database: staging (`LEGAL_PROFILE_DB_URL`) and production "
    "(`LEGAL_PROD_PROFILE_DB_URL`). One report per database (`target`). Also runs by itself every "
    "`LEGAL_FIELD_MEMORY_SYNC_MINUTES`.",
    response_model=list[MemorySyncReport],
    responses={503: _err("No BONC database is configured (`DB_NOT_CONFIGURED`).")},
)
async def field_memory_sync(c: Container = Depends(get_container)) -> list[MemorySyncReport]:
    memory = _memory(c)
    writers = [(t, w) for t, w in (("staging", _db_writer(c)), ("prod", _prod_db_writer(c))) if w.is_configured]
    if not writers:
        raise SqlGatewayError("No BONC database is configured (LEGAL_PROFILE_DB_URL).", "DB_NOT_CONFIGURED", 503)
    return [await asyncio.to_thread(memory.sync_from_bonc, w, target=t) for t, w in writers]


@router.post(
    "/admin/field-memory/preview",
    tags=[_MEMORY_TAG],
    summary="What the memory finds in a text",
    description="The prompt lines the memory would add for this resume text, and the known names it contains.",
    response_model=MemoryHintPreview,
)
async def field_memory_preview(body: MemoryHintPreviewRequest, c: Container = Depends(get_container)) -> MemoryHintPreview:
    memory = _memory(c)
    found = memory.index().find(body.resume_text)
    return MemoryHintPreview(
        hint=memory.prompt_hint(body.resume_text),
        found=[{"name": t.name, "kind": t.kind, "written": w} for t, w in found],
    )


# --- SQL Gateway & Sandbox (admin) ------------------------------------------------------------
_SQL_TAG = "Admin: SQL Gateway & Sandbox"


class SqlSchemasListResponse(BaseModel):
    active_schema_id: str
    db_configured: bool
    prod_db_configured: bool = False  # LEGAL_PROD_PROFILE_DB_URL: /api/prod/profile/resume-jobs can save
    # The databases themselves (names only, e.g. "RN_BoncNetwork_Prod"): the profile page labels
    # Staging / Production from them, so the production copy's own endpoint shows as production.
    db_name: str | None = None  # what /api/profile/resume-jobs saves to (LEGAL_PROFILE_DB_URL)
    prod_db_name: str | None = None  # what /api/prod/profile/resume-jobs saves to
    schemas: list[SqlSchemaSpec]


class SqlSchemaImportResponse(BaseModel):
    active_schema_id: str
    schema_spec: SqlSchemaSpec = Field(alias="schema")
    added_custom_fields: list[str] = Field(default_factory=list)

    model_config = {"populate_by_name": True}


class SqlPreviewRequest(BaseModel):
    schema_id: str | None = None
    user_id: str | None = None
    profile: dict[str, Any] = Field(default_factory=dict)
    custom: dict[str, Any] = Field(default_factory=dict)
    execute_sandbox: bool = False
    reset_sandbox: bool = False


@router.get(
    "/admin/sql-schemas",
    tags=[_SQL_TAG],
    summary="List target SQL schemas",
    description="Lists the built-in BONC SQL Server preset (`bonc_mssql`) plus any custom uploaded SQL schemas, and reports whether direct DB persistence (`LEGAL_PROFILE_DB_URL`) is configured.",
    response_model=SqlSchemasListResponse,
)
async def list_sql_schemas(c: Container = Depends(get_container)) -> SqlSchemasListResponse:
    data = _sql_store(c).list_all()
    return SqlSchemasListResponse(
        active_schema_id=data.active_schema_id,
        db_configured=_db_writer(c).is_configured,
        prod_db_configured=_prod_db_writer(c).is_configured,
        db_name=_db_writer(c).database_name,
        prod_db_name=_prod_db_writer(c).database_name,
        schemas=data.schemas,
    )


@router.post(
    "/admin/sql-schemas/import",
    tags=[_SQL_TAG],
    summary="Import a target SQL schema (DDL, CSV, or JSON)",
    description=(
        "Parses SQL `CREATE TABLE` DDL, a SQL Server `sys.columns` CSV export, or a JSON schema specification, "
        "auto-maps columns to `BONCProfileExtraction` fields, and sets it as the active schema. "
        "When `sync_custom_fields=true`, unmapped SQL columns are added as custom autofill fields automatically."
    ),
    response_model=SqlSchemaImportResponse,
    responses={422: _err("Invalid SQL schema (`INVALID_SQL_SCHEMA`).")},
)
async def import_sql_schema(
    body: SqlSchemaImportRequest, request: Request, c: Container = Depends(get_container)
) -> dict[str, Any]:
    spec, added = _sql_store(c).import_schema(body, actor=_actor(request), field_store=_field_store(c))
    data = _sql_store(c).list_all()
    return {
        "active_schema_id": data.active_schema_id,
        "schema": spec.model_dump(mode="json"),
        "added_custom_fields": added,
    }


@router.post(
    "/admin/sql-schemas/{schema_id}/activate",
    tags=[_SQL_TAG],
    summary="Activate a target SQL schema",
    response_model=SqlSchemasListResponse,
    responses={404: _err("SQL schema not found (`SQL_SCHEMA_NOT_FOUND`).")},
)
async def activate_sql_schema(schema_id: str, c: Container = Depends(get_container)) -> SqlSchemasListResponse:
    data = _sql_store(c).set_active(schema_id)
    return SqlSchemasListResponse(
        active_schema_id=data.active_schema_id,
        db_configured=_db_writer(c).is_configured,
        prod_db_configured=_prod_db_writer(c).is_configured,
        db_name=_db_writer(c).database_name,
        prod_db_name=_prod_db_writer(c).database_name,
        schemas=data.schemas,
    )


@router.delete(
    "/admin/sql-schemas/{schema_id}",
    tags=[_SQL_TAG],
    summary="Delete a custom SQL schema",
    response_model=SqlSchemasListResponse,
    responses={
        400: _err("Cannot delete the built-in preset (`CANNOT_DELETE_PRESET`)."),
        404: _err("SQL schema not found (`SQL_SCHEMA_NOT_FOUND`)."),
    },
)
async def delete_sql_schema(schema_id: str, c: Container = Depends(get_container)) -> SqlSchemasListResponse:
    data = _sql_store(c).delete(schema_id)
    return SqlSchemasListResponse(
        active_schema_id=data.active_schema_id,
        db_configured=_db_writer(c).is_configured,
        prod_db_configured=_prod_db_writer(c).is_configured,
        db_name=_db_writer(c).database_name,
        prod_db_name=_prod_db_writer(c).database_name,
        schemas=data.schemas,
    )


@router.post(
    "/admin/sql-schemas/preview",
    tags=[_SQL_TAG],
    summary="Preview SQL mapping or run in isolated SQLite sandbox",
    description="Maps a canonical `BONCProfileExtraction` payload onto `schema_id` and returns table rows + parameterized SQL statements. Set `execute_sandbox=true` to write to the local SQLite sandbox DB and read rows back.",
    response_model=SqlExecutionResult,
    responses={404: _err("SQL schema not found (`SQL_SCHEMA_NOT_FOUND`).")},
)
async def preview_sql_mapping(body: SqlPreviewRequest, c: Container = Depends(get_container)) -> SqlExecutionResult:
    spec = _sql_store(c).get(body.schema_id)
    uid = (body.user_id or "00000000-0000-0000-0000-000000000001").strip()
    if body.execute_sandbox:
        return await asyncio.to_thread(
            _sandbox_runner(c).execute,
            body.profile,
            body.custom,
            spec,
            user_id=uid,
            reset_tables=body.reset_sandbox,
        )
    summaries, statements, warnings = map_profile_to_tables(body.profile, body.custom, spec, user_id=uid)
    return SqlExecutionResult(
        schema_id=spec.id,
        schema_name=spec.name,
        dialect=spec.dialect,
        target="preview_only",
        saved=False,
        user_id=uid,
        tables=summaries,
        statements=statements,
        unmapped_profile_fields=spec.unmapped_profile_fields,
        warnings=warnings,
    )
