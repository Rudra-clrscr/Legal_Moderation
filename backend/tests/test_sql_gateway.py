"""Tests for the SQL-schema-aware gateway, BONC MSSQL preset, sandbox runner, and direct DB writes."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.sql_gateway import _parse_mssql_url, coerce_sql_date, parse_mssql_csv, parse_sql_ddl
from tests.conftest import StubLLM, make_text_pdf
from tests.test_profile_extraction import RESUME_PAGES, SAMPLE_LLM_JSON, build_test_container


def test_parse_mssql_url_handles_special_chars_in_password():
    host, port, user, password, db = _parse_mssql_url("mssql://sa:p@ss#123!@10.0.0.5:1433/MyDb")
    assert (host, port, user, password, db) == ("10.0.0.5", 1433, "sa", "p@ss#123!", "MyDb")


def test_date_coercion_handles_resume_formats():
    assert coerce_sql_date("2021") == "2021-01-01"
    assert coerce_sql_date("Oct 2022") == "2022-10-01"
    assert coerce_sql_date("Nov'2020") == "2020-11-01"  # "Nov'2020 - Mar'2024" on the resume
    assert coerce_sql_date("June\u20192020") == "2020-06-01"
    assert coerce_sql_date("September 2019") == "2019-09-01"
    assert coerce_sql_date("05/2020") == "2020-05-01"
    assert coerce_sql_date("2023-07-15") == "2023-07-15"
    assert coerce_sql_date("Present") is None
    # A day with the month in words, as written in resumes (the date of birth and the
    # employer headers of a real upload were saved empty before).
    assert coerce_sql_date("20thNovember 1994") == "1994-11-20"
    assert coerce_sql_date("20th November, 1994") == "1994-11-20"
    assert coerce_sql_date("Dec 05 2022") == "2022-12-05"
    assert coerce_sql_date("June 29th, 2021") == "2021-06-29"
    assert coerce_sql_date("31 Feb 2020") is None  # not a real date
    # A made-up date of birth like "2002-02-30" was sent on and SQL Server refused the whole save.
    assert coerce_sql_date("2002-02-30") is None
    assert coerce_sql_date("31/04/1999") is None
    assert coerce_sql_date("2000-02-29") == "2000-02-29"  # a leap day is fine
    assert coerce_sql_date("13/02/1999") == "1999-02-13"  # day first
    assert coerce_sql_date("02/13/1999") == "1999-02-13"  # month first


def test_an_impossible_date_is_written_as_empty_not_sent_to_the_database():
    from app.services.sql_gateway import SqlColumnSpec, _coerce_sql_value

    col = SqlColumnSpec(name="DateOfBirth", data_type="datetime2")
    assert _coerce_sql_value("2002-02-30", col) is None
    assert _coerce_sql_value("2002-02-30T10:00:00", col) is None
    assert _coerce_sql_value("2002-02-28T10:00:00", col) == "2002-02-28 10:00:00"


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
        # The database only accepts Native, Expert, Professional, Intermediate and Beginner.
        assert q["dbo.CandidateLanguages"][0]["Proficiency"] == "Expert"  # "Fluent" on the profile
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


def _full_canonical_profile() -> dict:
    from app.profile_schemas import BONCProfileExtraction
    from app.profile_schemas import sync_job_profile

    profile = BONCProfileExtraction.model_validate(SAMPLE_LLM_JSON)
    sync_job_profile(profile)
    data = profile.model_dump(mode="json", exclude={"profile_image"})
    data["networking"]["social_links"] = [{"platform": "LinkedIn", "url": "https://linkedin.com/in/aarav"}]
    data["education_and_experience"]["skills"]["primary"] = [{"name": "Python", "proficiency": None, "years": None}]
    data["education_and_experience"]["languages"] = [{"language": "English", "proficiency": None}]
    data["education_and_experience"]["certifications"] = [{"name": "AWS SA", "issuer": None, "issue_date": "2023"}]
    return data


def test_every_required_column_gets_a_value():
    """Regression: `$now` went through the resume-date parser and came out NULL, so SQL Server
    rejected UserAddresses.CreatedOn (NOT NULL)."""
    from app.services.sql_gateway import build_bonc_mssql_preset, map_profile_to_tables

    spec = build_bonc_mssql_preset()
    summaries, _, _ = map_profile_to_tables(_full_canonical_profile(), {}, spec, user_id="11111111-2222-3333-4444-555555555555")
    by_table = {s.table: s for s in summaries}
    checked = 0
    for table in spec.tables:
        summary = by_table[f"dbo.{table.table_name}"]
        for row in summary.rows:
            for col in table.columns:
                if not col.nullable:
                    assert row[col.name] is not None, f"{table.table_name}.{col.name} would be NULL"
                    checked += 1
    assert by_table["dbo.UserAddresses"].rows, "the sample has an address"
    created = by_table["dbo.UserAddresses"].rows[0]["CreatedOn"]
    assert len(created) == 19 and created[4] == "-" and created[10] == " "  # 'YYYY-MM-DD hh:mm:ss'
    assert by_table["dbo.BoncUser"].rows[0]["UpdatedOn"] is not None
    assert checked > 50


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self._result = []

    def execute(self, sql, params=()):
        self.conn.executed.append((sql, tuple(params)))
        if sql.startswith("SELECT s.name"):
            self._result = [{"sname": "dbo", "tname": t.table_name} for t in self.conn.spec.tables]
        elif sql.startswith("SELECT TOP 1"):
            self._result = [{"found": 1}] if self.conn.user_exists else []
        else:
            self._result = []

    def fetchall(self):
        return self._result

    def fetchone(self):
        return self._result[0] if self._result else None


class _FakeConn:
    def __init__(self, spec, user_exists):
        self.spec, self.user_exists = spec, user_exists
        self.executed, self.committed, self.rolled_back = [], False, False

    def cursor(self, as_dict=False):
        return _FakeCursor(self)

    def commit(self):
        self.committed = True

    def rollback(self):
        self.rolled_back = True

    def close(self):
        pass


def _mssql_writer(tmp_path, monkeypatch, user_exists):
    from app.config import Settings
    from app.services.sql_gateway import ProfileDbWriter, build_bonc_mssql_preset

    spec = build_bonc_mssql_preset()
    writer = ProfileDbWriter(Settings(data_dir=tmp_path, profile_db_url="mssql://USER:PASSWORD@db.invalid:1433/DATABASE"))
    conn = _FakeConn(spec, user_exists)
    monkeypatch.setattr(writer, "_connect_mssql", lambda url: conn)
    return writer, spec, conn


def test_mssql_write_sends_real_datetimes(tmp_path, monkeypatch):
    from datetime import datetime

    from app.services.sql_gateway import SqlGatewayError  # noqa: F401

    writer, spec, conn = _mssql_writer(tmp_path, monkeypatch, user_exists=True)
    res = writer.write(_full_canonical_profile(), {}, spec, user_id="11111111-2222-3333-4444-555555555555")
    assert res.saved is True and conn.committed
    address_inserts = [(sql, p) for sql, p in conn.executed if sql.startswith("INSERT INTO [dbo].[UserAddresses]")]
    assert address_inserts
    sql, params = address_inserts[0]
    cols = sql.split("(", 1)[1].split(")", 1)[0].replace("[", "").replace("]", "").split(", ")
    created = params[cols.index("CreatedOn")]
    assert isinstance(created, datetime)  # not a string SQL Server reads by DATEFORMAT
    assert all(p is not None for c, p in zip(cols, params) if c in {"CreatedOn", "UpdatedOn", "AddressId", "UserId"})


def test_mssql_write_sends_one_insert_per_table(tmp_path, monkeypatch):
    """Each statement is a round trip to the database, so child rows go in one multi-row INSERT."""
    writer, spec, conn = _mssql_writer(tmp_path, monkeypatch, user_exists=True)
    profile = _full_canonical_profile()
    profile["education_and_experience"]["skills"]["primary"] = [{"name": f"Skill {i}", "proficiency": None, "years": None} for i in range(5)]
    profile["education_and_experience"]["skills"]["secondary"] = [{"name": f"Other {i}", "proficiency": None, "years": None} for i in range(6)]
    writer.write(profile, {}, spec, user_id="11111111-2222-3333-4444-555555555555")

    inserts = [(sql, p) for sql, p in conn.executed if sql.startswith("INSERT")]
    tables = [sql.split(" (", 1)[0] for sql, _ in inserts]
    assert len(tables) == len(set(tables)), tables  # at most one INSERT per table
    skills_sql, skills_params = next((s, p) for s, p in inserts if "[CandidateSkills]" in s)
    n_cols = len(skills_sql.split(" (", 1)[1].split(")", 1)[0].split(", "))
    assert skills_sql.count("(%s") == 11 and len(skills_params) == 11 * n_cols
    names = [skills_params[i * n_cols + 3] for i in range(11)]  # Id, UserId, Kind, Name, ...
    assert names[:2] == ["Skill 0", "Skill 1"] and names[-1] == "Other 5"
    # Kind as the BONC website writes it: it shows no skills whose Kind is "primary"/"secondary"
    kinds = [skills_params[i * n_cols + 2] for i in range(11)]
    assert kinds == ["Primary"] * 5 + ["Secondary"] * 6


def test_mssql_write_stops_when_the_user_does_not_exist(tmp_path, monkeypatch):
    from app.services.sql_gateway import SqlGatewayError

    writer, spec, conn = _mssql_writer(tmp_path, monkeypatch, user_exists=False)
    try:
        writer.write(_full_canonical_profile(), {}, spec, user_id="11111111-2222-3333-4444-555555555555")
    except SqlGatewayError as exc:
        assert exc.code == "USER_NOT_FOUND" and exc.status_code == 404
    else:
        raise AssertionError("expected USER_NOT_FOUND")
    assert conn.rolled_back and not conn.committed
    assert not any(sql.startswith(("INSERT", "UPDATE", "DELETE")) for sql, _ in conn.executed)


def test_unreachable_database_gives_a_clear_error(tmp_path, monkeypatch):
    from app.services.sql_gateway import SqlGatewayError

    writer, spec, _ = _mssql_writer(tmp_path, monkeypatch, user_exists=True)

    def refuse(url):
        raise OSError("Unable to connect: Adaptive Server is unavailable or does not exist (db.invalid)")

    monkeypatch.setattr(writer, "_connect_mssql", refuse)
    try:
        writer.write(_full_canonical_profile(), {}, spec, user_id="11111111-2222-3333-4444-555555555555")
    except SqlGatewayError as exc:
        assert exc.code == "DB_UNREACHABLE" and exc.status_code == 503
        assert "db.invalid" not in exc.message  # the page may be public: no host details
    else:
        raise AssertionError("expected DB_UNREACHABLE")


def test_a_connection_lost_midway_is_unreachable_not_an_internal_error(tmp_path, monkeypatch):
    """The database stops answering after the connection opened (a query times out): the bulk runner
    must see DB_UNREACHABLE, which it tries again, not INTERNAL_ERROR or DB_WRITE_FAILED."""
    from app.services.sql_gateway import SqlGatewayError

    class _Lost(Exception):  # what pymssql raises for it
        pass

    lost = _Lost(20047, b"DB-Lib error message 20003, severity 6:\nTDS server connection timed out\n"
                        b"DB-Lib error message 20047, severity 9:\nDBPROCESS is dead or not enabled\n")
    uid = "11111111-2222-3333-4444-555555555555"

    def fail_on(prefix, conn):
        real = _FakeCursor.execute

        def execute(self, sql, params=()):
            if sql.startswith(prefix):
                raise lost
            return real(self, sql, params)

        monkeypatch.setattr(_FakeCursor, "execute", execute)

        def dead_rollback():
            raise _Lost(20047, b"DBPROCESS is dead or not enabled")

        conn.rollback = dead_rollback  # a dead connection can't roll back either

    for prefix, call in (("SELECT TOP 1", "preflight"), ("UPDATE", "write")):
        writer, spec, conn = _mssql_writer(tmp_path, monkeypatch, user_exists=True)
        fail_on(prefix, conn)
        try:
            if call == "preflight":
                writer.preflight(spec, user_id=uid)
            else:
                writer.write(_full_canonical_profile(), {}, spec, user_id=uid)
        except SqlGatewayError as exc:
            assert (exc.code, exc.status_code) == ("DB_UNREACHABLE", 503), call
        else:
            raise AssertionError(f"expected DB_UNREACHABLE from {call}")
        assert not conn.committed
        monkeypatch.undo()

    # Any other database error stays what it was.
    writer, spec, conn = _mssql_writer(tmp_path, monkeypatch, user_exists=True)
    real = _FakeCursor.execute

    def bad_column(self, sql, params=()):
        if sql.startswith("UPDATE"):
            raise _Lost(207, b"Invalid column name 'Nope'.")
        return real(self, sql, params)

    monkeypatch.setattr(_FakeCursor, "execute", bad_column)
    try:
        writer.write(_full_canonical_profile(), {}, spec, user_id=uid)
    except SqlGatewayError as exc:
        assert exc.code == "DB_WRITE_FAILED" and conn.rolled_back
    else:
        raise AssertionError("expected DB_WRITE_FAILED")


def test_sandbox_errors_are_reported_not_hidden(tmp_path):
    from app.services.sql_gateway import SqlGatewayError, SqliteSandboxRunner, build_bonc_mssql_preset

    db = tmp_path / "sb.db"
    conn = sqlite3.connect(db)
    conn.execute('CREATE TABLE "BoncUser" ("UserRowId" TEXT PRIMARY KEY)')  # an older table without the new columns
    conn.commit(); conn.close()
    try:
        SqliteSandboxRunner(db).execute(_full_canonical_profile(), {}, build_bonc_mssql_preset(), user_id="u-1")
    except SqlGatewayError as exc:
        assert exc.code == "SANDBOX_WRITE_FAILED" and "FirstName" in exc.message
    else:
        raise AssertionError("expected SANDBOX_WRITE_FAILED")


def test_date_coercion_handles_dmy_formats():
    assert coerce_sql_date("15/03/1998") == "1998-03-15"
    assert coerce_sql_date("14-08-1995") == "1995-08-14"


def test_direct_db_write_persists_resume_filename_without_sandbox(tmp_path):
    db_file = tmp_path / "bonc_direct.db"
    container = build_test_container(tmp_path, llm=StubLLM(reply=json.dumps(SAMPLE_LLM_JSON, indent=2)))
    container.settings.profile_db_url = f"sqlite:///{db_file.as_posix()}"
    uid = "11111111-2222-3333-4444-555555555555"

    with TestClient(create_app(container=container)) as client:
        res = client.post(
            "/api/profile/extract-resume?layout=canonical",
            files={"file": ("aarav_cv.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")},
            data={"save": "true", "user_id": uid},
        )
        assert res.status_code == 200, res.text
        body = res.json()
        assert body["job_profile"]["resume_file_name"] == "aarav_cv.pdf"
        assert body["_sql"]["saved"] is True
        assert body["_sql"]["target"] == "database"

    assert not container.settings.sandbox_db_file.exists()
    conn = sqlite3.connect(db_file)
    resume_name = conn.execute("SELECT ResumeFileName FROM CandidateProfiles WHERE UserId = ?", (uid,)).fetchone()
    conn.close()
    assert resume_name == ("aarav_cv.pdf",)


def test_mssql_write_validates_uuid_and_checks_bonc_user_when_empty(tmp_path, monkeypatch):
    from app.services.sql_gateway import SqlGatewayError

    writer, spec, conn = _mssql_writer(tmp_path, monkeypatch, user_exists=False)
    try:
        writer.write(_full_canonical_profile(), {}, spec, user_id="not-a-uuid")
    except SqlGatewayError as exc:
        assert exc.code == "INVALID_USER_ID" and exc.status_code == 422
    else:
        raise AssertionError("expected INVALID_USER_ID")

    # Profile with no BoncUser columns still verifies BoncUser exists before touching child tables.
    only_skills = {"education_and_experience": {"skills": {"primary": [{"name": "Python"}]}}}
    try:
        writer.write(only_skills, {}, spec, user_id="11111111-2222-3333-4444-555555555555")
    except SqlGatewayError as exc:
        assert exc.code == "USER_NOT_FOUND" and exc.status_code == 404
    else:
        raise AssertionError("expected USER_NOT_FOUND")
    assert conn.rolled_back and not conn.committed


def test_profile_html_wires_upload_button_for_direct_db_write():
    html = Path(__file__).resolve().parents[1].joinpath("app/static/profile.html").read_text(encoding="utf-8")
    assert 'id="saveDirectDb"' in html
    assert 'id="afUserId"' in html
    assert "extractUrl: '/api/profile/extract-resume?layout=canonical'" in html
    assert "fd.append('save', wantsDbWrite ? 'true' : 'false');" in html


def test_mssql_write_caches_tables_and_uses_atomic_upserts(tmp_path, monkeypatch):
    writer, spec, conn = _mssql_writer(tmp_path, monkeypatch, user_exists=True)
    uid = "11111111-2222-3333-4444-555555555555"

    writer.write(_full_canonical_profile(), {}, spec, user_id=uid)
    first_selects = [sql for sql, _ in conn.executed if sql.startswith("SELECT")]
    assert len(first_selects) == 2  # sys.tables + single BoncUser check (no duplicate or per-table SELECTs)
    upserts = [sql for sql, _ in conn.executed if "IF @@ROWCOUNT = 0 INSERT INTO" in sql]
    assert any("[CandidateProfiles]" in s for s in upserts)
    assert any("[CareerPreferences]" in s for s in upserts)

    # Second write reuses cached sys.tables (only 1 SELECT for BoncUser check)
    conn.executed.clear()
    writer.write(_full_canonical_profile(), {}, spec, user_id=uid)
    second_selects = [sql for sql, _ in conn.executed if sql.startswith("SELECT")]
    assert len(second_selects) == 1 and "BoncUser" in second_selects[0]


def test_extract_resume_preflights_mssql_before_running_llm(tmp_path, monkeypatch):
    llm = StubLLM(reply=json.dumps(SAMPLE_LLM_JSON, indent=2))
    container = build_test_container(tmp_path, llm=llm)
    container.settings.profile_db_url = "mssql://USER:PASSWORD@db.invalid:1433/DATABASE"

    from app.services.sql_gateway import ProfileDbWriter, build_bonc_mssql_preset

    container.profile_db_writer = ProfileDbWriter(container.settings)
    conn = _FakeConn(build_bonc_mssql_preset(), user_exists=False)
    monkeypatch.setattr(container.profile_db_writer, "_connect_mssql", lambda url: conn)

    with TestClient(create_app(container=container)) as client:
        res = client.post(
            "/api/profile/extract-resume?layout=canonical",
            files={"file": ("aarav.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")},
            data={"save": "true", "user_id": "11111111-2222-3333-4444-555555555555"},
        )
        assert res.status_code == 404
        assert res.json()["error"]["code"] == "USER_NOT_FOUND"
        assert llm.calls == []  # failed fast before touching OCR/LLM


def test_language_levels_are_written_as_the_database_accepts_them():
    from app.profile_schemas import LANGUAGE_PROFICIENCY_OPTIONS
    from app.services.sql_gateway import LANGUAGE_PROFICIENCY_TO_DB, _col, _resolve_col_value

    assert set(LANGUAGE_PROFICIENCY_TO_DB) == set(LANGUAGE_PROFICIENCY_OPTIONS)  # every level is mapped
    assert set(LANGUAGE_PROFICIENCY_TO_DB.values()) == {"Native", "Expert", "Professional", "Intermediate", "Beginner"}
    col = _col("Proficiency", "nvarchar", max_chars=20, nullable=False, source="proficiency",
               default="Professional", value_map=LANGUAGE_PROFICIENCY_TO_DB)

    def write(level):
        return _resolve_col_value(col, canonical={}, custom={}, item={"proficiency": level},
                                  user_id="u", now_iso="2026-12-07T00:00:00", index=0)

    assert write("Native / Bilingual") == "Native" and write("Elementary") == "Beginner"
    assert write("Expert") == "Expert"  # already a database value
    assert write("Mother tongue") == "Professional" and write(None) == "Professional"  # unknown: the default


def test_a_new_resume_replaces_resume_sections_but_never_wipes_identity(tmp_path):
    """Sections that come from the resume are replaced even when the new resume has none of them
    (languages, total experience); the name, phone and bio are never wiped by an empty value."""
    from app.config import Settings
    from app.services.sql_gateway import ProfileDbWriter, build_bonc_mssql_preset

    db_file, uid = tmp_path / "bonc.db", "11111111-2222-3333-4444-555555555555"
    writer = ProfileDbWriter(Settings(data_dir=tmp_path, profile_db_url=f"sqlite:///{db_file.as_posix()}"))
    spec = build_bonc_mssql_preset()
    first = _full_canonical_profile()
    first["job_profile"]["total_experience_years"] = 17.8
    first["basic_details"]["alternate_phone_number"] = "+91 98765 43210"
    assert writer.write(first, {}, spec, user_id=uid).saved

    second = _full_canonical_profile()
    second["education_and_experience"]["languages"] = []
    second["education_and_experience"]["certifications"] = []
    second["networking"]["social_links"] = []
    second["job_profile"]["total_experience_years"] = None
    second["job_profile"]["current_company"] = None
    second["basic_details"]["first_name"] = None  # the model missed the name this time
    second["basic_details"]["alternate_phone_number"] = None
    assert writer.write(second, {}, spec, user_id=uid).saved

    conn = sqlite3.connect(db_file)
    try:
        count = lambda t: conn.execute(f"SELECT COUNT(*) FROM {t} WHERE UserId = ?", (uid,)).fetchone()[0]  # noqa: E731
        assert count("CandidateLanguages") == count("CandidateCertifications") == count("UserSocialLinks") == 0
        assert conn.execute("SELECT TotalExperience, CurrentCompany FROM CandidateProfiles WHERE UserId = ?", (uid,)).fetchone() == (None, None)
        first_name, phone = conn.execute("SELECT FirstName, AlternatePhoneNumber FROM BoncUser WHERE UserRowId = ?", (uid,)).fetchone()
        assert first_name == "Aarav" and phone == "+91 98765 43210"  # kept, never wiped
        assert count("CandidateSkills") == 1  # replaced by the new resume's skills
    finally:
        conn.close()


def test_a_middle_name_that_only_repeats_the_new_name_is_cleared(tmp_path):
    """Sign-up's Middle "SOOD", Last "Sood" and the resume's "Riya Sood" would show "Riya Sood Sood":
    the stored middle name goes. A real middle name the resume leaves out stays."""
    from app.config import Settings
    from app.services.sql_gateway import ProfileDbWriter, build_bonc_mssql_preset, map_profile_to_tables

    db_file = tmp_path / "bonc.db"
    writer = ProfileDbWriter(Settings(data_dir=tmp_path, profile_db_url=f"sqlite:///{db_file.as_posix()}"))
    spec = build_bonc_mssql_preset()

    def save(uid, first, middle, last):
        profile = _full_canonical_profile()
        profile["basic_details"].update(first_name=first, middle_name=middle, last_name=last)
        assert writer.write(profile, {}, spec, user_id=uid).saved

    def name(uid):
        conn = sqlite3.connect(db_file)
        try:
            return conn.execute("SELECT FirstName, MiddleName, LastName FROM BoncUser WHERE UserRowId = ?", (uid,)).fetchone()
        finally:
            conn.close()

    repeat, real, missed = ("11111111-2222-3333-4444-55555555555" + d for d in "567")
    save(repeat, "Riya", "SOOD", "Sood")  # as entered at sign-up
    save(repeat, "Riya", None, "Sood")  # the resume
    assert name(repeat) == ("Riya", None, "Sood")

    save(real, "Kabir", "Dev", "Malhotra")
    save(real, "Kabir", None, "Malhotra")
    assert name(real) == ("Kabir", "Dev", "Malhotra")  # not in the resume, but not a repeat: kept

    save(missed, "Tara", "Nair", "Nair")
    save(missed, None, None, "Nair")  # the model missed the first name: the stored one is compared
    assert name(missed) == ("Tara", None, "Nair")

    # SQL Server: pymssql formats the query with %, so the LIKE wildcards must be doubled
    profile = _full_canonical_profile()
    profile["basic_details"]["middle_name"] = None
    _, statements, _ = map_profile_to_tables(profile, {}, spec, user_id=repeat)
    sql = next(s.sql for s in statements if s.table == "dbo.BoncUser")
    assert "LIKE '%% ' + LOWER([MiddleName]) + ' %%' THEN NULL ELSE [MiddleName] END" in sql


def test_the_built_in_layout_always_comes_from_the_code(tmp_path):
    """A copy of the BONC layout saved in sql_schemas.json must not hide later fixes to it."""
    from app.services.sql_gateway import SqlSchemaStore, build_bonc_mssql_preset

    path = tmp_path / "sql_schemas.json"
    old = build_bonc_mssql_preset().model_dump(mode="json")
    for t in old["tables"]:
        t["clear_when_empty"] = False  # as saved before the "replace fully" rule
    path.write_text(json.dumps({"active_schema_id": "bonc_mssql", "schemas": [old]}), encoding="utf-8")
    spec = SqlSchemaStore(path).get(None)
    langs = next(t for t in spec.tables if t.table_name == "CandidateLanguages")
    assert langs.clear_when_empty is True
