"""Application configuration, loaded from environment variables (prefix ``LEGAL_``) or a ``.env`` file."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.branding import AI_MODEL_NAME, LEGACY_PARSER_NAMES, VISION_MODEL_NAME


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="LEGAL_", env_file=".env", extra="ignore")

    # --- Storage -----------------------------------------------------------
    data_dir: Path = Path("data")
    max_upload_mb: int = 50
    max_resume_upload_mb: int = 10
    max_pages: int = 500

    # --- Parsing / OCR -----------------------------------------------------
    # Strategies are tried in order. The first one whose output reaches
    # ``parse_quality_threshold`` wins; otherwise the best-scoring attempt is used.
    parser_strategies: list[str] = Field(
        default_factory=lambda: ["svm", "svm_enhanced", "unstructured", "pypdf"]
    )

    @field_validator("parser_strategies")
    @classmethod
    def _accept_legacy_parser_names(cls, value: list[str]) -> list[str]:
        # .env files written before the rename still say "marker" / "marker_enhanced_ocr".
        return list(dict.fromkeys(LEGACY_PARSER_NAMES.get(name, name) for name in value))

    parse_quality_threshold: float = 0.6
    parse_min_quality: float = 0.15  # below this the document is rejected as unreadable
    min_chars_per_page: int = 200
    ocr_render_dpi: int = 200

    # --- Chunking (token counts are estimates; bge-small has a 512-token limit) ---
    chunk_target_tokens: int = 350
    chunk_max_tokens: int = 480
    chunk_min_tokens: int = 60

    # --- Embeddings & vector store -----------------------------------------
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embedding_device: str = "cpu"
    embedding_batch_size: int = 32
    chroma_collection: str = "legal_chunks"
    retrieval_top_k: int = 3  # 3 high-relevance chunks optimizes prompt speed and avoids CPU prefill lag
    risk_queries_top_k: int = 3

    # --- Product names shown to users (full mapping to the real models: app/branding.py) ---
    # "BONC Astra AI" is the Qwen2.5 LLM: ``ollama_model`` (qwen2.5:3b, qwen2.5:3b-cpu for resume
    # autofill) or the ONNX fallback in ``llm_model_path``. The UI and /health show only this name.
    ai_model_name: str = AI_MODEL_NAME
    # "Structural Vision Model (SVM)" is the Marker (Surya) layout + OCR chain, i.e. the
    # ``svm`` / ``svm_enhanced`` parsers in ``parser_strategies`` (formerly ``marker`` /
    # ``marker_enhanced_ocr``, still accepted).
    vision_model_name: str = VISION_MODEL_NAME

    # --- LLM Providers & Inference -----------------------------------------
    # "auto" detects if local Ollama is active on port 11434 (sub-second latency & 50+ tok/s).
    # If Ollama is offline or unavailable, automatically falls back to local ONNX (DirectML / CPU).
    llm_provider: Literal["auto", "ollama", "onnx"] = "auto"
    ollama_base_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "qwen2.5:3b"
    # How long Ollama keeps the model in memory after a request ("30m", "2h"; -1 = always). An unload
    # costs the next upload a model reload plus re-reading the fixed prompt (~30 s+ on a CPU server).
    ollama_keep_alive: str = "30m"
    # CPU threads Ollama uses (0 = Ollama's own choice: one per core). On a VPS whose memory is
    # shared with other machines, fewer threads write faster: the measured server writes 7.5 tok/s
    # on 6 threads against 4.4 on all 8. Every call sends the same value (a change reloads the model).
    ollama_num_thread: int = 0

    # DirectML int4 model utilizes the GPU for fast token streaming; fallback to CPU folder if absent.
    llm_model_path: Path = (
        Path("models/qwen2.5-7b-instruct-awq-onnx-int4-dml")
        if Path("models/qwen2.5-7b-instruct-awq-onnx-int4-dml").exists()
        else Path("models/qwen2.5-7b-instruct-awq-onnx-int4")
    )
    llm_prompt_template: Literal["chatml", "mistral"] = "chatml"  # chatml=Qwen2.5, mistral=SaulLM
    llm_execution_provider: str | None = "dml" if Path("models/qwen2.5-7b-instruct-awq-onnx-int4-dml").exists() else None
    llm_context_window: int = 8192
    llm_max_new_tokens: int = 1024
    llm_temperature: float = 0.1
    llm_top_p: float = 0.9
    llm_repetition_penalty: float = 1.05
    llm_load_on_startup: bool = True

    # --- Summarization (map-reduce) ----------------------------------------
    summary_map_input_tokens: int = 2500
    summary_map_max_new_tokens: int = 450
    summary_reduce_max_new_tokens: int = 1200

    # --- Profile extraction & SQL gateway -----------------------------------
    # Long resumes (6+ roles) need ~2.5k output tokens; the limit only costs time when used.
    profile_max_new_tokens: int = 3072
    # Use a PDF's own text layer for resumes when it passes the parse quality gate; scanned
    # resumes (and False here) use the same OCR chain as legal/normal documents.
    profile_prefer_text_layer: bool = True
    # Optional target database for direct profile persistence:
    #   mssql://user:password@host:1433/DatabaseName   or   sqlite:///path/to/profile.db
    # Unset = stateless extraction (Sandbox SQLite remains available for testing).
    profile_db_url: str | None = None
    # The production BONC database, written by the /api/prod/profile/resume-jobs endpoints (same
    # form as profile_db_url). profile_db_url is the staging one. Unset = no prod endpoints' save.
    prod_profile_db_url: str | None = None
    profile_db_encrypt: bool = True
    profile_db_trust_cert: bool = True
    profile_db_timeout_s: int = 15
    # POST /api/profile/resume-jobs without user_id is rejected (422 USER_ID_REQUIRED) unless it sends
    # save=false, so a page that forgets the job seeker's id fails loudly instead of silently not saving.
    resume_jobs_require_user_id: bool = True
    # Bulk stored-resumes batch endpoints (/api/profile/stored-resumes/*). Set false on production so
    # bulk processing stays on staging only.
    stored_resumes_enabled: bool = True
    # Only calls made on the server itself (straight to 127.0.0.1:<APP_PORT>, not through nginx) may
    # use the bulk endpoints; calls through the public address get 403 STORED_RESUMES_LOCAL_ONLY.
    # For production while they need no sign-in: one bulk call can overwrite many real profiles.
    stored_resumes_local_only: bool = False
    # Where the resumes attached to job applications (JobApplications.ResumeUrl = /uploads/...) are
    # downloaded from, e.g. https://api.boncnetwork.com for production. Unset = the bulk endpoints'
    # source "job_applications" is off (503 FILES_URL_NOT_SET).
    job_application_files_url: str | None = None

    # --- Web pages ------------------------------------------------------------
    # The demo / profile pages in app/static. The server deploy turns them off: it serves only the
    # API and its Swagger docs (/docs), and "/" redirects to /docs.
    serve_ui: bool = True
    # Let API calls made by those pages skip sign-in (server demo). Only requests whose Referer is one
    # of the pages on this same host qualify; Swagger, scripts and other apps still need a token. A
    # page can't keep a secret, so anyone imitating the pages gets the same access. Needs serve_ui.
    demo_pages_open: bool = False

    # --- Sign-in (BONC admin tokens, verified by the BONC .NET backend; see app/auth.py) ---
    # Unset = sign-in off (local development). Set it on any server reachable from outside.
    auth_verify_url: str | None = None  # e.g. https://<bonc-api>/api/userService/getUserDetail
    # verify-admin = purpose-built .NET verifier (bonc-auth contract: {adminId, role, sessionId});
    # user-detail  = .NET's existing getUserDetail, roles checked here (what BONC staging uses).
    auth_style: Literal["verify-admin", "user-detail"] = "verify-admin"
    auth_admin_roles: str = "Admin,SuperAdmin"  # user-detail: comma-separated roles that count as admin
    # Resume autofill endpoints without sign-in: /api/profile/resume-jobs (profile page) and
    # /api/profile/stored-resumes (backend team). Anyone who can reach the server can then read
    # extracted profiles and save them to the BONC database. Every other /api route still needs a token.
    resume_endpoints_open: bool = True
    auth_cache_seconds: float = 60.0  # trust an accepted token this long before asking .NET again (0 = every call)
    auth_verify_method: Literal["GET", "POST"] = "GET"  # verify-admin only
    auth_timeout_s: float = 5.0
    # Extra headers for service-to-service auth with the verifier, as JSON: {"X-Api-Key": "..."}
    auth_service_headers: dict[str, str] = Field(default_factory=dict)

    # --- CORS (browser frontends on other domains, e.g. the BONC admin site) ---------------------
    # Comma-separated exact origins (scheme://host[:port], no path, no wildcard). Empty = no CORS;
    # server-to-server calls (the .NET backend) never need it.
    cors_origins: str = ""

    # --- Field memory: known skills, tools and industries (app/services/field_memory.py) ----------
    field_memory_enabled: bool = True
    # List the known skills and tools a resume contains in the model's prompt (else only the
    # after-model check uses the memory). Off: with qwen3.5:2b the list made skills+tools worse
    # (F1 92.5% -> 78.6% on 20 vision resumes, 2026-12-15): the model copied names from it or
    # stopped listing its own. Worth a new test with a bigger model.
    field_memory_prompt_hint: bool = False
    # Read BONC's lists (CandidateTaxonomy) and users' edits after autofill this often, read only
    # (0 = only when an admin asks: POST /api/admin/field-memory/sync).
    field_memory_sync_minutes: float = 360.0

    @field_validator("auth_style", mode="before")
    @classmethod
    def _normalise_auth_style(cls, v: object) -> object:
        return v.strip().lower() if isinstance(v, str) else v

    @field_validator("cors_origins")
    @classmethod
    def _check_cors_origins(cls, v: str) -> str:
        out: list[str] = []
        for part in v.split(","):
            origin = part.strip().rstrip("/")
            if not origin:
                continue
            if "*" in origin or "://" not in origin:
                raise ValueError(f"LEGAL_CORS_ORIGINS: {part.strip()!r} is not an exact origin like https://admin.example.com")
            if "/" in origin.split("://", 1)[1]:
                raise ValueError(f"LEGAL_CORS_ORIGINS: {part.strip()!r} has a path; give the origin only")
            out.append(origin)
        return ",".join(dict.fromkeys(out))

    @property
    def auth_admin_role_list(self) -> list[str]:
        return [r.strip() for r in self.auth_admin_roles.split(",") if r.strip()]

    @property
    def cors_origin_list(self) -> list[str]:
        return [o for o in self.cors_origins.split(",") if o]

    @property
    def documents_dir(self) -> Path:
        return self.data_dir / "documents"

    @property
    def chroma_dir(self) -> Path:
        return self.data_dir / "chroma"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    @property
    def profile_fields_file(self) -> Path:
        """The admin's layout of the resume autofill fields (see app.services.profile_fields)."""
        return self.data_dir / "profile_fields.json"

    @property
    def sql_schemas_file(self) -> Path:
        """Uploaded/configured target SQL schemas for the gateway & sandbox."""
        return self.data_dir / "sql_schemas.json"

    @property
    def field_memory_file(self) -> Path:
        """The field memory's SQLite database (see app.services.field_memory)."""
        return self.data_dir / "field_memory.db"

    @property
    def sandbox_db_file(self) -> Path:
        """Local SQLite sandbox database used to test schema mapping without touching production."""
        return self.data_dir / "sandbox_profile.db"

    @property
    def max_upload_bytes(self) -> int:
        return self.max_upload_mb * 1024 * 1024

    @property
    def max_resume_upload_bytes(self) -> int:
        return self.max_resume_upload_mb * 1024 * 1024


@lru_cache
def get_settings() -> Settings:
    return Settings()
