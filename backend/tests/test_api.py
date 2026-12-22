"""End-to-end API tests: real parser (pypdf strategy), chunker, registry and services;
stub vector store and LLM."""

import json
import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.container import Container
from app.main import create_app
from app.services.analysis_service import AnalysisService
from app.services.chunker import MarkdownChunker
from app.services.document_parser import DocumentParser, PyPdfTextStrategy
from app.services.document_registry import DocumentRegistry
from app.services.ingestion_service import IngestionService
from app.services.summarizer import DocumentSummarizer, SummaryJobManager
from tests.conftest import StubLLM, StubVectorStore, encrypt_pdf, make_text_pdf

RISK_REPLY = """### Risk 1: Supplier termination for convenience
**Severity:** High
**Source:** [S3]
**Analysis:** The Supplier may terminate "at any time for convenience".

### Overall Observations
Termination rights are asymmetric [S3]."""


@pytest.fixture
def env(tmp_path):
    settings = Settings(data_dir=tmp_path, llm_load_on_startup=False)
    settings.tmp_dir.mkdir(parents=True)
    registry = DocumentRegistry(settings.documents_dir)
    parser = DocumentParser([PyPdfTextStrategy()])
    vector_store, llm = StubVectorStore(), StubLLM()
    chunker = MarkdownChunker(target_tokens=100, max_tokens=200, min_tokens=5)
    container = Container(
        settings=settings,
        registry=registry,
        parser=parser,
        vector_store=vector_store,
        llm=llm,
        ingestion=IngestionService(registry, parser, chunker, vector_store),
        analysis=AnalysisService(vector_store, llm, settings),
        summaries=SummaryJobManager(DocumentSummarizer(vector_store, llm, settings), registry),
    )
    with TestClient(create_app(container=container)) as client:
        yield client, container


def wait_for(client, url, predicate, timeout=10):
    deadline = time.time() + timeout
    while time.time() < deadline:
        body = client.get(url).json()
        if predicate(body):
            return body
        time.sleep(0.05)
    raise AssertionError(f"Timed out waiting on {url}: {body}")


def parse_sse(text):
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.split("\n"))
        events.append((lines["event"], json.loads(lines["data"])))
    return events


def upload(client, data, password=None):
    form = {"password": password} if password else {}
    return client.post("/api/documents", files={"file": ("contract.pdf", data, "application/pdf")}, data=form)


def test_upload_chat_risks_summary_flow(env, contract_pdf):
    client, container = env
    res = upload(client, contract_pdf)
    assert res.status_code == 202, res.text
    doc_id = res.json()["doc_id"]

    doc = wait_for(client, f"/api/documents/{doc_id}", lambda d: d["status"] != "processing")
    assert doc["status"] == "ready", doc
    assert doc["parse_report"]["parser_used"] == "pypdf"
    assert doc["parse_report"]["page_count"] == 2

    chunks = client.get(f"/api/documents/{doc_id}/chunks").json()
    labels = [c["section_label"] for c in chunks]
    assert "Section 3.1" in labels and "Section 4.1" in labels

    # --- Q&A stream ---------------------------------------------------------
    res = client.post(f"/api/documents/{doc_id}/chat", json={"question": "Can the Supplier terminate for convenience?"})
    assert res.status_code == 200
    events = parse_sse(res.text)
    names = [e for e, _ in events]
    assert names[0] == "sources" and names[-1] == "done" and "token" in names
    sources = events[0][1]["sources"]
    assert [s["source_id"] for s in sources] == [f"S{i}" for i in range(1, len(sources) + 1)]
    citations = dict(events)["citations"]
    assert [c["source_id"] for c in citations["citations"]] == ["S1"]
    assert citations["citations"][0]["citation"].startswith("Source: Section")
    assert "legal advice" in dict(events)["done"]["disclaimer"]
    system_prompt = container.llm.calls[-1][0].content
    assert "legal analysis based on the provided text" in system_prompt and "Do not give legal advice" in system_prompt

    # --- Risk analysis -------------------------------------------------------------
    container.llm.reply = RISK_REPLY
    res = client.post(f"/api/documents/{doc_id}/risk-analysis", json={"party": "Customer"})
    events = dict(parse_sse(res.text))
    risk = events["risks"]["risks"][0]
    assert risk["severity"] == "High" and risk["source_ids"] == ["S3"] and not risk["citation_missing"]
    assert "for the Customer" in container.llm.calls[-1][1].content or "Customer" in container.llm.calls[-1][1].content

    # --- Summary (map-reduce job) ------------------------------------------------------
    container.llm.reply = "- Summary bullet (Section 1.1)"
    res = client.post(f"/api/documents/{doc_id}/summary", json={})
    assert res.status_code == 202
    job = wait_for(client, f"/api/documents/{doc_id}/summary", lambda j: j["status"] != "running")
    assert job["status"] == "completed", job
    assert job["summary"] and job["section_summaries"]
    assert job["progress_done"] == job["progress_total"]

    # --- Delete -------------------------------------------------------------------------
    assert client.delete(f"/api/documents/{doc_id}").status_code == 204
    assert client.get(f"/api/documents/{doc_id}").status_code == 404
    assert doc_id not in container.vector_store.chunks


def test_health_shows_product_names_not_parser_or_model_names(env):
    client, _ = env
    health = client.get("/api/health").json()
    assert health["vision_model"] == "BONC Astra AI - Structural Vision Model (SVM)"
    assert health["parsers_available"] == ["pypdf"]  # the SVM ones are covered in test_document_parser
    assert "svm_enhanced" not in str(health) and "marker" not in str(health).lower() and "qwen" not in str(health).lower()


def test_password_errors_are_immediate(env, contract_pdf):
    client, _ = env
    locked = encrypt_pdf(contract_pdf, "pw123")
    res = upload(client, locked)
    assert res.status_code == 422 and res.json()["error"]["code"] == "PASSWORD_REQUIRED"
    res = upload(client, locked, password="nope")
    assert res.json()["error"]["code"] == "INVALID_PASSWORD"
    res = upload(client, locked, password="pw123")
    assert res.status_code == 202
    doc = wait_for(client, f"/api/documents/{res.json()['doc_id']}", lambda d: d["status"] != "processing")
    assert doc["status"] == "ready"
    doc_dir = client.app.state.container.registry.doc_dir(doc["doc_id"])
    assert not (doc_dir / "decrypted.pdf").exists()  # decrypted working copy removed


def test_scanned_pdf_without_ocr_fails_cleanly(env):
    client, _ = env
    res = upload(client, make_text_pdf([[], []]))  # pages with no text layer, no OCR strategy configured
    assert res.status_code == 202
    doc = wait_for(client, f"/api/documents/{res.json()['doc_id']}", lambda d: d["status"] != "processing")
    assert doc["status"] == "failed" and doc["error"]["code"] == "DOCUMENT_UNREADABLE"


def test_analysis_requires_ready_document(env):
    client, _ = env
    assert client.post("/api/documents/" + "0" * 32 + "/chat", json={"question": "x"}).status_code == 404
    assert client.get("/api/documents/../../etc").status_code == 404
    res = client.post("/api/documents", files={"file": ("a.txt", b"hello", "text/plain")})
    assert res.status_code == 415


def test_engine_endpoints(env):
    client, _ = env
    res = client.get("/api/engine")
    assert res.status_code == 200
    assert res.json()["engine"] == "auto"

    res = client.post("/api/engine", json={"engine": "cpu"})
    assert res.status_code == 200
    assert res.json() == {"engine": "cpu", "status": "ok"}
    assert client.get("/api/engine").json()["engine"] == "cpu"

    assert client.post("/api/engine", json={"engine": "invalid"}).status_code == 422


def test_swagger_and_openapi_cover_all_endpoints(env):
    client, _ = env
    assert client.get("/docs").status_code == 200
    assert client.get("/redoc").status_code == 200
    spec_res = client.get("/openapi.json")
    assert spec_res.status_code == 200
    spec = spec_res.json()

    expected_operations = {
        "/api/health": {"get"},
        "/api/engine": {"get", "post"},
        "/api/documents": {"get", "post"},
        "/api/documents/{doc_id}": {"get", "delete"},
        "/api/documents/{doc_id}/chunks": {"get"},
        "/api/documents/{doc_id}/chat": {"post"},
        "/api/documents/{doc_id}/risk-analysis": {"post"},
        "/api/documents/{doc_id}/summary": {"get", "post"},
        "/api/profile/extract-resume": {"post"},
        "/api/profile/resume-jobs": {"post"},
        "/api/profile/resume-jobs/{job_id}": {"get", "delete"},
        "/api/profile/resume-jobs/{job_id}/events": {"get"},
        "/api/prod/profile/resume-jobs": {"post"},
        "/api/prod/profile/resume-jobs/{job_id}": {"get", "delete"},
        "/api/prod/profile/resume-jobs/{job_id}/events": {"get"},
        "/api/profile/stored-resumes/process": {"post"},
        "/api/profile/stored-resumes/attach": {"post"},
        "/api/profile/stored-resumes/batches/{batch_id}": {"get", "delete"},
        "/api/profile/fields": {"get"},
        "/api/admin/profile-fields": {"get", "put"},
        "/api/admin/profile-fields/reset": {"post"},
        "/api/admin/profile-fields/prompt-preview": {"post"},
        "/api/admin/sql-schemas": {"get"},
        "/api/admin/sql-schemas/import": {"post"},
        "/api/admin/sql-schemas/{schema_id}/activate": {"post"},
        "/api/admin/sql-schemas/{schema_id}": {"delete"},
        "/api/admin/sql-schemas/preview": {"post"},
        "/api/admin/field-memory": {"get"},
        "/api/admin/field-memory/terms": {"get", "post"},
        "/api/admin/field-memory/terms/{term_id}": {"patch"},
        "/api/admin/field-memory/industry-terms": {"get", "post"},
        "/api/admin/field-memory/industry-terms/{term_id}": {"patch"},
        "/api/admin/field-memory/sync": {"post"},
        "/api/admin/field-memory/preview": {"post"},
    }
    paths = spec["paths"]
    assert set(paths.keys()) == set(expected_operations.keys())
    for path, methods in expected_operations.items():
        assert methods.issubset(paths[path].keys())
        for method in methods:
            op = paths[path][method]
            assert op.get("tags"), f"{method.upper()} {path} missing OpenAPI tags"
            assert op.get("summary"), f"{method.upper()} {path} missing OpenAPI summary"

    for sse_path, method in (
        ("/api/documents/{doc_id}/chat", "post"),
        ("/api/documents/{doc_id}/risk-analysis", "post"),
        ("/api/profile/resume-jobs/{job_id}/events", "get"),
    ):
        content = paths[sse_path][method]["responses"]["200"]["content"]
        assert "text/event-stream" in content
        assert "application/json" not in content

    profile_content = paths["/api/profile/extract-resume"]["post"]["responses"]["200"]["content"]
    assert "application/json" in profile_content and "text/event-stream" in profile_content

    schemas = spec["components"]["schemas"]
    for name in ("HealthResponse", "EngineStatusResponse", "EngineSelectRequest", "DocumentChunk", "ErrorResponse", "BONCProfileExtraction"):
        assert name in schemas

    # Product branding check: OpenAPI docs must not expose raw model/OCR names.
    spec_text = json.dumps(spec).lower()
    assert "marker" not in spec_text and "qwen" not in spec_text


def test_health_stays_loading_until_profile_warmup_finishes_and_warms_llm_before_embedder(tmp_path, monkeypatch):
    import asyncio
    import threading
    from types import SimpleNamespace
    import app.main as main_mod
    from app.errors import ModelUnavailableError

    events_order = []
    profile_gate = threading.Event()
    embedder_gate = threading.Event()

    class StartupStubLLM(StubLLM):
        def __init__(self, fail=False):
            super().__init__()
            self._fail = fail
            self.status = {"state": "not_loaded", "error": None, "provider": "ollama", "model_name": "BONC Astra AI", "model_path": "BONC Astra AI"}

        def load(self):
            events_order.append("llm.load")
            if self._fail:
                self.status = {**self.status, "state": "error", "error": "offline"}
                raise ModelUnavailableError("offline")
            self.status = {**self.status, "state": "ready"}

        def close(self):
            pass

    class StartupStubEmbedder(StubVectorStore):
        def warm_up(self):
            events_order.append("embedder.warm_up")
            embedder_gate.wait(timeout=2)

    class StartupStubProfileExtractor:
        async def warm_up(self, fields=None):
            events_order.append("profile.warm_up")
            await asyncio.to_thread(profile_gate.wait, 2)

    def make_fake_container(fail_load=False):
        settings = Settings(data_dir=tmp_path, llm_load_on_startup=True)
        settings.tmp_dir.mkdir(parents=True, exist_ok=True)
        vs = StartupStubEmbedder()
        vs.embedder = vs
        return Container(
            settings=settings,
            registry=DocumentRegistry(settings.documents_dir),
            parser=DocumentParser([PyPdfTextStrategy()]),
            vector_store=vs,
            llm=StartupStubLLM(fail=fail_load),
            ingestion=None,
            analysis=None,
            summaries=None,
            profile_extractor=StartupStubProfileExtractor(),
            profile_fields=SimpleNamespace(get=lambda: None),
        )

    monkeypatch.setattr(main_mod, "build_container", lambda _settings: make_fake_container(fail_load=False))
    with TestClient(main_mod.create_app(settings=Settings(data_dir=tmp_path, llm_load_on_startup=True))) as client:
        # Wait until llm.load() has flipped internal state to "ready" and profile.warm_up has started.
        deadline = time.time() + 5
        while "profile.warm_up" not in events_order and time.time() < deadline:
            time.sleep(0.01)
        assert "profile.warm_up" in events_order
        assert "embedder.warm_up" not in events_order
        # Even though llm.status["state"] is "ready", /api/health must still report "loading".
        assert client.app.state.container.llm.status["state"] == "ready"
        assert client.get("/api/health").json()["llm"]["state"] == "loading"

        # Finish profile warm-up while embedder warm-up is still blocked.
        profile_gate.set()
        health = wait_for(client, "/api/health", lambda b: b["llm"]["state"] == "ready", timeout=5)
        assert health["llm"]["state"] == "ready"
        embedder_gate.set()
        deadline = time.time() + 5
        while "embedder.warm_up" not in events_order and time.time() < deadline:
            time.sleep(0.01)
        assert events_order == ["llm.load", "profile.warm_up", "embedder.warm_up"]

    # Load failure must surface as "error", never masked as "loading".
    monkeypatch.setattr(main_mod, "build_container", lambda _settings: make_fake_container(fail_load=True))
    with TestClient(main_mod.create_app(settings=Settings(data_dir=tmp_path, llm_load_on_startup=True))) as client:
        health = wait_for(client, "/api/health", lambda b: b["llm"]["state"] == "error", timeout=5)
        assert health["llm"]["error"] == "offline"
