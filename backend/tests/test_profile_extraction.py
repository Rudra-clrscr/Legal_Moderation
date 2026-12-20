"""Tests for BONC resume profile extraction schema, service, and API endpoint."""

from __future__ import annotations

import io
import json
import re
import zipfile

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.container import Container
from app.errors import LLMGenerationError, ModelUnavailableError
from app.main import create_app
from app.profile_schemas import BONCProfileExtraction
from app.services.analysis_service import AnalysisService
from app.services.chunker import MarkdownChunker
from app.services.document_parser import DocumentParser, ParsedPage, PyPdfTextStrategy
from app.services.document_registry import DocumentRegistry
from app.services.ingestion_service import IngestionService
from app.services.profile_extractor import ProfileExtractionService, parse_profile_json
from app.services.summarizer import DocumentSummarizer, SummaryJobManager
from tests.conftest import StubLLM, StubVectorStore, encrypt_pdf, make_text_pdf

RESUME_PAGES = [
    [
        "AARAV MEHTA",
        "Senior Software Engineer | Gurgaon, India",
        "Phone: +91 98765 43210 | LinkedIn: https://linkedin.com/in/aarav-mehta",
        "SUMMARY",
        "Backend engineer with 6 years building Python APIs and payment systems.",
        "EXPERIENCE",
        "Nimbus Commerce - Senior Software Engineer (Full Time), Gurgaon (Apr 2021 - Present)",
        "Led payments and invoicing microservices.",
        "EDUCATION",
        "Delhi Technological University - B.Tech in Computer Engineering (2013 - May 2017)",
    ]
]

SAMPLE_LLM_JSON = {
    "basic_details": {
        "first_name": "Aarav",
        "middle_name": None,
        "last_name": "Mehta",
        "alternate_phone_number": "+91 98765 43210",
        "gender": None,
        "primary_address": {
            "house_flat_building": None,
            "street_area_locality": None,
            "landmark": None,
            "country": "India",
            "state": None,
            "city": "Gurgaon",
            "pincode": None,
        },
        "additional_addresses": [],
    },
    "networking": {
        "profession": "Senior Software Engineer",
        "location": "Gurgaon, India",
        "date_of_birth": None,
        "tag_line": None,
        "about": "Backend engineer with 6 years building Python APIs and payment systems.",
        "social_links": [
            {"platform": "linkedin", "url": "https://linkedin.com/in/aarav-mehta"},
        ],
    },
    "education_and_experience": {
        "education": [
            {
                "institute_name": "Delhi Technological University",
                "degree": "B.Tech",
                "field_of_study": "Computer Engineering",
                "location": None,
                "from_date": "2013",
                "to_date": "May 2017",
                "currently_studying_here": False,
                "description": None,
            }
        ],
        "experience": [
            {
                "company_name": "Nimbus Commerce",
                "designation": "Senior Software Engineer",
                "employment_type": "Full Time",
                "location": "Gurgaon",
                "from_date": "Apr 2021",
                "to_date": "Present",
                "currently_working_here": False,
                "description": "Led payments and invoicing microservices.",
            }
        ],
    },
    "career_preferences": {
        "mode": None,
        "job_category": None,
        "employment_type": None,
        "work_mode": None,
        "preferred_country": None,
        "preferred_state": None,
        "preferred_city": None,
        "experience_years_min": None,
        "experience_years_max": None,
        "salary_inr_per_year_min": None,
        "salary_inr_per_year_max": None,
    },
}


class FakeOffice:
    def __init__(self, pdf_bytes: bytes) -> None:
        self.pdf_bytes = pdf_bytes

    def available_backends(self) -> list[str]:
        return ["fake"]

    def to_pdf(self, src, dst, password=None) -> None:
        dst.write_bytes(self.pdf_bytes)


class UnavailableLLM(StubLLM):
    async def ensure_ready(self) -> None:
        raise ModelUnavailableError("No local model configured.")


def build_test_container(
    tmp_path,
    *,
    llm: StubLLM | None = None,
    max_resume_upload_mb: int = 10,
    office_pdf: bytes | None = None,
) -> Container:
    settings = Settings(
        data_dir=tmp_path,
        max_resume_upload_mb=max_resume_upload_mb,
        llm_load_on_startup=False,
    )
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    registry = DocumentRegistry(settings.documents_dir)
    office = FakeOffice(office_pdf) if office_pdf is not None else None
    parser = DocumentParser([PyPdfTextStrategy()], office_converter=office)
    vector_store = StubVectorStore()
    active_llm = llm or StubLLM(reply=json.dumps(SAMPLE_LLM_JSON))
    chunker = MarkdownChunker(target_tokens=100, max_tokens=200, min_tokens=5)
    return Container(
        settings=settings,
        registry=registry,
        parser=parser,
        vector_store=vector_store,
        llm=active_llm,
        ingestion=IngestionService(registry, parser, chunker, vector_store),
        analysis=AnalysisService(vector_store, active_llm, settings),
        summaries=SummaryJobManager(DocumentSummarizer(vector_store, active_llm, settings), registry),
        profile_extractor=ProfileExtractionService(parser, active_llm, settings),
    )


@pytest.fixture
def env(tmp_path):
    resume_pdf = make_text_pdf(RESUME_PAGES)
    container = build_test_container(tmp_path, office_pdf=resume_pdf)
    with TestClient(create_app(container=container)) as client:
        yield client, container, resume_pdf


# ---------------------------------------------------------------------------
# Unit tests: schema & JSON parsing
# ---------------------------------------------------------------------------
def test_empty_profile_keeps_missing_fields_null_and_empty():
    for raw in ({}, {"basic_details": None, "networking": None, "education_and_experience": None, "career_preferences": None}):
        profile = BONCProfileExtraction.model_validate(raw)
        assert profile.basic_details.first_name is None
        assert profile.basic_details.gender is None
        assert profile.basic_details.additional_addresses == []
        assert profile.networking.date_of_birth is None
        assert profile.networking.social_links == []
        assert profile.education_and_experience.education == []
        assert profile.education_and_experience.experience == []
        assert profile.career_preferences.mode is None
        assert profile.career_preferences.job_category is None
        assert profile.career_preferences.work_mode is None
        assert profile.career_preferences.employment_type is None
        assert profile.career_preferences.salary_inr_per_year_min is None


def test_parse_profile_json_handles_fences_wrappers_and_invalid_json():
    fenced = 'Here is the extracted profile:\n```json\n{"profile": {"basic_details": {"first_name": "Aarav",}}}\n```'
    parsed = parse_profile_json(fenced)
    assert parsed["basic_details"]["first_name"] == "Aarav"

    wrapped = '{"data": {"networking": {"profession": "Designer"}}}'
    assert parse_profile_json(wrapped)["networking"]["profession"] == "Designer"

    # Truncated mid-string / mid-key / trailing colon / partial literal
    truncated_str = '{"basic_details": {"first_name": "Suresh"}, "education_and_experience": {"experience": [{"company_name": "NTT", "from_date": "July 2'
    repaired = parse_profile_json(truncated_str)
    assert repaired["basic_details"]["first_name"] == "Suresh"
    assert repaired["education_and_experience"]["experience"][0]["company_name"] == "NTT"

    truncated_colon = '{"basic_details": {"first_name": "Nagesh"}, "networking": {"profession":'
    repaired2 = parse_profile_json(truncated_colon)
    assert repaired2["basic_details"]["first_name"] == "Nagesh"

    with pytest.raises(LLMGenerationError):
        parse_profile_json("Sorry, I cannot process this.")
    with pytest.raises(LLMGenerationError):
        parse_profile_json("{not: valid: json")


def test_enum_matching_partial_dates_and_ongoing_roles():
    payload = {
        "basic_details": {
            "gender": "Unknown",
            "additional_addresses": [{}, {"city": "Pune"}],
        },
        "networking": {
            "social_links": [
                {"platform": "github", "url": "https://github.com/aarav"},
                {"platform": "Portfolio", "url": "https://aarav.dev"},
                {"platform": "LinkedIn", "url": ""},
            ]
        },
        "education_and_experience": {
            "education": [
                {"institute_name": None, "degree": None},
                {
                    "institute_name": "IIT Delhi",
                    "degree": "B.Tech",
                    "from_date": "2013",
                    "to_date": "May 2017",
                    "currently_studying_here": False,
                },
            ],
            "experience": [
                {"company_name": None, "designation": None},
                {
                    "company_name": "Nimbus",
                    "designation": "Engineer",
                    "employment_type": "Full Time",
                    "from_date": "Apr 2021",
                    "to_date": "Present",
                    "currently_working_here": False,
                },
            ],
        },
        "career_preferences": {
            "job_category": "Spacecraft",
            "employment_type": "Full-time",
            "work_mode": "onsite",
            "experience_years_min": "-2",
            "salary_inr_per_year_min": "1200000",
        },
    }
    profile = BONCProfileExtraction.model_validate(payload)
    assert profile.basic_details.gender is None
    assert len(profile.basic_details.additional_addresses) == 1
    assert profile.basic_details.additional_addresses[0].city == "Pune"

    assert [(s.platform, s.url) for s in profile.networking.social_links] == [
        ("GitHub", "https://github.com/aarav"),
        ("Other", "https://aarav.dev"),
    ]

    assert len(profile.education_and_experience.education) == 1
    edu = profile.education_and_experience.education[0]
    assert edu.from_date == "2013" and edu.to_date == "May 2017" and not edu.currently_studying_here

    assert len(profile.education_and_experience.experience) == 1
    exp = profile.education_and_experience.experience[0]
    assert exp.employment_type == "Full-time"
    assert exp.currently_working_here is True and exp.to_date is None

    assert profile.career_preferences.job_category is None
    assert profile.career_preferences.employment_type == "Full-Time"
    assert profile.career_preferences.work_mode == "On-Site"
    assert profile.career_preferences.experience_years_min is None
    assert profile.career_preferences.salary_inr_per_year_min == 1200000


def test_long_resume_is_trimmed_to_context_window(tmp_path):
    long_pages = [["Aarav Mehta", "Python Engineer"] + ["Built distributed services at scale. " * 20] * 40]
    pdf_path = tmp_path / "long_resume.pdf"
    pdf_path.write_bytes(make_text_pdf(long_pages))

    llm = StubLLM(reply=json.dumps(SAMPLE_LLM_JSON))
    llm.context_window = 2048
    settings = Settings(data_dir=tmp_path, profile_max_new_tokens=300, llm_load_on_startup=False)
    service = ProfileExtractionService(DocumentParser([PyPdfTextStrategy()]), llm, settings)

    import asyncio

    result = asyncio.run(service.extract_from_file(pdf_path))
    assert result.basic_details.first_name == "Aarav"
    prompt_tokens = llm.count_tokens(llm.render_prompt(llm.calls[-1]))
    assert prompt_tokens <= llm.context_window - settings.profile_max_new_tokens


# ---------------------------------------------------------------------------
# API & pipeline isolation tests
# ---------------------------------------------------------------------------
def test_extract_resume_pdf_and_pipeline_isolation(env):
    client, container, resume_pdf = env
    res = client.post(
        "/api/profile/extract-resume?layout=canonical",
        files={"file": ("aarav_resume.pdf", resume_pdf, "application/pdf")},
    )
    assert res.status_code == 200, res.text
    body = res.json()

    assert body["basic_details"]["first_name"] == "Aarav"
    assert body["basic_details"]["last_name"] == "Mehta"
    assert body["basic_details"]["gender"] is None
    assert body["networking"]["social_links"] == [
        {"platform": "LinkedIn", "url": "https://linkedin.com/in/aarav-mehta"}
    ]
    assert body["education_and_experience"]["experience"][0]["employment_type"] == "Full-time"
    assert body["education_and_experience"]["experience"][0]["currently_working_here"] is True
    assert body["education_and_experience"]["experience"][0]["to_date"] is None
    assert body["career_preferences"]["mode"] is None
    assert body["career_preferences"]["job_category"] is None

    # Verify LLM saw the parsed resume content inside <resume_text>
    user_prompt = container.llm.calls[-1][1].content
    assert "<resume_text>" in user_prompt and "Nimbus Commerce" in user_prompt

    # Verify zero chunking, embedding, ChromaDB, registry, or temp file persistence
    assert container.registry.list() == []
    assert container.vector_store.chunks == {}
    assert list(container.settings.tmp_dir.iterdir()) == []


def test_extract_resume_docx_and_doc(env):
    client, container, _ = env

    docx_buf = io.BytesIO()
    with zipfile.ZipFile(docx_buf, "w") as archive:
        archive.writestr("word/document.xml", "<w:document/>")
    doc_bytes = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\0" * 64 + "WordDocument".encode("utf-16-le")

    for name, payload, mime in (
        ("resume.docx", docx_buf.getvalue(), "application/vnd.openxmlformats-officedocument.wordprocessingml.document"),
        ("resume.doc", doc_bytes, "application/msword"),
    ):
        res = client.post("/api/profile/extract-resume", files={"file": (name, payload, mime)})
        assert res.status_code == 200, res.text
        assert res.json()["basic_details"]["first_name"] == "Aarav"

    assert list(container.settings.tmp_dir.iterdir()) == []


def test_extract_resume_rejects_unsupported_types(env):
    client, _, _ = env
    res_txt = client.post("/api/profile/extract-resume", files={"file": ("resume.txt", b"hello", "text/plain")})
    assert res_txt.status_code == 415
    assert res_txt.json()["error"]["code"] == "UNSUPPORTED_FILE_TYPE"

    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w") as archive:
        archive.writestr("readme.txt", "not a docx")
    res_zip = client.post("/api/profile/extract-resume", files={"file": ("resumes.zip", zip_buf.getvalue(), "application/zip")})
    assert res_zip.status_code == 415
    assert res_zip.json()["error"]["code"] == "UNSUPPORTED_FILE_TYPE"


def test_extract_resume_accepts_image_resumes(tmp_path):
    from PIL import Image

    spy = SpyOcrStrategy()
    parser = DocumentParser([spy])
    llm = StubLLM(reply=json.dumps(SAMPLE_LLM_JSON))
    settings = Settings(data_dir=tmp_path, llm_load_on_startup=False)
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    registry = DocumentRegistry(settings.documents_dir)
    vector_store = StubVectorStore()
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
        profile_extractor=ProfileExtractionService(parser, llm, settings),
    )

    with TestClient(create_app(container=container)) as client:
        for ext, fmt, mime in (
            ("png", "PNG", "image/png"),
            ("jpg", "JPEG", "image/jpeg"),
            ("webp", "WEBP", "image/webp"),
            ("bmp", "BMP", "image/bmp"),
        ):
            img_buf = io.BytesIO()
            Image.new("RGB", (200, 200), "white").save(img_buf, format=fmt)
            res = client.post(
                "/api/profile/extract-resume",
                files={"file": (f"scan.{ext}", img_buf.getvalue(), mime)},
            )
            assert res.status_code == 200, res.text
            assert res.json()["basic_details"]["first_name"] == "Aarav"
            assert res.json()["profile_image"] is None

    assert spy.calls == 4
    assert list(container.settings.tmp_dir.iterdir()) == []


def test_hybrid_pdf_with_low_text_page_falls_back_to_ocr(tmp_path):
    # Page 1 has text, page 2 is blank/image-only -> low_text_pages=[2] must trigger OCR.
    hybrid_pdf = make_text_pdf([RESUME_PAGES[0], []])
    text, spy = _read_with(tmp_path, hybrid_pdf)
    assert spy.calls == 1
    assert text.startswith("OCR CHAIN TEXT")


def test_docx_pure_python_fallback_without_office_converter(tmp_path):
    docx_buf = io.BytesIO()
    with zipfile.ZipFile(docx_buf, "w") as archive:
        archive.writestr(
            "word/document.xml",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
            "<w:body><w:p><w:r><w:t>AARAV MEHTA</w:t></w:r></w:p>"
            "<w:p><w:r><w:t>Senior Software Engineer at Nimbus Commerce</w:t></w:r></w:p></w:body>"
            "</w:document>",
        )
        archive.writestr(
            "word/_rels/document.xml.rels",
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            'Target="https://linkedin.com/in/aarav-mehta" TargetMode="External"/>'
            "</Relationships>",
        )

    class BrokenOffice:
        def available_backends(self):
            return []

        def to_pdf(self, src, dst, password=None):
            from app.errors import LegalBotError

            raise LegalBotError("No Office backend installed.")

    settings = Settings(data_dir=tmp_path, llm_load_on_startup=False)
    settings.tmp_dir.mkdir(parents=True, exist_ok=True)
    llm = StubLLM(reply=json.dumps(SAMPLE_LLM_JSON))
    parser = DocumentParser([PyPdfTextStrategy()], office_converter=BrokenOffice())
    service = ProfileExtractionService(parser, llm, settings)

    docx_path = tmp_path / "resume.docx"
    docx_path.write_bytes(docx_buf.getvalue())

    import asyncio

    result = asyncio.run(service.extract_from_file(docx_path))
    assert result.basic_details.first_name == "Aarav"
    prompt_content = llm.calls[-1][1].content
    assert "AARAV MEHTA" in prompt_content
    assert "https://linkedin.com/in/aarav-mehta" in prompt_content


def test_pdf_hyperlink_annotations_extracted(tmp_path):
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import ArrayObject, DictionaryObject, NameObject, NumberObject, TextStringObject
    from app.services.profile_extractor import extract_pdf_hyperlinks

    lines_without_url = [l.replace("https://linkedin.com/in/aarav-mehta", "LinkedIn") for l in RESUME_PAGES[0]]
    reader = PdfReader(io.BytesIO(make_text_pdf([lines_without_url])))
    writer = PdfWriter()
    writer.add_page(reader.pages[0])
    annot = DictionaryObject(
        {
            NameObject("/Type"): NameObject("/Annot"),
            NameObject("/Subtype"): NameObject("/Link"),
            NameObject("/Rect"): ArrayObject([NumberObject(10), NumberObject(700), NumberObject(100), NumberObject(720)]),
            NameObject("/A"): DictionaryObject(
                {
                    NameObject("/S"): NameObject("/URI"),
                    NameObject("/URI"): TextStringObject("https://www.linkedin.com/in/aarav-mehta?utm_source=share"),
                }
            ),
        }
    )
    writer.pages[0][NameObject("/Annots")] = ArrayObject([annot])
    pdf_path = tmp_path / "links.pdf"
    with pdf_path.open("wb") as out:
        writer.write(out)

    assert extract_pdf_hyperlinks(pdf_path) == ["https://www.linkedin.com/in/aarav-mehta?utm_source=share"]

    settings = Settings(data_dir=tmp_path, llm_load_on_startup=False)
    llm = StubLLM(reply=json.dumps(SAMPLE_LLM_JSON))
    service = ProfileExtractionService(DocumentParser([PyPdfTextStrategy()]), llm, settings)
    import asyncio

    asyncio.run(service.extract_from_file(pdf_path))
    assert "https://www.linkedin.com/in/aarav-mehta" in llm.calls[-1][1].content
    assert "utm_source" not in llm.calls[-1][1].content


def test_profile_image_extraction_and_filtering(tmp_path, monkeypatch):
    from PIL import Image
    from app.services import profile_image_extractor as pie

    # A DOCX with only a tiny icon and a flat-color square should return None.
    docx_plain = tmp_path / "no_face.docx"
    icon_buf = io.BytesIO()
    Image.new("RGB", (16, 16), "blue").save(icon_buf, format="PNG")
    flat_buf = io.BytesIO()
    Image.new("RGB", (200, 200), "white").save(flat_buf, format="PNG")
    with zipfile.ZipFile(docx_plain, "w") as archive:
        archive.writestr("word/document.xml", "<w:document/>")
        archive.writestr("word/media/icon.png", icon_buf.getvalue())
        archive.writestr("word/media/flat.png", flat_buf.getvalue())
    assert pie.extract_profile_image(docx_plain, "word") is None

    # A DOCX with a non-flat portrait candidate returns a valid JPEG data URL when a face is detected.
    portrait_buf = io.BytesIO()
    portrait = Image.new("RGB", (180, 220), (220, 200, 190))
    for x in range(40, 140):
        for y in range(40, 160):
            portrait.putpixel((x, y), ((x * 3) % 255, (y * 2) % 255, 140))
    portrait.save(portrait_buf, format="PNG")
    docx_photo = tmp_path / "with_face.docx"
    with zipfile.ZipFile(docx_photo, "w") as archive:
        archive.writestr("word/document.xml", "<w:document/>")
        archive.writestr("word/media/photo.png", portrait_buf.getvalue())

    monkeypatch.setattr(pie, "_detect_faces", lambda img, strict=False: [(40, 40, 100, 100)])
    data_url = pie.extract_profile_image(docx_photo, "word")
    assert data_url is not None and data_url.startswith("data:image/jpeg;base64,")


def test_extract_resume_empty_and_oversized_file(tmp_path):
    container = build_test_container(tmp_path, max_resume_upload_mb=1)
    with TestClient(create_app(container=container)) as client:
        res_empty = client.post(
            "/api/profile/extract-resume",
            files={"file": ("empty.pdf", b"", "application/pdf")},
        )
        assert res_empty.status_code == 422
        assert res_empty.json()["error"]["code"] == "DOCUMENT_UNREADABLE"

        oversized = b"%PDF-1.4\n" + b"0" * (1024 * 1024 + 1024)
        res_big = client.post(
            "/api/profile/extract-resume",
            files={"file": ("huge.pdf", oversized, "application/pdf")},
        )
        assert res_big.status_code == 413
        assert res_big.json()["error"]["code"] == "FILE_TOO_LARGE"
        assert list(container.settings.tmp_dir.iterdir()) == []


def test_social_link_platform_follows_url_domain():
    data = BONCProfileExtraction.model_validate(
        {
            "networking": {
                "social_links": [
                    {"platform": "LinkedIn", "url": "https://github.com/rohank-example"},
                    {"platform": None, "url": "www.linkedin.com/in/someone"},
                    {"platform": "Other", "url": "https://x.com/someone"},
                    {"platform": "Website", "url": "https://dribbble.com/someone"},
                    {"platform": "LinkedIn", "url": "https://notlinkedin.com.example.org/me"},
                ]
            }
        }
    )
    assert [s.platform for s in data.networking.social_links] == [
        "GitHub",
        "LinkedIn",
        "Twitter",
        "Website",
        "LinkedIn",
    ]


class SpyOcrStrategy:
    """Stands in for the shared OCR chain (Marker etc.) and records whether it was used."""

    name = "spy_ocr"

    def __init__(self) -> None:
        self.calls = 0

    def is_available(self) -> bool:
        return True

    def extract(self, pdf_path):
        self.calls += 1
        return [ParsedPage(1, "OCR CHAIN TEXT " + "Experienced engineer building payment systems. " * 20)]


def _read_with(tmp_path, pdf_bytes: bytes, *, prefer_text_layer: bool = True) -> tuple[str, SpyOcrStrategy]:
    settings = Settings(data_dir=tmp_path, llm_load_on_startup=False, profile_prefer_text_layer=prefer_text_layer)
    spy = SpyOcrStrategy()
    parser = DocumentParser([spy])
    service = ProfileExtractionService(parser, StubLLM(), settings)
    src = tmp_path / "resume.pdf"
    src.write_bytes(pdf_bytes)
    work = tmp_path / "work"
    work.mkdir(exist_ok=True)
    return service._read_resume_text(parser.prepare(src, work, None)), spy


def test_digital_resume_uses_text_layer_with_line_breaks(tmp_path):
    text, spy = _read_with(tmp_path, make_text_pdf(RESUME_PAGES))
    assert spy.calls == 0
    lines = text.splitlines()
    # The name heading survives as its own line (Marker tends to drop it on resumes).
    assert "AARAV MEHTA" in lines
    assert "Senior Software Engineer | Gurgaon, India" in lines


def test_low_text_resume_falls_back_to_shared_ocr_chain(tmp_path):
    # Like a scanned resume: almost no embedded text, so the text layer fails the quality gate.
    text, spy = _read_with(tmp_path, make_text_pdf([["Scan"]]))
    assert spy.calls == 1
    assert text.startswith("OCR CHAIN TEXT")


def test_text_layer_preference_can_be_disabled(tmp_path):
    text, spy = _read_with(tmp_path, make_text_pdf(RESUME_PAGES), prefer_text_layer=False)
    assert spy.calls == 1
    assert text.startswith("OCR CHAIN TEXT")


def test_extract_resume_encrypted_and_blank_pdf(env):
    client, _, resume_pdf = env
    locked = encrypt_pdf(resume_pdf, "secret")
    res_locked = client.post(
        "/api/profile/extract-resume",
        files={"file": ("locked.pdf", locked, "application/pdf")},
    )
    assert res_locked.status_code == 422
    assert res_locked.json()["error"]["code"] == "PASSWORD_REQUIRED"

    blank = make_text_pdf([[]])
    res_blank = client.post(
        "/api/profile/extract-resume",
        files={"file": ("blank.pdf", blank, "application/pdf")},
    )
    assert res_blank.status_code == 422
    assert res_blank.json()["error"]["code"] == "DOCUMENT_UNREADABLE"


def test_extract_resume_llm_unavailable_and_malformed_json(tmp_path):
    resume_pdf = make_text_pdf(RESUME_PAGES)

    c_unavailable = build_test_container(tmp_path / "u", llm=UnavailableLLM())
    with TestClient(create_app(container=c_unavailable)) as client:
        res = client.post(
            "/api/profile/extract-resume",
            files={"file": ("resume.pdf", resume_pdf, "application/pdf")},
        )
        assert res.status_code == 503
        assert res.json()["error"]["code"] == "MODEL_UNAVAILABLE"

    c_bad_json = build_test_container(tmp_path / "b", llm=StubLLM(reply="Not valid JSON output."))
    with TestClient(create_app(container=c_bad_json)) as client:
        res = client.post(
            "/api/profile/extract-resume",
            files={"file": ("resume.pdf", resume_pdf, "application/pdf")},
        )
        assert res.status_code == 500
        assert res.json()["error"]["code"] == "GENERATION_FAILED"


def test_profile_html_served_and_linked(env):
    client, _, _ = env
    res_profile = client.get("/profile.html")
    assert res_profile.status_code == 200
    assert "/api/profile/extract-resume" in res_profile.text
    assert 'data-tab="work"' in res_profile.text and "Work &amp; Details" in res_profile.text
    assert 'data-tab="password"' in res_profile.text
    assert "Astra AI filling instructions" in res_profile.text

    res_index = client.get("/")
    assert res_index.status_code == 200
    assert 'href="profile.html"' in res_index.text

    # On the server the pages live under a path (/svm/...): links stay relative, and auth.js
    # rewrites "/api/..." calls relative to the page and adds the sign-in token.
    auth_js = client.get("/auth.js")
    assert auth_js.status_code == 200 and "svm_auth_token" in auth_js.text
    for page in ("/", "/profile.html", "/demo.html"):
        html = client.get(page).text
        assert '<script src="auth.js"></script>' in html, page
        assert not re.search(r'(?:href|src)="/(?!/)', html), f"{page} has a root-absolute link"


class ShortOcrStrategy(SpyOcrStrategy):
    """OCR that finds nothing beyond what the text layer already has."""

    def extract(self, pdf_path):
        self.calls += 1
        return [ParsedPage(1, "References available on request")]


def test_short_closing_page_keeps_text_layer(tmp_path):
    # Page 2 is just a short closing line: OCR finds no extra text, so the exact text layer wins.
    settings = Settings(data_dir=tmp_path, llm_load_on_startup=False)
    spy = ShortOcrStrategy()
    parser = DocumentParser([spy])
    service = ProfileExtractionService(parser, StubLLM(), settings)
    src = tmp_path / "resume.pdf"
    src.write_bytes(make_text_pdf([RESUME_PAGES[0], ["References available on request"]]))
    work = tmp_path / "work"
    work.mkdir()
    text = service._read_resume_text(parser.prepare(src, work, None))
    assert spy.calls == 1
    assert "OCR CHAIN TEXT" not in text
    assert text.splitlines()[0] == RESUME_PAGES[0][0]
    assert "References available on request" in text


def test_new_profile_fields_are_normalised():
    from app.profile_schemas import BONCProfileExtraction

    p = BONCProfileExtraction.model_validate({
        "education_and_experience": {
            "experience": [{"company_name": "Acme", "key_outcomes": ["Cut costs 30%", "- Led 5 people", ""]}],
            "skills": ["Python", "SQL", "python", "Django", "AWS", "Docker", "Kubernetes",
                       {"name": "Six Sigma", "proficiency": 9, "years": 12}, {"name": "Rust", "proficiency": 42}],
            "tools": "Jira, Git,  jira",
            "industry_clusters": ["technology & software", "Not a cluster", "Healthcare & Pharma",
                                  "Consumer & Retail", "Energy & Utilities"],
            "languages": ["English", {"language": "Hindi", "proficiency": "mother tongue"}, {"language": "english"}],
            "certifications": [{"name": "PMP", "expiry_date": "No expiry"}, "AWS SAA", {"issuer": "nameless"}],
        },
        "career_preferences": {"work_mode": "Remote", "work_modes": ["hybrid", "remote", "space"],
                               "target_roles": ["COO"], "open_to_relocation": "yes"},
    })
    ee = p.education_and_experience
    assert ee.experience[0].key_outcomes == "• Cut costs 30%\n• Led 5 people"
    assert [s.name for s in ee.skills.primary] == ["Python", "SQL", "Django", "AWS", "Docker"]
    assert [s.name for s in ee.skills.secondary] == ["Kubernetes", "Six Sigma", "Rust"]
    assert (ee.skills.secondary[1].proficiency, ee.skills.secondary[1].years) == (9, 12.0)
    assert ee.skills.secondary[2].proficiency is None  # outside 1-10
    assert ee.tools == ["Jira", "Git"]
    assert ee.industry_clusters == ["Technology & Software", "Healthcare & Pharma", "Consumer & Retail"]  # max 3
    assert [(lang.language, lang.proficiency) for lang in ee.languages] == [("English", None), ("Hindi", "Native / Bilingual")]
    assert [(c.name, c.does_not_expire) for c in ee.certifications] == [("PMP", True), ("AWS SAA", False)]
    c = p.career_preferences
    assert (c.work_mode, c.work_modes) == ("Hybrid", ["Hybrid", "Remote"])  # the list order decides
    single = BONCProfileExtraction.model_validate({"career_preferences": {"work_mode": "On-site"}}).career_preferences
    assert (single.work_mode, single.work_modes) == ("On-Site", ["On-Site"])
    assert c.open_to_relocation is False  # only a real boolean counts


def test_repetition_loop_is_cut_short():
    from app.services.profile_extractor import _is_looping

    looping = '{"education_and_experience": {"skills": [\n' + '"Postman",\n"Git",\n' * 10
    assert _is_looping(looping)
    entries = "".join(
        f'{{\n"company_name": "Co {i}",\n"to_date": null,\n"currently_working_here": false,\n"description": null\n}},\n'
        for i in range(12)
    )
    assert not _is_looping('{"experience": [\n' + entries)
    # A list item repeating is caught after a few lines, not dozens.
    assert _is_looping('"tools": [\n"ASP.NET Core",\n' + '"Entity Framework Core",\n' * 4)
    # Naming a skill in both skills and tools is normal.
    assert not _is_looping('"skills": [\n"SQL Server",\n"Git"\n],\n"tools": [\n"SQL Server",\n"Git"\n]')


def test_ollama_native_chat_sends_context_penalty_and_json_mode(monkeypatch):
    # The OpenAI-compatible /v1 endpoint ignores "options": the native API must be used so
    # num_ctx and repeat_penalty actually apply.
    import asyncio
    from pathlib import Path

    import httpx

    from app.services import llm_generator as lg

    seen: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        lines = [{"message": {"content": '{"a"'}, "done": False}, {"message": {"content": ": 1}"}, "done": True}]
        return httpx.Response(200, content="\n".join(json.dumps(x) for x in lines).encode())

    real_client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    llm = lg.LLMGenerator(Path("unused"), provider="ollama", context_window=8192)
    llm._active_provider = "ollama"
    opts = lg.GenerationOptions(max_new_tokens=100, temperature=0.0, top_p=1.0, repetition_penalty=1.05, json_mode=True)

    async def collect() -> str:
        return "".join([p async for p in llm._stream_ollama([lg.ChatMessage("user", "hi")], opts)])

    assert asyncio.run(collect()) == '{"a": 1}'
    assert seen["path"] == "/api/chat"
    body = seen["body"]
    assert body["format"] == "json" and body["stream"] is True
    assert body["think"] is False  # no hidden reasoning tokens before the answer
    assert body["options"] == {"num_ctx": 8192, "num_predict": 100, "temperature": 0.0, "top_p": 1.0, "repeat_penalty": 1.05}
    assert body["keep_alive"] == "30m"

    # A thread count goes into every call (warm-up included): a different value reloads the model.
    llm.ollama_num_thread = 6
    asyncio.run(collect())
    assert seen["body"]["options"]["num_thread"] == 6
    assert llm._ollama_load_options() == {"num_ctx": 8192, "num_thread": 6}


def test_ollama_thread_count_comes_from_settings(monkeypatch):
    from pathlib import Path

    from app.config import Settings
    from app.services import llm_generator as lg

    monkeypatch.setenv("LEGAL_OLLAMA_NUM_THREAD", "6")
    assert lg.LLMGenerator.from_settings(Settings(_env_file=None)).ollama_num_thread == 6
    assert lg.LLMGenerator(Path("unused"))._ollama_load_options() == {"num_ctx": 8192}  # 0 = Ollama's choice


def test_ollama_keep_alive_is_configurable():
    # The server keeps the model loaded (-1): an unload costs the next upload a reload plus
    # re-reading the fixed prompt. Ollama wants a negative *number* for "forever", not the string "-1".
    from pathlib import Path

    from app.config import Settings
    from app.services import llm_generator as lg

    assert lg.LLMGenerator(Path("unused"), ollama_keep_alive="-1").ollama_keep_alive == -1
    assert lg.LLMGenerator(Path("unused"), ollama_keep_alive="2h").ollama_keep_alive == "2h"
    assert lg.LLMGenerator(Path("unused"), ollama_keep_alive=" ").ollama_keep_alive == "30m"
    settings = Settings(ollama_keep_alive="-1", _env_file=None)
    assert lg.LLMGenerator.from_settings(settings).ollama_keep_alive == -1


def _sse_events(text: str) -> list[tuple[str, dict]]:
    out = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        out.append((lines["event"], json.loads(lines["data"])))
    return out


def test_extract_resume_stream_sends_partials_then_the_same_result(tmp_path, monkeypatch):
    from app.services import profile_extractor

    monkeypatch.setattr(profile_extractor, "_PARTIAL_INTERVAL_S", 0.0)
    resume_pdf = make_text_pdf(RESUME_PAGES)
    # The model writes the JSON on one line (no line breaks at all); partials are cut after
    # finished values, so the form still fills in while it writes.
    compact = json.dumps(SAMPLE_LLM_JSON, separators=(",", ":"))
    container = build_test_container(tmp_path, llm=StubLLM(reply=compact))
    client = TestClient(create_app(container=container)).__enter__()
    files = {"file": ("aarav_resume.pdf", resume_pdf, "application/pdf")}
    res = client.post("/api/profile/extract-resume?layout=canonical&stream=true", files=files)
    assert res.status_code == 200 and res.headers["content-type"].startswith("text/event-stream")
    events = _sse_events(res.text)
    kinds = [k for k, _ in events]
    assert kinds[:2] == ["stage", "stage"] and [d["stage"] for _, d in events[:2]] == ["reading", "extracting"]
    assert kinds[-1] == "result" and "partial" in kinds
    partials = [d for k, d in events if k == "partial"]
    # Partials grow as the model writes: the name shows up long before the work history.
    named = next(p for p in partials if p["basic_details"]["first_name"] == "Aarav")
    assert named["education_and_experience"]["experience"] == []
    assert all("profile_image" not in p for p in partials)
    final = events[-1][1]
    assert final == client.post("/api/profile/extract-resume?layout=canonical", files=files).json()
    assert list(container.settings.tmp_dir.iterdir()) == []


def test_extract_resume_auto_warms_when_model_is_cold(tmp_path):
    class ColdLLM(StubLLM):
        status = {"state": "not_loaded", "error": None, "model_path": "stub"}

        async def ensure_ready(self) -> None:
            self.status = {"state": "ready", "error": None, "model_path": "stub"}

    resume_pdf = make_text_pdf(RESUME_PAGES)
    container = build_test_container(tmp_path, llm=ColdLLM(reply=json.dumps(SAMPLE_LLM_JSON, indent=2)))
    client = TestClient(create_app(container=container)).__enter__()
    res = client.post(
        "/api/profile/extract-resume?layout=canonical",
        files={"file": ("aarav_resume.pdf", resume_pdf, "application/pdf")},
        headers={"Accept": "text/event-stream"},
    )
    events = _sse_events(res.text)
    stages = [d["stage"] for k, d in events if k == "stage"]
    assert stages == ["warming", "reading", "extracting"]
    assert events[-1][0] == "result"


def test_extract_resume_skips_alternate_phone_equal_to_primary(tmp_path):
    container = build_test_container(tmp_path, llm=StubLLM(reply=json.dumps(SAMPLE_LLM_JSON, indent=2)))
    client = TestClient(create_app(container=container)).__enter__()
    files = {"file": ("aarav_resume.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")}

    def alternate(res) -> str | None:
        assert res.status_code == 200, res.text
        return res.json()["basic_details"]["alternate_phone_number"]

    same = {"primary_phone_number": "9876543210"}  # the resume has "+91 98765 43210"
    assert alternate(client.post("/api/profile/extract-resume", files=files, data=same)) is None
    assert alternate(client.post("/api/profile/extract-resume", files=files)) == "+91 98765 43210"
    other = {"primary_phone_number": "+91 91234 56789"}
    assert alternate(client.post("/api/profile/extract-resume", files=files, data=other)) == "+91 98765 43210"

    res = client.post("/api/profile/extract-resume?stream=true", files=files, data=same)
    events = _sse_events(res.text)
    assert events[-1][0] == "result"
    assert all(d["basic_details"]["alternate_phone_number"] is None for k, d in events if k in {"partial", "result"})


def test_extract_resume_stream_reports_errors_as_events(tmp_path):
    container = build_test_container(tmp_path, llm=UnavailableLLM(reply="{}"))
    with TestClient(create_app(container=container)) as client:
        res = client.post("/api/profile/extract-resume?stream=true", files={"file": ("r.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")})
    events = _sse_events(res.text)
    assert events[-1][0] == "error" and events[-1][1]["status"] == 503
    # Upload problems are still plain HTTP errors, before any stream starts.
    with TestClient(create_app(container=build_test_container(tmp_path))) as client:
        empty = client.post("/api/profile/extract-resume?stream=true", files={"file": ("r.pdf", b"", "application/pdf")})
    assert empty.status_code == 422


def test_output_schema_matches_the_prompt_template_key_for_key():
    # The schema constrains what the model writes; the template shows it. They must agree,
    # or the model is shown one shape and forced into another.
    from app.services.profile_extractor import PROFILE_OUTPUT_SCHEMA, build_profile_prompt

    prompt = build_profile_prompt("")
    start = prompt.index("\n{") + 1
    template = json.loads(prompt[start: prompt.index("\n", start)])  # shown on one line

    def shape(node):
        if isinstance(node, dict) and node.get("type") == "object":
            return {k: shape(v) for k, v in node["properties"].items()}
        if isinstance(node, dict) and node.get("type") == "array":
            item = shape(node["items"])
            return [item] if isinstance(item, dict) else []
        return None

    def template_shape(node):
        if isinstance(node, dict):
            return {k: template_shape(v) for k, v in node.items()}
        if isinstance(node, list):
            return [template_shape(node[0])] if node and isinstance(node[0], dict) else []
        return None

    assert shape(PROFILE_OUTPUT_SCHEMA) == template_shape(template)
    assert list(shape(PROFILE_OUTPUT_SCHEMA)) == list(template)  # same order: the model writes in order


def test_date_ranges_in_one_field_are_split_and_repeated_roles_dropped():
    from app.profile_schemas import EducationAndExperience

    role = {"company_name": "Acme", "designation": "Engineer", "from_date": "Oct 2013 - May 2016"}
    ee = EducationAndExperience.model_validate({
        "experience": [role, dict(role), {"company_name": "Beta", "from_date": "Jan 2021 – Present"},
                       {"company_name": "Gamma", "from_date": "Oct 2022-May 2024"}],
        "education": [{"institute_name": "BITS", "to_date": "2005 - 2009"}],
    })
    assert [(e.company_name, e.from_date, e.to_date, e.currently_working_here) for e in ee.experience] == [
        ("Acme", "Oct 2013", "May 2016", False),
        ("Beta", "Jan 2021", None, True),
        ("Gamma", "Oct 2022", "May 2024", False),
    ]
    assert (ee.education[0].from_date, ee.education[0].to_date) == ("2005", "2009")
    # ISO dates are single dates, not ranges.
    ee = EducationAndExperience.model_validate({"experience": [{"company_name": "Acme", "from_date": "2024-05-01"}]})
    assert (ee.experience[0].from_date, ee.experience[0].to_date) == ("2024-05-01", None)


def test_ocr_slips_and_placeholder_values_are_cleaned():
    from app.profile_schemas import BasicDetails, EducationAndExperience

    assert BasicDetails.model_validate({"alternate_phone_number": "+1 555-o114"}).alternate_phone_number == "+1 555-0114"
    assert BasicDetails.model_validate({"alternate_phone_number": "98O0012345"}).alternate_phone_number == "9800012345"
    # Only phone-shaped values are rewritten.
    assert BasicDetails.model_validate({"alternate_phone_number": "call office"}).alternate_phone_number == "call office"
    ee = EducationAndExperience.model_validate({
        "education": [{"institute_name": "IIT Delhi", "from_date": "2 0 1 1", "to_date": "2 0 1 4"},
                      {"institute_name": "Unknown", "to_date": "2016"}],
        "experience": [{"company_name": "Acme", "location": "N/A"}],
    })
    # The placeholder-only entry is empty once "Unknown" is cleared, so it is dropped.
    assert [(e.institute_name, e.from_date, e.to_date) for e in ee.education] == [("IIT Delhi", "2011", "2014")]
    assert ee.experience[0].location is None


def test_contact_lines_recovered_from_ocr_when_text_layer_has_none():
    from app.services.profile_extractor import _contact_lines, _has_contact

    assert not _has_contact("Arjun Verma\n.NET Developer\n07/2026 - Present, Noida\n2019 - 2021")
    assert _has_contact("call 9000011111") and _has_contact("a.b@gmail.com")
    ocr = "Arjun Verma\n\narchitecture.\n\n\\$ arjunverma01011990@example.com\n\n9000011111\n\n• Noida, Noida, India\n\n## WORK EXPERIENCE\n"
    assert _contact_lines(ocr) == ["arjunverma01011990@example.com", "9000011111", "Noida, Noida, India"]


def test_job_profile_fields_and_sync():
    from app.profile_schemas import BONCProfileExtraction

    p = BONCProfileExtraction.model_validate({
        "basic_details": {"primary_address": {"country": "India", "state": "Karnataka", "city": "Bengaluru"}},
        "networking": {"social_links": [{"platform": "LinkedIn", "url": "https://linkedin.com/in/maya-rao"}]},
        "education_and_experience": {
            "experience": [{
                "company_name": "Acme Pvt Ltd",
                "designation": "Senior Analyst",
                "currently_working_here": True,
                "key_outcomes": ["• Reduced turnaround time by 35% across 3 dark stores."],
            }],
            "skills": ["SQL", "Python", "Tableau", "Excel", "Forecasting", "Looker"],
            "tools": [f"Tool{i}" for i in range(25)],
            "industry_clusters": ["Media, Entertainment & Gaming", "Telecom & Media", "Technology & Software", "Energy & Utilities"],
        },
        "job_profile": {
            "target_roles": ["R1", "R2", "R3", "R4", "R5", "R6"],
            "work_modes": ["Remote", "Onsite"],
            "current_salary_amount": 18,
            "current_salary_unit": "lpa",
            "notice_period_value": 30,
            "notice_period_unit": "days",
            "open_to_work": True,
        },
    })
    jp = p.job_profile
    assert [s.name for s in jp.skills.primary] == ["SQL", "Python", "Tableau", "Excel", "Forecasting"]
    assert [s.name for s in jp.skills.secondary] == ["Looker"]
    assert len(jp.tools) == 20
    assert jp.industry_clusters == ["Media, Entertainment & Gaming", "Telecom", "Technology & Software"]
    assert jp.target_roles == ["R1", "R2", "R3", "R4", "R5"]
    assert jp.work_modes == ["Remote", "On-Site"]
    assert (jp.current_company, jp.current_designation) == ("Acme Pvt Ltd", "Senior Analyst")
    assert (jp.current_salary_amount, jp.current_salary_unit) == (18.0, "LPA")
    assert (jp.notice_period_value, jp.notice_period_unit) == (30, "Days")
    assert (jp.country, jp.state, jp.city) == ("India", "Karnataka", "Bengaluru")
    assert jp.linkedin_url == "https://linkedin.com/in/maya-rao"
    assert jp.key_outcomes == ["At Acme Pvt Ltd (Senior Analyst): Reduced turnaround time by 35% across 3 dark stores."]
    assert jp.open_to_work is True
    assert p.career_preferences.work_modes == ["Remote", "On-Site"]

    # Certification issue_date written as a course date range keeps the completion date.
    cert = BONCProfileExtraction.model_validate({
        "education_and_experience": {
            "certifications": [{"name": ".Net Full Stack Development", "issue_date": "January 2024 - March 2024"}]
        }
    }).job_profile.certifications[0]
    assert cert.issue_date == "March 2024"


def test_a_broken_photo_detector_never_fails_the_profile(tmp_path, monkeypatch):
    """Seen on the server: a broken OpenCV install (`module 'cv2' has no attribute
    'CascadeClassifier'`) failed the whole autofill at the very end. The photo is optional."""
    import sys
    import types

    from fastapi.testclient import TestClient

    import app.services.profile_extractor as pe
    import app.services.profile_image_extractor as pie
    from app.main import create_app

    # 1. The detector itself: a cv2 without CascadeClassifier means "no photo", not an exception.
    broken_cv2 = types.ModuleType("cv2")
    broken_cv2.data = types.SimpleNamespace(haarcascades="/nowhere/")
    monkeypatch.setitem(sys.modules, "cv2", broken_cv2)
    pie._load_cascades.cache_clear()
    try:
        assert pie._load_cascades() is None
    finally:
        pie._load_cascades.cache_clear()

    # 2. Anything else the photo step raises: the profile still comes back, without a photo.
    def explode(*args, **kwargs):
        raise AttributeError("module 'cv2' has no attribute 'CascadeClassifier'")

    monkeypatch.setattr(pe, "extract_profile_image", explode)
    container = build_test_container(tmp_path, llm=StubLLM(reply=json.dumps(SAMPLE_LLM_JSON, indent=2)))
    with TestClient(create_app(container=container)) as client:
        pdf = make_text_pdf(RESUME_PAGES)
        res = client.post("/api/profile/extract-resume?layout=canonical", files={"file": ("cv.pdf", pdf, "application/pdf")})
        assert res.status_code == 200, res.text
        assert res.json()["basic_details"]["first_name"] == "Aarav" and res.json()["profile_image"] is None

        streamed = client.post("/api/profile/extract-resume?layout=canonical&stream=true",
                               files={"file": ("cv.pdf", pdf, "application/pdf")}).text
        assert "event: result" in streamed and "event: error" not in streamed


def test_warm_up_deduplicates_concurrent_calls_for_ollama(tmp_path):
    import asyncio

    class OllamaStubLLM(StubLLM):
        status = {"state": "ready", "error": None, "provider": "ollama", "model_path": "stub"}

        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.warm_calls = 0

        async def warm_up(self) -> None:
            self.warm_calls += 1

        async def stream(self, messages, options=None):
            await asyncio.sleep(0.05)
            async for piece in super().stream(messages, options):
                yield piece

    llm = OllamaStubLLM(reply="{}")
    settings = Settings(data_dir=tmp_path, llm_load_on_startup=False)
    service = ProfileExtractionService(DocumentParser([PyPdfTextStrategy()]), llm, settings)

    async def run_both():
        await asyncio.gather(service.warm_up(), service.warm_up())

    asyncio.run(run_both())
    assert llm.warm_calls == 0  # skipped redundant /api/generate when Ollama /api/chat warms prefix
    assert len(llm.calls) == 1  # concurrent callers share a single prefix warmup


def test_svm_internal_type_error_skips_duplicate_svm_enhanced(tmp_path):
    class FailingSvm:
        name = "svm"
        def is_available(self): return True
        def extract(self, pdf_path): raise TypeError("'NoneType' object is not iterable")

    class FailingSvmEnhanced:
        name = "svm_enhanced"
        calls = 0
        def is_available(self): return True
        def extract(self, pdf_path):
            self.calls += 1
            raise TypeError("'NoneType' object is not iterable")

    enh = FailingSvmEnhanced()
    parser = DocumentParser([FailingSvm(), enh, PyPdfTextStrategy()])
    pdf_path = tmp_path / "resume.pdf"
    pdf_path.write_bytes(make_text_pdf(RESUME_PAGES))
    parsed = parser.parse(parser.prepare(pdf_path, tmp_path))
    assert enh.calls == 0
    assert parsed.parser_used == "pypdf"


def test_only_the_two_latest_roles_are_written_and_older_ones_give_only_their_start():
    from datetime import date

    from app.services.profile_extractor import (
        EARLIER_JOB_STARTS_KEY,
        MAX_EXTRACTED_ROLES,
        PROFILE_OUTPUT_SCHEMA,
        split_earlier_job_starts,
    )
    from app.services.profile_grounding import _years_since

    ee = PROFILE_OUTPUT_SCHEMA["properties"]["education_and_experience"]
    # Experience stays right after education (a list stuck repeating later on cannot wipe it out).
    assert list(ee["properties"])[:2] == ["education", "experience"]
    assert list(ee["properties"])[-1] == EARLIER_JOB_STARTS_KEY  # last: a loop in it costs nothing else
    assert ee["properties"]["experience"]["maxItems"] == MAX_EXTRACTED_ROLES == 2

    reply = json.loads(json.dumps(SAMPLE_LLM_JSON))
    reply["education_and_experience"][EARLIER_JOB_STARTS_KEY] = ["Jun 2015", None, ""]
    payload, starts = split_earlier_job_starts(reply)
    assert starts == ["Jun 2015"] and EARLIER_JOB_STARTS_KEY not in payload["education_and_experience"]
    assert EARLIER_JOB_STARTS_KEY in reply["education_and_experience"]  # the reply itself is left alone
    assert split_earlier_job_starts({"education_and_experience": {}})[1] == []

    today = date(2026, 12, 7)
    assert _years_since("Jun 2015", "Worked since Jun 2015", today=today) == 11.6
    assert _years_since("Jun 2015", "no such year here", today=today) is None  # not in the resume: ignored
    assert _years_since("Jan 2030", "Jan 2030", today=today) is None  # in the future
    assert _years_since(None, "", today=today) is None


def test_total_experience_runs_from_the_oldest_role_not_just_the_roles_kept(tmp_path):
    from app.profile_schemas import ExperienceItem
    from app.services.profile_grounding import _career_years

    kept = [ExperienceItem(company_name="A", from_date="Apr 2021", to_date="Present")]
    text = "A Apr 2021 - Present. B Jan 2016 - Mar 2021. C Jul 2013 - Dec 2015. School 2009."
    since_2013 = _career_years(kept, ["Jan 2016", "Jul 2013"], text)
    assert since_2013 == _career_years(kept, ["Jul 2013"], text) > _career_years(kept, [], text)
    # Dates newer than the roles kept, missing from the resume, or unreadable are ignored.
    assert _career_years(kept, ["May 2023", "Mar 1999", "soon"], text) == _career_years(kept, [], text)
    # The kept role names a month, so a bare year is an education year, not an older job.
    assert _career_years(kept, ["2009", "2013 - 2015"], text) == _career_years(kept, [], text)
    years_only = [ExperienceItem(company_name="A", from_date="2021", to_date="Present")]
    assert _career_years(years_only, ["2013"], text) > _career_years(years_only, [], text)

    reply = json.loads(json.dumps(SAMPLE_LLM_JSON))
    reply["education_and_experience"]["earlier_job_start_dates"] = ["Jul 2013"]  # its year is in the resume
    container = build_test_container(tmp_path, llm=StubLLM(reply=json.dumps(reply, indent=2)))
    with TestClient(create_app(container=container)) as client:
        res = client.post(
            "/api/profile/extract-resume?layout=canonical",
            files={"file": ("aarav.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")},
        )
    assert res.status_code == 200, res.text
    body = res.json()
    assert "earlier_job_start_dates" not in body["education_and_experience"]
    # The one role kept starts Apr 2021; the career started in 2013, so the total runs from 2013.
    assert body["job_profile"]["total_experience_years"] >= 13


def test_older_jobs_are_read_from_the_resume_s_experience_section():
    # Smaller models skip the list of older start dates: the Experience section's own date
    # ranges give the career's start instead.
    from app.profile_schemas import ExperienceItem
    from app.services.profile_grounding import _career_years, _experience_section_starts

    two_columns = "\n".join([
        "## SUMMARY",
        "Data engineer since 2012.",
        "| EXPERIENCE | | SKILLS |",
        "| Lead Engineer — Acme | Dec 2022 - Present | • SQL |",
        "| Engineer — Beta | Jan 2020 - Oct | • Python |",
        "| Group | 2022 | CERTIFICATES |",          # a side-column heading: the jobs go on
        "| Data Analyst — Gamma Oct 2016 - Nov 2019 | PractitionerMay 2022 |",
        "Summer Intern — Delta Jun 2011 - Aug 2011",  # an internship is not experience
        "## EDUCATION",
        "BSc Computer Science, Sep 2008 - Jun 2011",  # education dates are not jobs
    ])
    assert _experience_section_starts(two_columns) == ["Dec 2022", "Jan 2020", "Oct 2016"]
    assert _experience_section_starts("## SKILLS\nSQL\n## EDUCATION\nSep 2008 - Jun 2011") == []  # no Experience heading

    kept = [
        ExperienceItem(company_name="Acme", from_date="Dec 2022", to_date="Present"),
        ExperienceItem(company_name="Beta", from_date="Jan 2020", to_date="Oct 2022"),
    ]
    from_2016 = _career_years(kept, [], two_columns)
    assert from_2016 > _career_years(kept, [], "") and from_2016 >= 9  # Oct 2016 until today

    # Only the kept job is listed and it ended long ago: it is not stretched until today.
    ended = [ExperienceItem(company_name="Acme", from_date="Aug 2022", to_date="Jun 2023")]
    assert _career_years(ended, [], "## EXPERIENCE\nEngineer — Acme Aug 2022 - Jun 2023") == 0.9
    # A student with internships only stays without experience.
    interns = [ExperienceItem(company_name="MSME", designation="Full Stack Development Intern",
                              from_date="Jan 2024", to_date="Feb 2024")]
    text = "## EXPERIENCE\nFull Stack Development Intern - MSME Jan 2024 - Feb 2024\nAI Intern - Infosys Oct 2025 - Dec 2025"
    assert _career_years(interns, [], text) is None


def test_a_one_line_reply_still_fills_in_live_and_loops_still_stop():
    from app.services.profile_extractor import _is_looping, _partial_profile

    compact = json.dumps(SAMPLE_LLM_JSON, separators=(",", ":"))
    cut = compact[: compact.index('"education_and_experience"') + 40]  # mid-way through the reply
    partial = _partial_profile(cut, "\n".join(line for page in RESUME_PAGES for line in page))
    assert partial is not None and partial[0].basic_details.first_name == "Aarav"
    # A comma inside a value is not the end of a value.
    assert _partial_profile('{"basic_details":{"first_name":"Aarav, Kumar', "") is None

    stuck = '{"education_and_experience":{"skills":["Python",' + '"Git","Postman",' * 4
    assert _is_looping(stuck)
    assert not _is_looping(compact)
    assert not _is_looping(json.dumps(SAMPLE_LLM_JSON, indent=2))


def test_the_alternate_phone_keeps_the_resume_s_own_formatting():
    from app.profile_schemas import BONCProfileExtraction
    from app.services.profile_grounding import _ground_phone_format

    profile = BONCProfileExtraction.model_validate({"basic_details": {"alternate_phone_number": "+15550136"}})
    _ground_phone_format(profile, "Jane Doe | +1 555-0136 | Riga 2019 - 2021")
    assert profile.basic_details.alternate_phone_number == "+1 555-0136"
    profile.basic_details.alternate_phone_number = "+15550199"  # not in the resume: left as written
    _ground_phone_format(profile, "Jane Doe | +1 555-0136")
    assert profile.basic_details.alternate_phone_number == "+15550199"


def test_dates_are_taken_out_of_company_names_and_courses_are_not_jobs():
    from app.profile_schemas import BONCProfileExtraction
    from app.services.profile_grounding import _clean_experience_entries

    profile = BONCProfileExtraction.model_validate({"education_and_experience": {
        "experience": [
            {"company_name": "Saulriets Quality Nov 2023 - Labs"},
            {"company_name": "Pavasaris Testing House Nov 2021 - Sep 2023"},
            {"company_name": "Foundations of Server Administration"},  # a course, named as a certificate
            {"company_name": "Studio 2020 Games"},  # a year in a real name stays
        ],
        "certifications": [{"name": "Network Basics", "issuer": "Foundations of Server Administration"}],
    }})
    _clean_experience_entries(profile)
    assert [e.company_name for e in profile.education_and_experience.experience] == [
        "Saulriets Quality Labs", "Pavasaris Testing House", "Studio 2020 Games",
    ]


def test_a_job_at_a_company_that_also_issued_a_certificate_stays():
    # Production resume: two internships, and certificates from the first employer.
    from app.profile_schemas import BONCProfileExtraction
    from app.services.profile_grounding import _clean_experience_entries

    text = (
        "Experience\n"
        "Data Science Intern – Jyesta Corporate Entity Dec 2025 – Feb 2026\n"
        "• Completed a Data Science internship.\n"
        "Data Analyst Intern – NXT Logic Software Solution Jan 2026 – Apr 2026\n"
        "Certifications\n"
        "Data Science Internship Certificate – Jyesta Corporate Entity 2026\n"
        "Tata Group – Cybersecurity Analyst – Forage\n"
    )
    profile = BONCProfileExtraction.model_validate({"education_and_experience": {
        "experience": [
            {"company_name": "Jyesta Corporate Entity", "designation": "Data Science Intern"},
            {"company_name": "NXT Logic Software Solution", "designation": "Data Analyst Intern"},
            {"company_name": "Forage", "designation": "Cybersecurity Analyst"},  # a job simulation
        ],
        "certifications": [
            {"name": "Data Science Internship Certificate", "issuer": "Jyesta Corporate Entity"},
            {"name": "Cybersecurity Analyst", "issuer": "Forage"},
        ],
    }})
    _clean_experience_entries(profile, text)
    assert [e.company_name for e in profile.education_and_experience.experience] == [
        "Jyesta Corporate Entity", "NXT Logic Software Solution",
    ]


def test_a_place_read_as_a_second_job_becomes_the_role_s_location():
    # Production resume: "LLM Intern, Ethara AI" / bullets / "01/2026 – 06/2026" / "Gurgaon, Haryana".
    from app.profile_schemas import BONCProfileExtraction
    from app.services.profile_grounding import _clean_experience_entries

    profile = BONCProfileExtraction.model_validate({"education_and_experience": {"experience": [
        {"company_name": "Ethara AI", "designation": "LLM Intern", "from_date": "01/2026"},
        {"company_name": "", "designation": "Gurgaon, Haryana", "from_date": "01/2026", "to_date": "06/2026"},
    ]}})
    _clean_experience_entries(profile, "")
    jobs = profile.education_and_experience.experience
    assert [(e.company_name, e.designation, e.location) for e in jobs] == [("Ethara AI", "LLM Intern", "Gurgaon, Haryana")]


def test_many_different_links_are_not_a_repetition_loop():
    # Production resume with 9 links: the reply was cut before experience, education and skills.
    from app.services.profile_extractor import _is_looping

    links = ",".join(f'{{"platform":"Website","url":"https://site{i}.example.app/"}}' for i in range(12))
    assert not _is_looping('{"networking":{"social_links":[' + links)
    same = ",".join('{"platform":"Website","url":"https://same.example.app/"}' for _ in range(12))
    assert _is_looping('{"networking":{"social_links":[' + same)


def test_a_role_s_dates_written_after_its_first_bullet_do_not_end_the_role():
    from app.profile_schemas import BONCProfileExtraction
    from app.services.profile_grounding import ground_profile

    text = (
        "Experience\n\nLLM Intern, Ethara AI\n"
        "•Developed Python-based backend workflows and automated data validation\n"
        "pipelines, improving data integrity and system reliability across production\nenvironments.\n\n"
        "01/2026 – 06/2026\nGurgaon, Haryana\n\n"
        "•Built and integrated high-availability REST APIs using FastAPI, managing structured\n"
        "JSON request/response payloads and database interactions.\n\n"
        "•Debugged API integration and pipeline workflow issues, implementing error-handling\n"
        "mechanisms and cloud observability tools\n\nTechnical Skills\n\nPython, SQL\n"
    )
    profile = BONCProfileExtraction.model_validate({"education_and_experience": {"experience": [
        {"company_name": "Ethara AI", "designation": "LLM Intern", "from_date": "01/2026", "to_date": "06/2026"},
    ]}})
    ground_profile(profile, text)
    job = profile.education_and_experience.experience[0]
    both = (job.description or "") + (job.key_outcomes or "")
    assert "FastAPI" in both and "observability" in both and "Developed Python-based" in both


def test_a_title_with_no_company_and_no_dates_is_no_job():
    # Production resumes: a student's wanted role and a headline were saved as jobs.
    from app.profile_schemas import BONCProfileExtraction
    from app.services.profile_grounding import _clean_experience_entries

    profile = BONCProfileExtraction.model_validate({"education_and_experience": {"experience": [
        {"company_name": "", "designation": "Head Organizer & Female Coordinator", "from_date": "2025"},
        {"company_name": "", "designation": "Frontend Developer", "from_date": "Present"},
        {"company_name": "Acme", "designation": "Developer"},  # a company: kept without dates
    ]}})
    _clean_experience_entries(profile, "")
    assert [e.designation for e in profile.education_and_experience.experience] == [
        "Head Organizer & Female Coordinator", "Developer",
    ]


def test_role_text_is_found_after_a_summary_line_that_starts_with_the_company():
    from app.profile_schemas import BONCProfileExtraction
    from app.services.profile_grounding import ground_profile

    text = (
        "Summary\nComputer science student, co-founder of\n"
        "AlphaFit, a gym business run day to day, and founder of Advicty, a web studio.\n\n"
        "Education\nKIET Group of Institutions, Ghaziabad Sep 2023 Expected 2027\n\n"
        "Experience\nAlphaFit Founder & Director Present\nGym business, Sapnawat, Hapur\n"
        "• Co-founded the gym and have run all daily operations solo: members, fee collection and expenses.\n"
        "• Set up an AI-assisted fee-tracking workflow that turns member chats into a daily dues sheet.\n"
        "Advicty Founder Present\nWeb & automation studio for local businesses\n"
        "• Speak with local business owners to find operational problems worth automating.\n\n"
        "Projects\nCYPHER Credit Card Fraud Detection Aug 2026\n"
    )
    profile = BONCProfileExtraction.model_validate({"education_and_experience": {"experience": [
        {"company_name": "AlphaFit", "designation": "Founder & Director"},
        {"company_name": "Advicty", "designation": "Founder"},
    ]}})
    ground_profile(profile, text)
    alpha, advicty = profile.education_and_experience.experience
    assert "fee-tracking" in (alpha.description or "") and "Co-founded" in (alpha.description or "")
    assert "operational problems" in (advicty.description or "")


def test_a_role_without_a_company_gets_its_text_by_its_title():
    from app.profile_schemas import BONCProfileExtraction
    from app.services.profile_grounding import ground_profile

    text = (
        "LEADERSHIP EXPERIENCE\nHead Organizer & Female Coordinator — College Events 2025–2026\n\n"
        "• Led a 5-member team to plan and execute events for 400–500 participants; managed budgets.\n"
        "CERTIFICATIONS\nPython for Data Science\n"
    )
    profile = BONCProfileExtraction.model_validate({"education_and_experience": {"experience": [
        {"company_name": "", "designation": "Head Organizer & Female Coordinator", "from_date": "2025"},
    ]}})
    ground_profile(profile, text)
    assert "5-member team" in (profile.education_and_experience.experience[0].description or "")


def test_job_simulations_and_courses_are_not_jobs():
    from app.profile_schemas import BONCProfileExtraction
    from app.services.profile_grounding import _clean_experience_entries

    profile = BONCProfileExtraction.model_validate({"education_and_experience": {"experience": [
        {"company_name": "Tata (Forage)", "designation": "GenAI Powered Data Analytics Job Simulation", "from_date": "Oct 2026"},
        {"company_name": "British Airways", "designation": "Data Science Job Simulation", "from_date": "Oct 2026"},
        {"company_name": "Boot.dev", "designation": "Backend Engineering curriculum"},
        {"company_name": "Forage", "designation": "Software Engineering Virtual Experience"},
        {"company_name": "Simulation Labs", "designation": "Developer", "from_date": "2024"},  # a real job
    ]}})
    _clean_experience_entries(profile, "")
    assert [e.company_name for e in profile.education_and_experience.experience] == ["Simulation Labs"]


def test_list_items_written_inside_one_string_are_split_back():
    # Production reply: '"Role-Based Access Control","Python\",\"Java\",\"RAG\",\"Pine\",\""]'.
    from app.services.profile_extractor import parse_profile_json

    raw = ('{"education_and_experience":{"skills":["JWT Authentication","Python\\",\\"Java\\",\\"RAG\\",'
           '\\"LangChain\\",\\""],"tools":["Git"]}}')
    ee = parse_profile_json(raw)["education_and_experience"]
    assert ee["skills"] == ["JWT Authentication", "Python", "Java", "RAG", "LangChain"]
    assert ee["tools"] == ["Git"]
    # The string can run on past the list's end: that part is dropped.
    raw = '{"education_and_experience":{"skills":["SQL","Selenium\\",\\"GraphQL\\"],\\"tools\\":[]"],"tools":[]}}'
    assert parse_profile_json(raw)["education_and_experience"]["skills"] == ["SQL", "Selenium", "GraphQL"]
