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

from app.api.routes import router
from app.auth import AdminVerifier, build_admin_verifier, require_admin
from app.config import Settings, get_settings
from app.container import Container, build_container
from app.errors import LegalBotError

logger = logging.getLogger(__name__)
STATIC_DIR = Path(__file__).parent / "static"


async def _warm_up(container: Container) -> None:
    """Load the LLM and embedding model in the background so the first request is fast."""
    try:
        await asyncio.to_thread(container.vector_store.embedder.warm_up)
    except Exception:
        logger.warning("Embedding model warm-up failed", exc_info=True)
    try:
        await asyncio.to_thread(container.llm.load)
    except LegalBotError as exc:
        logger.warning("LLM not loaded: %s", exc.message)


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
        if container is None and c.settings.llm_load_on_startup:
            warm_task = asyncio.create_task(_warm_up(c))
        yield
        if warm_task and not warm_task.done():
            warm_task.cancel()
        if container is None:
            c.llm.close()  # stop the LLM worker process

    s = settings or (container.settings if container else get_settings())
    # Under a path of a shared domain (deploy URL_PREFIX, e.g. /svm), nginx strips the prefix and
    # uvicorn's --root-path (UVICORN_ROOT_PATH) puts it back in the ASGI scope, so Swagger loads
    # <prefix>/openapi.json and sends "Try it out" calls to <prefix>/api/...
    app = FastAPI(
        title="SVM Astra AI",
        description="BONC Astra AI - Structural Vision Model (SVM): reads documents (scanned ones too), answers questions about them, flags risks, writes summaries and fills profiles from resumes.",
        version="0.1.0",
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
            allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
            allow_headers=["Authorization", "Content-Type"],
            allow_credentials=False,
            max_age=600,
        )

    # Every /api route except /api/health needs a BONC admin token when sign-in is on (app/auth.py).
    app.include_router(router, prefix="/api", dependencies=[Depends(require_admin)])
    if s.serve_ui and STATIC_DIR.is_dir():
        app.mount("/", StaticFiles(directory=STATIC_DIR, html=True), name="ui")
    else:  # API-only server: the Swagger docs are the front page
        @app.get("/", include_in_schema=False)
        async def to_docs(request: Request) -> RedirectResponse:
            return RedirectResponse(request.scope.get("root_path", "").rstrip("/") + "/docs")
    return app


logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
app = create_app()
