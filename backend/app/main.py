"""FastAPI entrypoint: ``uvicorn app.main:app`` (run from the ``backend`` directory)."""

from __future__ import annotations

import asyncio
import logging
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import Depends, FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles

from app.api.routes import router, stored_resumes_router
from app.auth import AdminVerifier, build_admin_verifier, require_admin
from app.config import Settings, get_settings
from app.container import Container, build_container
from app.cors import CORS_ALLOW_HEADERS, CORS_ALLOW_METHODS, CorsDiagnostics
from app.errors import LegalBotError

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"

_API_DESCRIPTION = """BONC Astra AI - Structural Vision Model (SVM): document reading (scanned ones too), grounded Q&A, risk review, map-reduce summaries, and BONC profile resume autofill.

### Capabilities
- **Documents & OCR**: Upload PDF, Word (`.doc`/`.docx`), or image files with optional PDF password decryption, quality-scored extraction via **BONC Astra AI - Structural Vision Model (SVM)**, and clause-aware Markdown chunking.
- **Grounded Analysis (SSE)**: Question answering and contract risk / insights review stream Server-Sent Events (`text/event-stream`) with validated `[S#]` source citations.
- **Summaries**: Asynchronous map-reduce document summaries with progress polling.
- **BONC Profile**: Resume parsing and structured profile extraction (`BONCProfileExtraction`), available as both one-shot JSON and live SSE streaming.
- **Skills memory**: The skills, tools and industries autofill knows, learned from BONC's lists and from what users change after autofill (`/api/admin/field-memory`).

### Resume autofill: staging or production
Staging and production each have their own address with the **same paths**. The request, answers and outcome codes are the same; only the base URL, and so the database the profile is saved to, differs.

| | Staging (stage.boncnetwork.com) | Production (www.boncnetwork.com) |
|---|---|---|
| Base URL | `https://boncaistageapi.boncnetwork.com/svm` | `https://boncaiprodapi.boncnetwork.com/svm` |
| Upload a resume | `POST /api/profile/resume-jobs` | `POST /api/profile/resume-jobs` |
| Job status (poll) | `GET /api/profile/resume-jobs/{job_id}` | `GET /api/profile/resume-jobs/{job_id}` |
| Job live (SSE) | `GET /api/profile/resume-jobs/{job_id}/events` | `GET /api/profile/resume-jobs/{job_id}/events` |
| Cancel | `DELETE /api/profile/resume-jobs/{job_id}` | `DELETE /api/profile/resume-jobs/{job_id}` |
| Saves to | Staging database | Production database |

- `user_id` is the user's `UserRowId` in that database (staging and production ids differ).
- A job is only found at the address it was uploaded to.
- Both are open (no token needed) while `LEGAL_RESUME_ENDPOINTS_OPEN` is on.
- **Temporary:** `/api/prod/profile/resume-jobs/...` on the staging address also saves to production. It is the old way, turned off once www.boncnetwork.com uses the production address; don't build on it.

### Error Envelope
Domain errors return JSON in the form `{"error": {"code": "...", "message": "...", "details": {...}}}`.
"""

_OPENAPI_TAGS = [
    {
        "name": "Health & Engine",
        "description": "Service health, available parsers/converters, and runtime inference engine selection.",
    },
    {
        "name": "Documents",
        "description": "Upload, list, inspect, delete, and view indexed chunks for legal or general documents.",
    },
    {
        "name": "Analysis (SSE)",
        "description": "Server-Sent Events (`text/event-stream`) endpoints for citation-grounded Q&A and risk/insights analysis.",
    },
    {
        "name": "Summaries",
        "description": "Start and poll background map-reduce summarization jobs.",
    },
    {
        "name": "BONC Profile",
        "description": "Resume autofill saved to this server's BONC database (`LEGAL_PROFILE_DB_URL`): the staging "
        "database on boncaistageapi.boncnetwork.com, the production database on boncaiprodapi.boncnetwork.com. "
        "Upload, status, live events and cancel, plus the one-shot extract endpoint and the form layout.",
    },
    {
        "name": "BONC Profile (production)",
        "description": "**Temporary, staging address only.** The old way to reach production: these save to the BONC "
        "production database (`LEGAL_PROD_PROFILE_DB_URL`) from the staging server. Use "
        "`https://boncaiprodapi.boncnetwork.com/svm/api/profile/resume-jobs` instead; these are turned off once "
        "www.boncnetwork.com has switched.",
    },
    {
        "name": "Admin: Autofill fields",
        "description": "Control resume autofill without a code change: rename fields, move them between tabs, turn them off, "
        "give the model extra instructions, and add new fields the model fills.",
    },
    {
        "name": "Admin: Field memory",
        "description": "The skills, tools and industries autofill knows: BONC's lists, a starting taxonomy, and what users "
        "change after autofill. The known names a resume contains are listed in the model's prompt, and its answer is "
        "checked against them (spelling, skill or tool, industry from the employers' names). Review names users added, "
        "block wrong ones, add your own.",
    },
    {
        "name": "Admin: SQL Gateway & Sandbox",
        "description": "Manage target SQL schemas (including the pre-loaded BONC MSSQL preset), import SQL DDL / CSV schemas, "
        "and test SQL mapping in an isolated sandbox database.",
    },
]


async def _warm_up(container: Container, app: FastAPI | None = None) -> None:
    """Load the LLM, warm the profile prompt cache, and load the embedding model in the background."""
    try:
        try:
            await asyncio.to_thread(container.llm.load)
        except LegalBotError as exc:
            logger.warning("LLM not loaded: %s", exc.message)
            return
        if container.profile_extractor is not None:
            try:
                fields = container.profile_fields.get() if container.profile_fields else None
                await container.profile_extractor.warm_up(fields)
            except Exception as exc:
                logger.info("Profile prompt cache warm-up skipped: %s", exc)
        elif hasattr(container.llm, "warm_up"):
            try:
                await container.llm.warm_up()
            except Exception as exc:
                logger.info("LLM warm-up skipped: %s", exc)
    finally:
        if app is not None:
            app.state.llm_warming = False
    try:
        await asyncio.to_thread(container.vector_store.embedder.warm_up)
    except Exception:
        logger.warning("Embedding model warm-up failed", exc_info=True)


_FIELD_MEMORY_FIRST_SYNC_S = 60.0  # after start-up, once the model has loaded


async def _field_memory_sync_loop(c: Container) -> None:
    """Teach the field memory BONC's lists and users' edits after autofill (read only), now and then."""
    await asyncio.sleep(_FIELD_MEMORY_FIRST_SYNC_S)
    while True:
        for target, writer in (("staging", c.profile_db_writer), ("prod", c.prod_db_writer)):
            if c.field_memory is None or writer is None or not writer.is_configured:
                continue
            try:
                report = await asyncio.to_thread(c.field_memory.sync_from_bonc, writer, target=target)
                logger.info(
                    "Field memory sync (%s): %d BONC names (%d new), %d users checked, %d changed, %d names added, "
                    "%d activated%s",
                    target, report.taxonomy_terms, report.taxonomy_added, report.users_checked, report.users_changed,
                    report.names_added, report.names_activated, f", error: {report.error}" if report.error else "",
                )
            except Exception:
                logger.warning("Field memory sync (%s) failed", target, exc_info=True)
        await asyncio.sleep(max(60.0, c.settings.field_memory_sync_minutes * 60.0))


def create_app(
    settings: Settings | None = None,
    container: Container | None = None,
    admin_verifier: AdminVerifier | None = None,
) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        c = container or build_container(settings or get_settings())
        app.state.container = c
        app.state.admin_verifier = admin_verifier or build_admin_verifier(c.settings)
        c.registry.recover_interrupted()
        warm_task = None
        app.state.llm_warming = False
        if container is None and c.settings.llm_load_on_startup:
            app.state.llm_warming = True
            warm_task = asyncio.create_task(_warm_up(c, app))
        sync_task = None
        if container is None and c.field_memory is not None and c.settings.field_memory_sync_minutes > 0:
            sync_task = asyncio.create_task(_field_memory_sync_loop(c))
        yield
        app.state.llm_warming = False
        for task in (warm_task, sync_task):
            if task and not task.done():
                task.cancel()
        if container is None:
            c.llm.close()  # stop the LLM worker process

    s = settings or (container.settings if container else get_settings())
    # Under a path of a shared domain (deploy URL_PREFIX, e.g. /svm), nginx strips the prefix and
    # uvicorn's --root-path (UVICORN_ROOT_PATH) puts it back in the ASGI scope, so Swagger loads
    # <prefix>/openapi.json and sends "Try it out" calls to <prefix>/api/...
    app = FastAPI(
        title="SVM Astra AI",
        version="0.1.0",
        description=_API_DESCRIPTION,
        openapi_tags=_OPENAPI_TAGS,
        docs_url="/docs",
        redoc_url="/redoc",
        openapi_url="/openapi.json",
        swagger_ui_parameters={
            "docExpansion": "list",
            "defaultModelsExpandDepth": 2,
            "displayRequestDuration": True,
            "filter": True,
            "tryItOutEnabled": True,
        },
        lifespan=lifespan,
    )

    @app.exception_handler(LegalBotError)
    async def handle_domain_error(_: Request, exc: LegalBotError) -> JSONResponse:
        return JSONResponse(status_code=exc.status_code, content={"error": exc.to_dict()})

    if s.cors_origin_list:
        # Browser frontends on other domains (the BONC admin site). The token travels in the
        # Authorization header, never a cookie, so credentials stay off. Preflight OPTIONS requests
        # are answered here, before the sign-in check.
        app.add_middleware(
            CORSMiddleware,
            allow_origins=s.cors_origin_list,
            allow_methods=CORS_ALLOW_METHODS,
            allow_headers=CORS_ALLOW_HEADERS,
            allow_credentials=False,
            max_age=600,
        )
    # Added last, so it runs first: refused CORS calls get a code + message (JSON / X-CORS-Error / log),
    # and GET /api/cors-check tells any page whether it may call the API (app/cors.py).
    app.add_middleware(CorsDiagnostics, settings=s)

    # Every /api route except /api/health needs a BONC admin token when sign-in is on (app/auth.py).
    app.include_router(router, prefix="/api", dependencies=[Depends(require_admin)])
    if s.stored_resumes_enabled:
        app.include_router(stored_resumes_router, prefix="/api", dependencies=[Depends(require_admin)])
    else:
        # Return 404 even when StaticFiles is mounted at "/" (otherwise POST hits StaticFiles -> 405).
        @app.api_route(
            "/api/profile/stored-resumes/{_:path}",
            methods=["GET", "POST", "PUT", "PATCH", "DELETE"],
            include_in_schema=False,
        )
        async def _stored_resumes_disabled() -> JSONResponse:
            return JSONResponse(
                status_code=404,
                content={
                    "error": {
                        "code": "STORED_RESUMES_DISABLED",
                        "message": "Bulk stored-resumes endpoints are disabled on this server.",
                    }
                },
            )
    if s.serve_ui and STATIC_DIR.is_dir():
        app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
    else:  # API-only server: the Swagger docs are the front page
        @app.get("/", include_in_schema=False)
        async def to_docs(request: Request) -> RedirectResponse:
            return RedirectResponse(request.scope.get("root_path", "").rstrip("/") + "/docs")
    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = create_app()
