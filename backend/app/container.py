"""Wires the services together. Tests build a ``Container`` with stub services instead."""

from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings
from app.services.analysis_service import AnalysisService
from app.services.chunker import MarkdownChunker
from app.services.document_parser import DocumentParser
from app.services.document_registry import DocumentRegistry
from app.services.field_memory import FieldMemory
from app.services.ingestion_service import IngestionService
from app.services.llm_generator import LLMGenerator
from app.services.profile_extractor import ProfileExtractionService
from app.services.profile_fields import ProfileFieldStore
from app.services.resume_jobs import ResumeJobManager
from app.services.stored_resumes import ResumeBatchManager
from app.services.sql_gateway import ProfileDbWriter, SqliteSandboxRunner, SqlSchemaStore
from app.services.summarizer import DocumentSummarizer, SummaryJobManager
from app.services.vector_store import Embedder, VectorStore


@dataclass
class Container:
    settings: Settings
    registry: DocumentRegistry
    parser: DocumentParser
    vector_store: VectorStore
    llm: LLMGenerator
    ingestion: IngestionService
    analysis: AnalysisService
    summaries: SummaryJobManager
    profile_extractor: ProfileExtractionService | None = None
    profile_fields: ProfileFieldStore | None = None  # admin layout of the autofill fields
    sql_schemas: SqlSchemaStore | None = None
    sandbox_runner: SqliteSandboxRunner | None = None
    profile_db_writer: ProfileDbWriter | None = None  # staging (LEGAL_PROFILE_DB_URL)
    prod_db_writer: ProfileDbWriter | None = None  # production (LEGAL_PROD_PROFILE_DB_URL)
    resume_jobs: ResumeJobManager | None = None  # background resume autofill jobs
    resume_batches: ResumeBatchManager | None = None  # bulk processing of resumes stored by the profile page
    field_memory: FieldMemory | None = None  # known skills, tools and industries


def prod_writer(settings: Settings) -> ProfileDbWriter:
    """The writer for the production database: the same settings with LEGAL_PROD_PROFILE_DB_URL."""
    return ProfileDbWriter(settings.model_copy(update={"profile_db_url": settings.prod_profile_db_url}))


def build_container(settings: Settings) -> Container:
    for directory in (settings.data_dir, settings.documents_dir, settings.tmp_dir):
        directory.mkdir(parents=True, exist_ok=True)

    registry = DocumentRegistry(settings.documents_dir)
    parser = DocumentParser.from_settings(settings)
    chunker = MarkdownChunker(
        target_tokens=settings.chunk_target_tokens,
        max_tokens=settings.chunk_max_tokens,
        min_tokens=settings.chunk_min_tokens,
    )
    embedder = Embedder(settings.embedding_model, settings.embedding_device, settings.embedding_batch_size)
    vector_store = VectorStore(settings.chroma_dir, settings.chroma_collection, embedder)
    llm = LLMGenerator.from_settings(settings)
    field_memory = (
        FieldMemory(settings.field_memory_file, prompt_hint=settings.field_memory_prompt_hint)
        if settings.field_memory_enabled
        else None
    )
    profile_extractor = ProfileExtractionService(parser, llm, settings, field_memory)

    return Container(
        settings=settings,
        registry=registry,
        parser=parser,
        vector_store=vector_store,
        llm=llm,
        ingestion=IngestionService(registry, parser, chunker, vector_store),
        analysis=AnalysisService(vector_store, llm, settings),
        summaries=SummaryJobManager(DocumentSummarizer(vector_store, llm, settings), registry),
        profile_extractor=profile_extractor,
        profile_fields=ProfileFieldStore(settings.profile_fields_file),
        sql_schemas=SqlSchemaStore(settings.sql_schemas_file),
        sandbox_runner=SqliteSandboxRunner(settings.sandbox_db_file),
        profile_db_writer=ProfileDbWriter(settings),
        prod_db_writer=prod_writer(settings),
        resume_jobs=ResumeJobManager(),
        field_memory=field_memory,
    )
