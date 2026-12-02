"""Tests for the SQL-schema-aware gateway, BONC MSSQL preset, sandbox runner, and direct DB writes."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.sql_gateway import coerce_sql_date, parse_mssql_csv, parse_sql_ddl
from tests.conftest import StubLLM, make_text_pdf
from tests.test_profile_extraction import RESUME_PAGES, SAMPLE_LLM_JSON, build_test_container


def test_date_coercion_handles_resume_formats():
    assert coerce_sql_date("2021") == "2021-01-01"
    assert coerce_sql_date("Oct 2022") == "2022-10-01"
    assert coerce_sql_date("September 2019") == "2019-09-01"
    assert coerce_sql_date("05/2020") == "2020-05-01"
    assert coerce_sql_date("2023-07-15") == "2023-07-15"
    assert coerce_sql_date("Present") is None


def test_bonc_preset_is_preloaded_and_maps_end_to_end(tmp_path):
    container = build_test_container(tmp_path, llm=StubLLM(reply=json.dumps(SAMPLE_LLM_JSON, indent=2)))
    with TestClient(create_app(container=container)) as client:
        schemas = client.get("/api/admin/sql-schemas").json()
        assert schemas["active_schema_id"] == "bonc_mssql"
        assert schemas["db_configured"] is False
        bonc = next(s for s in schemas["schemas"] if s["id"] == "bonc_mssql")
        table_names = [t["table_name"] for t in bonc["tables"]]
        assert table_names == [
            "BoncUser",
            "UserAddresses",
            "UserSocialLinks",
            "UserEducations",
            "UserExperiences",
            "CareerPreferences",
            "CandidateProfiles",
            "CandidateSkills",
            "CandidateCertifications",
            "CandidateLanguages",
        ]

        # Unified endpoint with sandbox=true writes to isolated SQLite sandbox and returns _sql
        res = client.post(
            "/api/profile/extract-resume?layout=canonical",
            files={"file": ("aarav.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")},
            data={"sandbox": "true", "user_id": "11111111-2222-3333-4444-555555555555"},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["basic_details"]["first_name"] == "Aarav"
        sql = body["_sql"]
        assert sql["saved"] is True
        assert sql["target"] == "sandbox_sqlite"
        assert sql["queried_back"]["dbo.BoncUser"][0]["FirstName"] == "Aarav"
        assert len(sql["queried_back"]["dbo.UserExperiences"]) >= 1
        assert len(sql["queried_back"]["dbo.UserEducations"]) >= 1
        assert sql["queried_back"]["dbo.CareerPreferences"][0]["LookingFor"] == "Looking for Job"
        assert len(sql["queried_back"]["dbo.CandidateProfiles"]) == 1
        assert sql["queried_back"]["dbo.CandidateProfiles"][0]["CurrentCompany"] == "Nimbus Commerce"

        # Also verify CandidateSkills / CandidateCertifications / CandidateLanguages via sandbox preview
        cand = client.post(
            "/api/admin/sql-schemas/preview",
            json={
                "schema_id": "bonc_mssql",
                "user_id": "204B29B3-F12C-4DE8-A4F7-09DCFAB5A81C",
                "execute_sandbox": True,
                "profile": {
                    "education_and_experience": {
                        "skills": {
                            "primary": [{"name": "Python", "proficiency": 9, "years": 5.0}],
                            "secondary": [{"name": "SQL Server", "proficiency": None, "years": None}],
                        },
                        "languages": [{"language": "English", "proficiency": "Fluent"}],
                        "certifications": [{"name": "AWS Solutions Architect", "issuer": "Amazon", "issue_date": "2023"}],
                    },
                    "job_profile": {
                        "tools": ["Docker", "FastAPI"],
                        "key_outcomes": ["Built resume extractor", "Reduced latency by 40%"],
                    },
                },
            },
        )
        assert cand.status_code == 200, cand.text
        q = cand.json()["queried_back"]
        assert len(q["dbo.CandidateSkills"]) == 2
        assert q["dbo.CandidateSkills"][1]["Proficiency"] == 5  # NOT NULL default
        assert q["dbo.CandidateLanguages"][0]["Language"] == "English"
        assert q["dbo.CandidateCertifications"][0]["IssueDate"] == "2023-01-01"
        assert q["dbo.CandidateProfiles"][0]["Tools"] == "Docker, FastAPI"
        assert "\n" in q["dbo.CandidateProfiles"][0]["KeyOutcomes"]


def test_import_ddl_and_sync_custom_fields(tmp_path):
    ddl = """
    CREATE TABLE dbo.Candidates (
        UserId UNIQUEIDENTIFIER PRIMARY KEY,
        FirstName NVARCHAR(100) NOT NULL,
        LastName NVARCHAR(100),
        PassportNumber NVARCHAR(40),
        CurrentCompany NVARCHAR(200)
    );
    CREATE TABLE dbo.CandidateExperiences (
        Id UNIQUEIDENTIFIER PRIMARY KEY,
        UserId UNIQUEIDENTIFIER NOT NULL REFERENCES dbo.Candidates(UserId),
        CompanyName NVARCHAR(200) NOT NULL,
        Designation NVARCHAR(150) NOT NULL,
        FromDate DATETIME2,
        ToDate DATETIME2,
        IsCurrentlyWorking BIT NOT NULL,
        SortOrder INT NOT NULL
    );
    """
    container = build_test_container(tmp_path)
    with TestClient(create_app(container=container)) as client:
        imp = client.post(
            "/api/admin/sql-schemas/import",
            json={
                "name": "External Candidate DB",
                "format": "ddl",
                "dialect": "mssql",
                "content": ddl,
                "sync_custom_fields": True,
            },
        )
        assert imp.status_code == 200, imp.text
        data = imp.json()
        assert data["active_schema_id"] == "external_candidate_db"
        assert "custom.passport_number" in data["added_custom_fields"]

        # Verify custom field was actually added to autofill layout
        fields = client.get("/api/admin/profile-fields").json()["fields"]
        assert any(f["id"] == "custom.passport_number" for f in fields)

        # Preview SQL against imported schema
        prev = client.post(
            "/api/admin/sql-schemas/preview",
            json={
                "schema_id": "external_candidate_db",
                "execute_sandbox": True,
                "profile": {
                    "basic_details": {"first_name": "Aarav", "last_name": "Mehta"},
                    "job_profile": {"current_company": "Zeta"},
                    "education_and_experience": {
                        "experience": [{"company_name": "Zeta", "designation": "Lead", "from_date": "Oct 2022", "currently_working_here": True}]
                    },
                },
                "custom": {"passport_number": "Z1234567"},
            },
        )
        assert prev.status_code == 200, prev.text
        out = prev.json()
        assert out["queried_back"]["dbo.Candidates"][0]["PassportNumber"] == "Z1234567"
        assert out["queried_back"]["dbo.CandidateExperiences"][0]["FromDate"] == "2022-10-01"


def test_import_mssql_csv_matches_results_part2_format(tmp_path):
    csv_text = (
        "dbo,BoncUser,1,UserRowId,uniqueidentifier,16,0,0,NULL\n"
        "dbo,BoncUser,2,FirstName,nvarchar,200,1,0,NULL\n"
        "dbo,UserExperiences,1,Id,uniqueidentifier,16,0,0,NULL\n"
        "dbo,UserExperiences,2,UserId,uniqueidentifier,16,0,0,BoncUser\n"
        "dbo,UserExperiences,3,CompanyName,nvarchar,400,0,0,NULL\n"
        "dbo,UserExperiences,4,Designation,nvarchar,300,0,0,NULL\n"
    )
    spec = parse_mssql_csv(csv_text, schema_id="bonc_csv_test", name="BONC CSV Test")
    assert len(spec.tables) == 2
    user_tbl, exp_tbl = spec.tables
    assert user_tbl.columns[1].max_chars == 100  # nvarchar 200 bytes -> 100 chars
    assert user_tbl.columns[1].source == "basic_details.first_name"
    assert exp_tbl.collection_source == "education_and_experience.experience"
    assert exp_tbl.columns[2].source == "company_name"


def test_direct_db_write_and_stream_saving_stage(tmp_path):
    db_file = tmp_path / "bonc_staging.db"
    container = build_test_container(tmp_path, llm=StubLLM(reply=json.dumps(SAMPLE_LLM_JSON, indent=2)))
    container.settings.profile_db_url = f"sqlite:///{db_file.as_posix()}"

    with TestClient(create_app(container=container)) as client:
        # Missing user_id with save=true -> 422
        missing_uid = client.post(
            "/api/profile/extract-resume",
            files={"file": ("aarav.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")},
            data={"save": "true"},
        )
        assert missing_uid.status_code == 422
        assert missing_uid.json()["error"]["code"] == "USER_ID_REQUIRED"

        # Stream mode + save=true writes directly to configured DB and emits saving stage
        uid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
        res = client.post(
            "/api/profile/extract-resume?stream=true&layout=canonical",
            files={"file": ("aarav.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")},
            data={"save": "true", "user_id": uid},
        )
        assert res.status_code == 200
        blocks = [b for b in res.text.strip().split("\n\n") if b]
        parsed = []
        for b in blocks:
            ev = next(line[7:] for line in b.splitlines() if line.startswith("event: "))
            dat = json.loads(next(line[6:] for line in b.splitlines() if line.startswith("data: ")))
            parsed.append((ev, dat))
        stages = [d["stage"] for ev, d in parsed if ev == "stage"]
        assert "saving" in stages
        final = parsed[-1][1]
        assert final["_sql"]["saved"] is True
        assert final["_sql"]["target"] == "database"

    # Verify the SQLite database actually persisted the rows
    conn = sqlite3.connect(db_file)
    row = conn.execute("SELECT FirstName FROM BoncUser WHERE UserRowId = ?", (uid,)).fetchone()
    exps = conn.execute("SELECT CompanyName FROM UserExperiences WHERE UserId = ? AND IsDeleted = 0", (uid,)).fetchall()
    conn.close()
    assert row is not None and row[0] == "Aarav"
    assert len(exps) >= 1


def test_save_never_falls_back_to_the_signed_in_admin(tmp_path):
    db_file = tmp_path / "bonc_staging.db"
    container = build_test_container(tmp_path, llm=StubLLM(reply=json.dumps(SAMPLE_LLM_JSON, indent=2)))
    container.settings.profile_db_url = f"sqlite:///{db_file.as_posix()}"
    app = create_app(container=container)

    @app.middleware("http")
    async def signed_in(request, call_next):  # what bonc-auth attaches for a verified admin
        request.state.admin = {"adminId": "99999999-9999-9999-9999-999999999999", "role": "Admin"}
        return await call_next(request)

    with TestClient(app) as client:
        res = client.post(
            "/api/profile/extract-resume",
            files={"file": ("aarav.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")},
            data={"save": "true"},
        )
        assert res.status_code == 422
        assert res.json()["error"]["code"] == "USER_ID_REQUIRED"
    assert not db_file.exists()  # nothing written anywhere, least of all the admin's own profile


def test_extraction_uses_the_active_schema(tmp_path):
    container = build_test_container(tmp_path, llm=StubLLM(reply=json.dumps(SAMPLE_LLM_JSON, indent=2)))
    ddl = "CREATE TABLE Candidates (Id uniqueidentifier PRIMARY KEY, UserId uniqueidentifier, FirstName nvarchar(100))"
    with TestClient(create_app(container=container)) as client:
        imported = client.post("/api/admin/sql-schemas/import", json={"name": "HR DB", "id": "hr_db", "content": ddl})
        assert imported.status_code == 200, imported.text
        client.post("/api/admin/sql-schemas/bonc_mssql/activate").raise_for_status()

        def schema_used():
            res = client.post(
                "/api/profile/extract-resume?layout=canonical&include_sql_preview=true",
                files={"file": ("aarav.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")},
            )
            assert res.status_code == 200, res.text
            return res.json()["_sql"]["schema_id"]

        assert schema_used() == "bonc_mssql"
        assert client.post("/api/admin/sql-schemas/preview", json={"profile": {}}).json()["schema_id"] == "bonc_mssql"

        client.post("/api/admin/sql-schemas/hr_db/activate").raise_for_status()
        assert schema_used() == "hr_db"
        assert client.post("/api/admin/sql-schemas/preview", json={"profile": {}}).json()["schema_id"] == "hr_db"


def test_save_true_without_db_url_returns_503(tmp_path):
    container = build_test_container(tmp_path)
    with TestClient(create_app(container=container)) as client:
        res = client.post(
            "/api/profile/extract-resume",
            files={"file": ("aarav.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")},
            data={"save": "true", "user_id": "11111111-1111-1111-1111-111111111111"},
        )
        assert res.status_code == 503
        assert res.json()["error"]["code"] == "DB_NOT_CONFIGURED"
