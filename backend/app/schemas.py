"""Pydantic models shared by the API layer and the services."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Literal

from pydantic import BaseModel, Field, computed_field, field_validator

from app.branding import AI_MODEL_NAME, VISION_MODEL_NAME, public_parser_name, public_parser_text

DISCLAIMER = (
    "This is an automated legal analysis based on the provided document text. "
    "It is not legal advice. Consult a qualified lawyer before relying on it."
)


def utcnow() -> datetime:
    return datetime.now(timezone.utc)


def format_pages(page_start: int, page_end: int) -> str:
    return f"p. {page_start}" if page_start == page_end else f"pp. {page_start}–{page_end}"


# --- Documents ----------------------------------------------------------------
class DocumentStatus(str, Enum):
    PROCESSING = "processing"
    READY = "ready"
    FAILED = "failed"


# Reports and errors are shown to users, so the SVM parsers appear under the product name
# (see app.branding). The validators also rename records saved before the rename ("marker").
class ErrorInfo(BaseModel):
    code: str = Field(description="Stable machine-readable error code.", examples=["DOCUMENT_NOT_FOUND"])
    message: str = Field(description="Human-readable explanation of the error.")
    details: dict[str, Any] | None = Field(default=None, description="Optional structured error details.")

    @field_validator("message")
    @classmethod
    def _public_message(cls, value: str) -> str:
        return public_parser_text(value)


class ErrorResponse(BaseModel):
    """Standard error envelope returned by domain exceptions."""

    error: ErrorInfo


class LLMStatus(BaseModel):
    state: str = Field(description="Model lifecycle state (`not_loaded`, `loading`, `ready`, `error`).", examples=["ready"])
    error: str | None = Field(default=None, description="Load or runtime error message, if any.")
    provider: str | None = Field(default=None, description="Active inference provider.", examples=["ollama"])
    model_name: str | None = Field(default=None, description="Public product name for the LLM.", examples=[AI_MODEL_NAME])
    model_path: str | None = Field(default=None, description="Public product name (kept for backwards compatibility).", examples=[AI_MODEL_NAME])


class HealthResponse(BaseModel):
    status: str = Field(examples=["ok"])
    llm: LLMStatus
    vision_model: str = Field(examples=[VISION_MODEL_NAME])
    parsers_available: list[str] = Field(examples=[[VISION_MODEL_NAME, "pypdf"]])
    word_converters: list[str] = Field(examples=[["libreoffice"]])


class EngineStatusResponse(BaseModel):
    engine: str = Field(description="Active default engine mode (`auto`, `gpu`, or `cpu`).", examples=["auto"])
    provider: str = Field(description="Active backend provider.", examples=["ollama"])


class EngineSelectRequest(BaseModel):
    engine: Literal["auto", "gpu", "cpu"] = Field(
        default="auto",
        description="Default execution engine preference applied when requests omit `engine`.",
        examples=["auto"],
    )


class EngineUpdateResponse(BaseModel):
    engine: Literal["auto", "gpu", "cpu"]
    status: str = Field(examples=["ok"])


class WarmupResponse(BaseModel):
    status: str = Field(examples=["warming"])


class ParseReport(BaseModel):
    parser_used: str
    page_count: int
    quality_score: float
    low_text_pages: list[int] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)

    @field_validator("parser_used")
    @classmethod
    def _public_parser(cls, value: str) -> str:
        return public_parser_name(value)

    @field_validator("warnings")
    @classmethod
    def _public_warnings(cls, value: list[str]) -> list[str]:
        return [public_parser_text(w) for w in value]


class DocumentInfo(BaseModel):
    doc_id: str
    filename: str
    status: DocumentStatus
    doc_type: str = "legal"  # "legal" | "normal"
    category: str = "auto"
    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    chunk_count: int = 0
    parse_report: ParseReport | None = None
    error: ErrorInfo | None = None


# --- Requests -------------------------------------------------------------------
class ChatRequest(BaseModel):
    question: str = Field(min_length=1, max_length=2000)
    top_k: int | None = Field(default=None, ge=1, le=20)
    engine: Literal["auto", "gpu", "cpu"] | None = None


class RiskAnalysisRequest(BaseModel):
    party: str | None = Field(
        default=None,
        max_length=200,
        description="The party whose position is analysed, e.g. 'Customer' or 'Licensee'.",
    )
    focus: str | None = Field(
        default=None, max_length=500, description="Optional topic to focus on, e.g. 'termination'."
    )
    engine: Literal["auto", "gpu", "cpu"] | None = None


class SummaryRequest(BaseModel):
    force: bool = False
    engine: Literal["auto", "gpu", "cpu"] | None = None


# --- Citations & analysis results ---------------------------------------------------
class SourceChunk(BaseModel):
    """A document excerpt shown to the LLM, with everything the UI needs to display it."""

    source_id: str  # "S1", "S2", ... as referenced in the LLM output
    chunk_id: str
    section_label: str  # e.g. "Section 4.1"
    section_title: str  # e.g. "Termination for Convenience"
    header_path: list[str]
    page_start: int
    page_end: int
    text: str  # exact source text
    score: float | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def citation(self) -> str:
        label = self.section_label
        if self.section_title and self.section_title.lower() not in label.lower():
            label = f"{label} — {self.section_title}"
        return f"Source: {label}, {format_pages(self.page_start, self.page_end)}"


class DocumentChunk(BaseModel):
    """A single indexed Markdown chunk stored for retrieval."""

    chunk_id: str
    text: str
    doc_id: str
    chunk_index: int
    header_path: str
    section_label: str
    section_title: str
    page_start: int
    page_end: int
    token_estimate: int


class RiskFinding(BaseModel):
    title: str
    severity: Literal["High", "Medium", "Low", "Unspecified"]
    analysis: str
    source_ids: list[str] = Field(default_factory=list)
    invalid_source_ids: list[str] = Field(default_factory=list)
    citation_missing: bool = False


# --- Summaries -------------------------------------------------------------------
class SummaryStatus(str, Enum):
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class SectionSummary(BaseModel):
    label: str
    page_start: int
    page_end: int
    summary: str


class SummaryJob(BaseModel):
    doc_id: str
    status: SummaryStatus
    progress_done: int = 0
    progress_total: int = 0
    summary: str | None = None
    section_summaries: list[SectionSummary] = Field(default_factory=list)
    error: ErrorInfo | None = None
    started_at: datetime = Field(default_factory=utcnow)
    completed_at: datetime | None = None
    disclaimer: str = DISCLAIMER
