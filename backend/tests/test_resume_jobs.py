"""Resume autofill as a background job: upload returns at once, the page follows it live or polls."""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import time

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.sql_gateway import SqlGatewayError
from tests.conftest import StubLLM, make_text_pdf
from tests.test_profile_extraction import RESUME_PAGES, SAMPLE_LLM_JSON, UnavailableLLM, _sse_events, build_test_container

REPLY = json.dumps(SAMPLE_LLM_JSON, indent=2)
UID = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
EXTRACT_ONLY = {"save": "false"}  # no user_id: only extract (an upload with neither is rejected)


class SlowLLM(StubLLM):
    """Writes slowly, like a CPU model, so a job can be watched or cancelled mid-way."""

    def __init__(self, reply: str = REPLY, delay: float = 0.01) -> None:
        super().__init__(reply)
        self.delay = delay
        self.stopped = False

    async def stream(self, messages, options=None):
        try:
            async for piece in super().stream(messages, options):
                await asyncio.sleep(self.delay)
                yield piece
        finally:
            self.stopped = True


def _resume():
    return {"file": ("aarav_resume.pdf", make_text_pdf(RESUME_PAGES), "application/pdf")}


def _wait_finished(client, job_id: str, timeout: float = 10.0, base: str = "/api/profile/resume-jobs") -> dict:
    end = time.time() + timeout
    while time.time() < end:
        snap = client.get(f"{base}/{job_id}").json()
        if snap["status"] in {"done", "failed", "cancelled"}:
            return snap
        time.sleep(0.02)
    raise AssertionError("job did not finish")


def test_job_returns_at_once_then_streams_partials_and_the_same_result(tmp_path, monkeypatch):
    from app.services import profile_extractor

    monkeypatch.setattr(profile_extractor, "_PARTIAL_INTERVAL_S", 0.0)
    container = build_test_container(tmp_path, llm=SlowLLM())
    with TestClient(create_app(container=container)) as client:
        started = client.post("/api/profile/resume-jobs?layout=canonical", files=_resume(), data=EXTRACT_ONLY)
        assert started.status_code == 202, started.text
        job = started.json()
        assert job["status"] in {"queued", "running"} and job["profile"] is None and len(job["job_id"]) == 32

        events = _sse_events(client.get(f"/api/profile/resume-jobs/{job['job_id']}/events").text.replace(": keep-alive\n\n", ""))
        kinds = [k for k, _ in events]
        assert "partial" in kinds and kinds[-1] == "result"
        assert "extracting" in [d["stage"] for k, d in events if k == "stage"]
        partials = [d for k, d in events if k == "partial"]
        assert any(p["basic_details"]["first_name"] == "Aarav" for p in partials)

        done = _wait_finished(client, job["job_id"])
        assert done["status"] == "done" and done["partial"] is False and done["error"] is None
        one_shot = client.post("/api/profile/extract-resume?layout=canonical", files=_resume()).json()
        assert done["profile"] == events[-1][1] == one_shot
        # A page that reconnects after the end gets the result straight away.
        again = _sse_events(client.get(f"/api/profile/resume-jobs/{job['job_id']}/events").text)
        assert [k for k, _ in again] == ["result"]
    assert list(container.settings.tmp_dir.iterdir()) == []


def test_job_sends_the_result_before_saving_and_then_the_save(tmp_path):
    db_file = tmp_path / "bonc_staging.db"
    container = build_test_container(tmp_path, llm=StubLLM(reply=REPLY))
    container.settings.profile_db_url = f"sqlite:///{db_file.as_posix()}"
    with TestClient(create_app(container=container)) as client:
        job = client.post(
            "/api/profile/resume-jobs?layout=canonical", files=_resume(), data={"save": "true", "user_id": UID}
        ).json()
        assert job["save_requested"] is True
        events = _sse_events(client.get(f"/api/profile/resume-jobs/{job['job_id']}/events").text)
        kinds = [k for k, _ in events]
        assert kinds.index("result") < kinds.index("saved")
        assert events[-1][1]["_sql"]["saved"] is True and events[-1][1]["_sql"]["target"] == "database"
        done = _wait_finished(client, job["job_id"])
        assert done["status"] == "done" and done["sql"]["saved"] is True
        assert done["profile"]["job_profile"]["resume_file_name"] == "aarav_resume.pdf"
    conn = sqlite3.connect(db_file)
    assert conn.execute("SELECT FirstName FROM BoncUser WHERE UserRowId = ?", (UID,)).fetchone()[0] == "Aarav"
    conn.close()


def test_job_upload_problems_are_plain_http_errors(tmp_path):
    container = build_test_container(tmp_path)
    with TestClient(create_app(container=container)) as client:
        wrong = client.post(
            "/api/profile/resume-jobs", files={"file": ("r.txt", b"just some text", "text/plain")}, data=EXTRACT_ONLY
        )
        assert wrong.status_code == 415
        empty = client.post("/api/profile/resume-jobs", files={"file": ("r.pdf", b"", "application/pdf")}, data=EXTRACT_ONLY)
        assert empty.status_code == 422
        no_uid = client.post("/api/profile/resume-jobs", files=_resume(), data={"save": "true"})
        assert no_uid.status_code == 422 and no_uid.json()["error"]["code"] == "USER_ID_REQUIRED"
        no_db = client.post("/api/profile/resume-jobs", files=_resume(), data={"save": "true", "user_id": UID})
        assert no_db.status_code == 503 and no_db.json()["error"]["code"] == "DB_NOT_CONFIGURED"
        assert client.get("/api/profile/resume-jobs/" + "0" * 32).status_code == 404
        assert client.get("/api/profile/resume-jobs/not-a-job").status_code == 422
    assert list(container.settings.tmp_dir.iterdir()) == []


def test_upload_without_user_id_is_rejected_unless_it_only_extracts(tmp_path, caplog):
    caplog.set_level("INFO", logger="app.api.routes")
    db_file = tmp_path / "bonc_staging.db"
    container = build_test_container(tmp_path, llm=StubLLM(reply=REPLY))
    container.settings.profile_db_url = f"sqlite:///{db_file.as_posix()}"
    with TestClient(create_app(container=container)) as client:
        # A page that forgets the job seeker's id hears about it instead of getting 202 and no save.
        for data, why in (({}, "missing"), ({"user_id": "  "}, "blank"), ({"save": "true"}, "missing")):
            missing = client.post("/api/profile/resume-jobs", files=_resume(), data=data)
            assert missing.status_code == 422, data
            err = missing.json()["error"]
            assert err["code"] == "USER_ID_REQUIRED" and "save=false" in err["message"]
            assert err["details"]["user_id"] == why and "user_id=" in err["details"]["how_to_fix"]
        # save=false (only extract) still works without an id.
        only = client.post("/api/profile/resume-jobs", files=_resume(), data=EXTRACT_ONLY).json()
        assert only["save_requested"] is False and only["outcome"]["code"] == "EXTRACT_ONLY"
        done = _wait_finished(client, only["job_id"])
        assert done["status"] == "done" and done["outcome"]["code"] == "EXTRACT_ONLY"
        assert "nothing was saved" in done["outcome"]["message"]
        # With the id, the save happens as before, and the outcome names the user.
        saved = client.post("/api/profile/resume-jobs", files=_resume(), data={"user_id": UID}).json()
        assert saved["save_requested"] is True
        assert saved["outcome"]["code"] == "WILL_SAVE" and UID in saved["outcome"]["message"]
        done = _wait_finished(client, saved["job_id"])
        assert done["sql"]["saved"] is True
        assert done["outcome"] == {"code": "SAVED", "message": f"Profile saved to BONC user {UID}."}
        # deploy/api-hits.sh reads these lines: who uploaded, and whether the database confirmed the save
        logged = "\n".join(caplog.messages)
        assert f"resume_job {saved['job_id']} accepted from testclient (mode=save" in logged
        assert re.search(rf"resume_job {saved['job_id']} completed in .* mode=save db_saved=True ip=testclient db=staging\)", logged)

        # Turned off: a missing id only skips the save (the old behaviour), and the outcome says so.
        container.settings.resume_jobs_require_user_id = False
        lax = client.post("/api/profile/resume-jobs", files=_resume())
        assert lax.status_code == 202 and lax.json()["save_requested"] is False
        assert lax.json()["outcome"]["code"] == "NOT_SAVING_NO_USER_ID"
        assert _wait_finished(client, lax.json()["job_id"])["outcome"]["code"] == "NOT_SAVED_NO_USER_ID"
    assert list(container.settings.tmp_dir.iterdir()) == []


def test_user_id_without_a_database_says_it_will_not_be_saved(tmp_path):
    container = build_test_container(tmp_path, llm=StubLLM(reply=REPLY))
    with TestClient(create_app(container=container)) as client:
        job = client.post("/api/profile/resume-jobs", files=_resume(), data={"user_id": UID}).json()
        assert job["outcome"]["code"] == "NOT_SAVING_NO_DATABASE"
        assert _wait_finished(client, job["job_id"])["outcome"]["code"] == "NOT_SAVED_NO_DATABASE"


def test_outcome_codes_for_failed_and_cancelled_jobs():
    from app.services.resume_jobs import ResumeJob

    err = {"code": "USER_NOT_FOUND", "message": "No BONC user with UserRowId 'x'.", "status": 404, "stage": "saving"}
    save_failed = ResumeJob(id="a", file_name="r.pdf", owner=None, save_requested=True, save_mode="save", user_id=UID,
                            status="failed", result={"basic_details": {}}, error=err)
    assert save_failed.outcome["code"] == "SAVE_FAILED"
    assert UID in save_failed.outcome["message"] and "(USER_NOT_FOUND)" in save_failed.outcome["message"]
    read_failed = ResumeJob(id="b", file_name="r.pdf", owner=None, save_requested=True, save_mode="save", user_id=UID,
                            status="failed", error={"code": "DOCUMENT_UNREADABLE", "message": "No text."})
    assert read_failed.outcome["code"] == "JOB_FAILED" and "nothing was saved" in read_failed.outcome["message"]
    unconfirmed = ResumeJob(id="c", file_name="r.pdf", owner=None, save_requested=True, save_mode="save", user_id=UID,
                            status="done", result={}, sql={"saved": False})
    assert unconfirmed.outcome["code"] == "NOT_SAVED"
    cancelled = ResumeJob(id="d", file_name="r.pdf", owner=None, save_requested=True, save_mode="save", status="cancelled")
    assert cancelled.outcome["code"] == "CANCELLED"
    sandbox = ResumeJob(id="e", file_name="r.pdf", owner=None, save_requested=True, save_mode="sandbox", status="running")
    assert sandbox.outcome["code"] == "WILL_SAVE_SANDBOX"


def test_job_failure_is_reported_with_its_stage(tmp_path):
    container = build_test_container(tmp_path, llm=UnavailableLLM(reply="{}"))
    with TestClient(create_app(container=container)) as client:
        job = client.post("/api/profile/resume-jobs", files=_resume(), data=EXTRACT_ONLY).json()
        events = _sse_events(client.get(f"/api/profile/resume-jobs/{job['job_id']}/events").text)
        assert events[-1][0] == "error" and events[-1][1]["status"] == 503
        done = _wait_finished(client, job["job_id"])
        assert done["status"] == "failed" and done["error"]["code"] == "MODEL_UNAVAILABLE"
        assert done["outcome"]["code"] == "JOB_FAILED" and "(MODEL_UNAVAILABLE)" in done["outcome"]["message"]


def test_wrong_target_user_stops_the_extraction_early(tmp_path, monkeypatch):
    db_file = tmp_path / "bonc_staging.db"
    llm = SlowLLM(delay=0.05)
    container = build_test_container(tmp_path, llm=llm)
    container.settings.profile_db_url = f"sqlite:///{db_file.as_posix()}"

    def no_such_user(self, spec, *, user_id):
        raise SqlGatewayError(f"No BONC user {user_id}.", "USER_NOT_FOUND", 404)

    from app.services.sql_gateway import ProfileDbWriter

    monkeypatch.setattr(ProfileDbWriter, "preflight", no_such_user)
    with TestClient(create_app(container=container)) as client:
        job = client.post("/api/profile/resume-jobs", files=_resume(), data={"save": "true", "user_id": UID}).json()
        t0 = time.time()
        done = _wait_finished(client, job["job_id"])
        assert done["status"] == "failed" and done["error"]["code"] == "USER_NOT_FOUND"
        assert time.time() - t0 < 5  # the slow model would need far longer to finish
    assert not db_file.exists()


def test_job_can_be_cancelled_and_jobs_run_one_at_a_time(tmp_path):
    llm = SlowLLM(delay=0.05)
    container = build_test_container(tmp_path, llm=llm)
    with TestClient(create_app(container=container)) as client:
        first = client.post("/api/profile/resume-jobs", files=_resume(), data=EXTRACT_ONLY).json()
        second = client.post("/api/profile/resume-jobs", files=_resume(), data=EXTRACT_ONLY).json()
        snap = client.get(f"/api/profile/resume-jobs/{second['job_id']}").json()
        assert snap["status"] == "queued" and snap["ahead"] == 1

        end = time.time() + 10  # cancel while the model is writing
        while client.get(f"/api/profile/resume-jobs/{first['job_id']}").json()["stage"] != "extracting" and time.time() < end:
            time.sleep(0.02)
        assert client.delete(f"/api/profile/resume-jobs/{first['job_id']}").status_code == 202
        assert _wait_finished(client, first["job_id"])["status"] == "cancelled"
        assert client.delete(f"/api/profile/resume-jobs/{second['job_id']}").status_code == 202
        assert _wait_finished(client, second["job_id"])["status"] == "cancelled"
        assert llm.stopped  # the model stopped writing
        # The uploads are deleted (on Windows possibly a moment later, once a reader thread lets go).
        end = time.time() + 10
        while list(container.settings.tmp_dir.iterdir()) and time.time() < end:
            time.sleep(0.1)
    assert list(container.settings.tmp_dir.iterdir()) == []


def test_someone_elses_job_is_not_found(tmp_path):
    container = build_test_container(tmp_path, llm=StubLLM(reply=REPLY))
    app = create_app(container=container)
    who = {"id": "11111111-1111-1111-1111-111111111111"}

    @app.middleware("http")
    async def signed_in(request, call_next):
        request.state.admin = {"adminId": who["id"], "role": "Admin"}
        return await call_next(request)

    with TestClient(app) as client:
        job = client.post("/api/profile/resume-jobs", files=_resume(), data=EXTRACT_ONLY).json()
        assert client.get(f"/api/profile/resume-jobs/{job['job_id']}").status_code == 200
        who["id"] = "22222222-2222-2222-2222-222222222222"
        assert client.get(f"/api/profile/resume-jobs/{job['job_id']}").status_code == 404
        assert client.get(f"/api/profile/resume-jobs/{job['job_id']}/events").status_code == 404
