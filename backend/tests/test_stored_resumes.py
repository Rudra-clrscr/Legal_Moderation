"""Backend endpoint: process the resumes job seekers uploaded on the profile page and save them."""

from __future__ import annotations

import json
import sqlite3
import tempfile
import time
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.sql_gateway import SqlSchemaStore
from tests.conftest import StubLLM, make_text_pdf
from tests.test_profile_extraction import RESUME_PAGES, SAMPLE_LLM_JSON, build_test_container
from tests.test_resume_jobs import SlowLLM

REPLY = json.dumps(SAMPLE_LLM_JSON, indent=2)
PDF = make_text_pdf(RESUME_PAGES)
NEW = "aaaaaaaa-0000-0000-0000-000000000001"  # uploaded, profile never saved since
EDITED = "aaaaaaaa-0000-0000-0000-000000000002"  # profile saved after the upload
NO_PROFILE = "aaaaaaaa-0000-0000-0000-000000000003"  # resume only, no CandidateProfiles row
URL = "/api/profile/stored-resumes/process"


def _stored_db(path: Path) -> None:
    spec = SqlSchemaStore(Path(tempfile.mkdtemp()) / "schemas.json").get(None)
    profile_cols = [col.name for col in next(t for t in spec.tables if t.table_name == "CandidateProfiles").columns]
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE CandidateResumes (UserId TEXT PRIMARY KEY, Data BLOB, UploadedAt TEXT)")
    conn.execute(f"CREATE TABLE CandidateProfiles ({', '.join(c + (' TEXT PRIMARY KEY' if c == 'UserId' else '') for c in profile_cols)})")
    conn.executemany(
        "INSERT INTO CandidateResumes VALUES (?, ?, ?)",
        [
            (NEW, PDF, "2026-11-01 09:00:00"),
            (EDITED, PDF, "2026-11-02 09:00:00"),
            (NO_PROFILE, PDF, "2026-11-03 09:00:00"),
            ("aaaaaaaa-0000-0000-0000-000000000004", None, "2026-11-04 09:00:00"),  # no file: left out
        ],
    )
    conn.executemany(
        "INSERT INTO CandidateProfiles (UserId, ResumeFileName, UpdatedAt) VALUES (?, ?, ?)",
        [(NEW, "aarav_new.pdf", "2026-10-30 12:00:00"), (EDITED, "aarav_edited.pdf", "2026-11-05 12:00:00")],
    )
    conn.commit()
    conn.close()


def _setup(tmp_path, llm=None):
    db_file = tmp_path / "bonc.db"
    _stored_db(db_file)
    container = build_test_container(tmp_path, llm=llm or StubLLM(reply=REPLY))
    container.settings.profile_db_url = f"sqlite:///{db_file.as_posix()}"
    return container, db_file


def _first_names(db_file: Path) -> dict[str, str]:
    conn = sqlite3.connect(db_file)
    try:
        return dict(conn.execute("SELECT UserRowId, FirstName FROM BoncUser").fetchall())
    except sqlite3.OperationalError:  # nothing saved yet
        return {}
    finally:
        conn.close()


def _wait_batch(client, batch_id: str, timeout: float = 20.0) -> dict:
    end = time.time() + timeout
    while time.time() < end:
        snap = client.get(f"/api/profile/stored-resumes/batches/{batch_id}").json()
        if snap["status"] != "running":
            return snap
        time.sleep(0.05)
    raise AssertionError("batch did not finish")


def test_processes_stored_resumes_saves_them_and_skips_profiles_saved_since(tmp_path):
    container, db_file = _setup(tmp_path)
    with TestClient(create_app(container=container)) as client:
        res = client.post(URL, json={"wait": True, "layout": "canonical"})
        assert res.status_code == 200, res.text
        done = res.json()
        # Only the resumes still to do: EDITED's profile was saved after its upload, so it isn't taken.
        assert done["status"] == "done" and done["save_requested"] is True and done["total"] == 2
        items = {i["user_id"]: i for i in done["items"]}
        assert [i["user_id"] for i in done["items"]] == [NEW, NO_PROFILE]  # oldest upload first

        for uid in (NEW, NO_PROFILE):
            assert items[uid]["item_status"] == "done" and items[uid]["sql"]["saved"] is True
            assert items[uid]["profile"]["basic_details"]["first_name"] == "Aarav"
        assert items[NEW]["profile"]["job_profile"]["resume_file_name"] == "aarav_new.pdf"
        assert set(_first_names(db_file)) == {NEW, NO_PROFILE}
        # Asked for by id, it is reported as skipped, with how to redo it.
        edited = client.post(URL, json={"wait": True, "user_ids": [EDITED]}).json()["items"][0]
        assert edited["item_status"] == "skipped" and "overwrite=true" in edited["warnings"][0]
        # Each resume is an ordinary resume job too.
        job = client.get(f"/api/profile/resume-jobs/{items[NEW]['resume_job_id']}").json()
        assert job["status"] == "done" and job["sql"]["saved"] is True

        # Run again: the profiles just saved are newer than their resumes now, so nothing is left to do.
        again = client.post(URL, json={"wait": True}).json()
        assert again["total"] == 0 and again["status"] == "done"
    assert list(container.settings.tmp_dir.iterdir()) == []


def test_overwrite_and_chosen_users(tmp_path):
    container, db_file = _setup(tmp_path)
    with TestClient(create_app(container=container)) as client:
        started = client.post(URL, json={"user_ids": [EDITED], "overwrite": True})
        assert started.status_code == 202, started.text
        assert started.json()["total"] == 1 and "profile" not in started.json()["items"][0]
        done = _wait_batch(client, started.json()["batch_id"])
    assert done["items"][0]["item_status"] == "done" and done["items"][0]["sql"]["saved"] is True
    assert set(_first_names(db_file)) == {EDITED}


def test_save_false_only_returns_the_profiles(tmp_path):
    container, db_file = _setup(tmp_path)
    with TestClient(create_app(container=container)) as client:
        done = client.post(URL, json={"save": False, "wait": True, "user_ids": [NEW, EDITED]}).json()
    assert done["save_requested"] is False and done["counts"]["done"] == 2
    assert all(i["sql"] is None and i["profile"]["basic_details"]["first_name"] == "Aarav" for i in done["items"])
    assert _first_names(db_file) == {}


def test_wait_is_for_a_few_resumes_only(tmp_path):
    container, db_file = _setup(tmp_path)
    conn = sqlite3.connect(db_file)
    conn.executemany(
        "INSERT INTO CandidateResumes VALUES (?, ?, '2026-11-10 09:00:00')",
        [(f"bbbbbbbb-0000-0000-0000-00000000000{n}", PDF) for n in range(5)],
    )
    conn.commit()
    conn.close()
    with TestClient(create_app(container=container)) as client:
        res = client.post(URL, json={"wait": True})
        assert res.status_code == 422 and res.json()["error"]["code"] == "TOO_MANY_TO_WAIT"
    assert _first_names(db_file) == {}


def test_batch_can_be_cancelled(tmp_path):
    container, db_file = _setup(tmp_path, llm=SlowLLM(reply=REPLY, delay=0.05))
    with TestClient(create_app(container=container)) as client:
        batch = client.post(URL, json={}).json()
        end = time.time() + 10
        while time.time() < end and not client.get(f"/api/profile/stored-resumes/batches/{batch['batch_id']}").json()["counts"]["processing"]:
            time.sleep(0.02)
        assert client.delete(f"/api/profile/stored-resumes/batches/{batch['batch_id']}").status_code == 202
        done = _wait_batch(client, batch["batch_id"])
        assert done["status"] == "cancelled" and done["counts"]["done"] == 0
        assert done["counts"]["cancelled"] == 2 and done["counts"]["skipped"] == 0
        assert client.get("/api/profile/stored-resumes/batches/" + "0" * 32).status_code == 404
    assert _first_names(db_file) == {}


def test_needs_the_bonc_database(tmp_path):
    container = build_test_container(tmp_path)
    with TestClient(create_app(container=container)) as client:
        res = client.post(URL, json={})
        assert res.status_code == 503 and res.json()["error"]["code"] == "DB_NOT_CONFIGURED"


def test_stored_resumes_can_be_disabled(tmp_path, monkeypatch):
    from app.config import Settings

    assert Settings().stored_resumes_enabled is True
    monkeypatch.setenv("LEGAL_STORED_RESUMES_ENABLED", "false")
    assert Settings().stored_resumes_enabled is False

    container, _ = _setup(tmp_path)
    container.settings.stored_resumes_enabled = False
    with TestClient(create_app(container=container)) as client:
        assert client.post(URL, json={}).status_code == 404
        assert client.get("/api/profile/stored-resumes/batches/" + "0" * 32).status_code == 404
        assert client.delete("/api/profile/stored-resumes/batches/" + "0" * 32).status_code == 404
        paths = client.get("/openapi.json").json()["paths"]
        assert not any(p.startswith("/api/profile/stored-resumes") for p in paths)
        assert "/api/profile/resume-jobs" in paths
        # Normal resume upload still works when bulk stored-resumes is off.
        assert client.get("/api/profile/resume-jobs/" + "0" * 32).status_code == 404


def test_bulk_processing_can_be_kept_to_calls_made_on_the_server(tmp_path):
    """LEGAL_STORED_RESUMES_LOCAL_ONLY (production without sign-in): a call through nginx, which
    always adds X-Real-IP / X-Forwarded-For, is refused; a call straight to the app's port works."""
    container, _ = _setup(tmp_path)
    container.settings.stored_resumes_local_only = True
    with TestClient(create_app(container=container)) as client:
        for header in ({"X-Real-IP": "203.0.113.7"}, {"X-Forwarded-For": "203.0.113.7"}):
            refused = client.post(URL, json={"save": False}, headers=header)
            assert refused.status_code == 403, header
            err = refused.json()["error"]
            assert err["code"] == "STORED_RESUMES_LOCAL_ONLY" and "127.0.0.1" in err["details"]["how_to_fix"]
        assert client.get("/api/profile/stored-resumes/batches/" + "0" * 32, headers={"X-Real-IP": "203.0.113.7"}).status_code == 403
        direct = client.post(URL, json={"save": False, "user_ids": [NEW]})
        assert direct.status_code == 202
        _wait_batch(client, direct.json()["batch_id"])
    # Off (the default): the public address works as before (the staging server, backend team).
    container.settings.stored_resumes_local_only = False
    with TestClient(create_app(container=container)) as client:
        assert client.post(URL, json={"save": False, "user_ids": [NEW]}, headers={"X-Real-IP": "203.0.113.7"}).status_code == 202


def test_repeated_batches_move_through_the_backlog_without_doing_one_twice(tmp_path):
    """With a limit, each batch takes the next resumes still to do (not the oldest, already saved
    ones again), and a batch started while another runs leaves out what that one is processing."""
    container, db_file = _setup(tmp_path, llm=SlowLLM(reply=REPLY, delay=0.02))
    with TestClient(create_app(container=container)) as client:
        first = client.post(URL, json={"limit": 1}).json()
        assert [i["user_id"] for i in first["items"]] == [NEW]
        second = client.post(URL, json={"limit": 1}).json()  # while the first is still running
        assert [i["user_id"] for i in second["items"]] == [NO_PROFILE]
        _wait_batch(client, first["batch_id"]); _wait_batch(client, second["batch_id"])
        third = client.post(URL, json={"limit": 1, "wait": True}).json()
        assert third["total"] == 0  # NEW and NO_PROFILE are saved; EDITED was edited since its upload
    assert set(_first_names(db_file)) == {NEW, NO_PROFILE}


def test_refill_redoes_only_profiles_saved_in_the_window_and_moves_through_it(tmp_path):
    """A refill window takes the profiles an earlier run saved (UpdatedAt inside it), not one its
    user edited outside it; each refill moves the save time to now, so batches move on."""
    container, db_file = _setup(tmp_path)
    conn = sqlite3.connect(db_file)  # NEW and NO_PROFILE were autofilled in the window; EDITED was not
    conn.execute("UPDATE CandidateProfiles SET UpdatedAt = '2026-12-19 18:30:00' WHERE UserId = ?", (NEW,))
    conn.execute("INSERT INTO CandidateProfiles (UserId, UpdatedAt) VALUES (?, '2026-12-19 21:00:00')", (NO_PROFILE,))
    conn.commit(); conn.close()
    window = {"refill_saved_after": "2026-12-19T17:00:00", "refill_saved_before": "2026-12-19T23:00:00"}
    with TestClient(create_app(container=container)) as client:
        first = client.post(URL, json={"limit": 1, "wait": True, **window}).json()
        assert [i["user_id"] for i in first["items"]] == [NEW] and first["counts"]["done"] == 1
        second = client.post(URL, json={"limit": 1, "wait": True, **window}).json()
        assert [i["user_id"] for i in second["items"]] == [NO_PROFILE]
        assert client.post(URL, json={"limit": 5, "wait": True, **window}).json()["total"] == 0
        half = client.post(URL, json={"limit": 1, "refill_saved_after": "2026-12-19T17:00:00"})
        assert half.status_code == 422 and half.json()["error"]["code"] == "REFILL_WINDOW_INCOMPLETE"
    assert set(_first_names(db_file)) == {NEW, NO_PROFILE}


# --- source=job_applications: resumes attached to job applications, downloaded from the BONC site --
APPLIED = "bbbbbbbb-0000-0000-0000-000000000001"  # applied twice, no profile-page resume, no profile
APPLIED_EDITED = "bbbbbbbb-0000-0000-0000-000000000002"  # profile saved after applying
APPLIED_GONE = "bbbbbbbb-0000-0000-0000-000000000003"  # file no longer on the site


class _Site:
    """A stand-in for the BONC site serving /uploads/ files."""

    def __init__(self, files: dict[str, bytes]) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        hits: list[str] = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                hits.append(self.path)
                body = files.get(self.path)
                self.send_response(200 if body else 404)
                self.end_headers()
                if body:
                    self.wfile.write(body)

            def log_message(self, *_args) -> None:
                pass

        self.hits = hits
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()


def _applications_setup(tmp_path):
    container, db_file = _setup(tmp_path)
    conn = sqlite3.connect(db_file)
    conn.execute("CREATE TABLE JobApplications (ApplicantUserId TEXT, ResumeUrl TEXT, CreatedOn TEXT, IsDeleted INTEGER)")
    conn.executemany(
        "INSERT INTO JobApplications VALUES (?, ?, ?, ?)",
        [
            (APPLIED, "/uploads/resumes/old%20cv.pdf", "2026-08-01 10:00:00", 0),  # older one: not taken
            (APPLIED, "/uploads/resumes/Aarav%20Resume.pdf", "2026-09-01 10:00:00", 0),
            (APPLIED, "/uploads/resumes/deleted.pdf", "2026-10-01 10:00:00", 1),  # deleted application
            (APPLIED, "/api/candidate-profile/x/resume", "2026-12-10 10:00:00", 0),  # not an /uploads/ file
            (APPLIED_EDITED, "/uploads/resumes/edited.pdf", "2026-08-15 10:00:00", None),
            (APPLIED_GONE, "/uploads/resumes/gone.pdf", "2026-07-15 10:00:00", 0),
            (NEW, "/uploads/resumes/new.pdf", "2026-09-20 10:00:00", 0),  # has a profile-page resume: left out
        ],
    )
    conn.execute("INSERT INTO CandidateProfiles (UserId, UpdatedAt) VALUES (?, '2026-12-12 09:00:00')", (APPLIED_EDITED,))
    conn.commit()
    conn.close()
    site = _Site({"/uploads/resumes/Aarav%20Resume.pdf": PDF, "/uploads/resumes/edited.pdf": PDF, "/uploads/resumes/old%20cv.pdf": PDF})
    container.settings.job_application_files_url = site.url + "/"
    return container, db_file, site


def test_job_application_resumes_are_downloaded_and_saved(tmp_path):
    container, db_file, site = _applications_setup(tmp_path)
    body = {"source": "job_applications", "wait": True, "layout": "canonical"}
    try:
        with TestClient(create_app(container=container)) as client:
            done = client.post(URL, json=body).json()
            # Newest application first; APPLIED_EDITED's profile is newer than its application, NEW has
            # a profile-page resume (source=profile covers it).
            assert [i["user_id"] for i in done["items"]] == [APPLIED, APPLIED_GONE]
            items = {i["user_id"]: i for i in done["items"]}
            ok = items[APPLIED]
            assert ok["item_status"] == "done" and ok["sql"]["saved"] is True and ok["source"] == "job_applications"
            assert ok["file_name"] == "Aarav Resume.pdf" and ok["uploaded_at"] == "2026-09-01 10:00:00"
            assert "resume_url" not in ok
            assert ok["profile"]["basic_details"]["first_name"] == "Aarav"
            gone = items[APPLIED_GONE]
            assert gone["item_status"] == "failed" and gone["error"]["code"] == "RESUME_NOT_FOUND"
            assert site.hits == ["/uploads/resumes/Aarav%20Resume.pdf", "/uploads/resumes/gone.pdf"]

            # Saved now, so the next run leaves APPLIED alone (only the failed one comes back).
            again = client.post(URL, json={**body, "exclude_user_ids": [APPLIED_GONE]}).json()
            assert again["total"] == 0
            # Asked for by id, the edited one is reported as skipped; overwrite takes it.
            edited = client.post(URL, json={**body, "user_ids": [APPLIED_EDITED]}).json()["items"][0]
            assert edited["item_status"] == "skipped"
            redo = client.post(URL, json={**body, "user_ids": [APPLIED_EDITED], "overwrite": True}).json()["items"][0]
            assert redo["item_status"] == "done" and redo["sql"]["saved"] is True
    finally:
        site.close()
    assert set(_first_names(db_file)) == {APPLIED, APPLIED_EDITED}
    assert list(container.settings.tmp_dir.iterdir()) == []


def test_job_application_source_needs_the_files_url(tmp_path):
    container, _db, site = _applications_setup(tmp_path)
    site.close()
    container.settings.job_application_files_url = None
    with TestClient(create_app(container=container)) as client:
        res = client.post(URL, json={"source": "job_applications"})
    assert res.status_code == 503 and res.json()["error"]["code"] == "FILES_URL_NOT_SET"


def test_job_application_files_only_come_from_uploads_on_the_configured_site(tmp_path):
    from app.services.stored_resumes import JobApplicationResumes, StoredResume, StoredResumeError

    container, _db, site = _applications_setup(tmp_path)
    source = JobApplicationResumes(container.settings, None)  # fetch needs no database
    try:
        for bad in ("/uploads/../secrets.env", "https://evil.example/uploads/x.pdf", "/api/candidate-profile/x/resume", None):
            resume = StoredResume(APPLIED, "x.pdf", None, None, None, source="job_applications", resume_url=bad)
            try:
                source.fetch(resume, tmp_path / "dl")
            except StoredResumeError as exc:
                assert exc.code == "RESUME_NOT_FOUND"
            else:
                raise AssertionError(f"fetched {bad!r}")
        assert site.hits == []
    finally:
        site.close()


# --- attach: store the application's resume file on the profile filled from it ------------------
ATTACH = "/api/profile/stored-resumes/attach"
WAITING = "bbbbbbbb-0000-0000-0000-000000000004"  # profile saved before applying: still waiting for autofill
NOT_PDF = "bbbbbbbb-0000-0000-0000-000000000005"  # the site answers an HTML page, not the PDF
DOCX = b"PK\x03\x04" + b"word document" * 10


def _attach_setup(tmp_path):
    container, db_file, site = _applications_setup(tmp_path)
    site.close()
    conn = sqlite3.connect(db_file)
    for col in ("ResumeContentType TEXT", "ResumeSizeBytes INTEGER", "ResumeUploadedAt TEXT"):
        conn.execute(f"ALTER TABLE CandidateProfiles ADD COLUMN {col}")
    conn.executemany(
        "INSERT INTO JobApplications VALUES (?, ?, ?, ?)",
        [
            (WAITING, "/uploads/resumes/waiting.pdf", "2026-12-01 10:00:00", 0),
            (NOT_PDF, "/uploads/resumes/page.pdf", "2026-12-01 10:00:00", 0),
            (APPLIED, "/uploads/resumes/latest.docx", "2026-12-05 10:00:00", 0),  # APPLIED's newest file now
        ],
    )
    conn.executemany(
        "INSERT INTO CandidateProfiles (UserId, ResumeFileName, UpdatedAt) VALUES (?, ?, ?)",
        [
            (APPLIED, "latest.docx", "2026-12-22 09:00:00"),  # filled from its newest application
            (APPLIED_GONE, "gone.pdf", "2026-12-22 09:05:00"),
            (WAITING, None, "2026-11-01 09:00:00"),
            (NOT_PDF, None, "2026-12-22 09:10:00"),
        ],
    )
    conn.commit()
    conn.close()
    site = _Site({
        "/uploads/resumes/latest.docx": DOCX,
        "/uploads/resumes/edited.pdf": PDF,
        "/uploads/resumes/waiting.pdf": PDF,
        "/uploads/resumes/page.pdf": b"<html>Not found</html>",
    })
    container.settings.job_application_files_url = site.url
    return container, db_file, site


def _stored_files(db_file: Path) -> dict[str, tuple]:
    conn = sqlite3.connect(db_file)
    try:
        return {
            uid: (data, up, name, ctype, size, pup)
            for uid, data, up, name, ctype, size, pup in conn.execute(
                "SELECT r.UserId, r.Data, r.UploadedAt, p.ResumeFileName, p.ResumeContentType, p.ResumeSizeBytes, "
                "p.ResumeUploadedAt FROM CandidateResumes r JOIN CandidateProfiles p ON p.UserId = r.UserId"
            )
        }
    finally:
        conn.close()


def test_attach_stores_the_application_resume_on_filled_profiles(tmp_path):
    container, db_file, site = _attach_setup(tmp_path)
    before = _stored_files(db_file)
    try:
        with TestClient(create_app(container=container)) as client:
            dry = client.post(ATTACH, json={"dry_run": True}).json()
            assert _stored_files(db_file) == before  # a dry run stores nothing
            assert {i["user_id"]: i["status"] for i in dry["items"]} == {
                APPLIED: "would_attach", APPLIED_EDITED: "would_attach", APPLIED_GONE: "failed", NOT_PDF: "failed",
            }
            res = client.post(ATTACH, json={}).json()
            again = client.post(ATTACH, json={}).json()
    finally:
        site.close()
    # The profile still waiting for autofill (saved before applying) is left to the applications run.
    assert res["checked"] == 4 and res["done"] is True
    assert res["counts"] == {"attached": 2, "would_attach": 0, "already": 0, "failed": 2}
    errors = {i["user_id"]: i["error"]["code"] for i in res["items"] if i["error"]}
    assert errors == {APPLIED_GONE: "RESUME_NOT_FOUND", NOT_PDF: "NOT_A_DOCUMENT"}
    stored = _stored_files(db_file)
    # The newest application's file, as the profile page stores one; the upload time is the application's.
    docx_type = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert stored[APPLIED] == (DOCX, "2026-12-05 10:00:00", "latest.docx", docx_type, len(DOCX), "2026-12-05 10:00:00")
    assert stored[APPLIED_EDITED][0] == PDF and stored[APPLIED_EDITED][2:5] == ("edited.pdf", "application/pdf", len(PDF))
    assert WAITING not in stored
    # Stored ones are not taken again; nothing else on the profile changed.
    assert {i["user_id"] for i in again["items"]} == {APPLIED_GONE, NOT_PDF}
    conn = sqlite3.connect(db_file)
    assert conn.execute("SELECT UpdatedAt FROM CandidateProfiles WHERE UserId = ?", (APPLIED,)).fetchone()[0] == "2026-12-22 09:00:00"
    conn.close()


def test_attach_moves_through_all_job_seekers_in_pages(tmp_path):
    container, db_file, site = _attach_setup(tmp_path)
    seen, after = [], None
    try:
        with TestClient(create_app(container=container)) as client:
            for _ in range(10):
                page = client.post(ATTACH, json={"limit": 1, "dry_run": True, "after_user_id": after}).json()
                seen += [i["user_id"] for i in page["items"]]
                after = page["next_after_user_id"]
                if page["done"]:
                    break
    finally:
        site.close()
    assert seen == sorted([APPLIED, APPLIED_EDITED, APPLIED_GONE, NOT_PDF])


def test_attach_keeps_a_resume_stored_meanwhile(tmp_path):
    from app.services.stored_resumes import JobApplicationResumes
    from app.services.sql_gateway import ProfileDbWriter

    container, db_file, site = _attach_setup(tmp_path)
    try:
        source = JobApplicationResumes(container.settings, ProfileDbWriter(container.settings))
        resume = next(r for r in source.list_attachable() if r.user_id == APPLIED)
        conn = sqlite3.connect(db_file)  # the job seeker uploads on the profile page meanwhile
        conn.execute("INSERT INTO CandidateResumes VALUES (?, ?, ?)", (APPLIED, b"%PDF own upload", "2026-12-22 10:00:00"))
        conn.commit()
        conn.close()
        assert source.attach(resume)["status"] == "already"
    finally:
        site.close()
    assert _stored_files(db_file)[APPLIED][0] == b"%PDF own upload"
