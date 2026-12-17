"""The production copy of resume autofill: /api/prod/profile/resume-jobs saves to the prod database."""

from __future__ import annotations

import asyncio
import json
import sqlite3

from fastapi.testclient import TestClient

from app.main import create_app
from app.services.field_memory import FieldMemory
from app.services.resume_jobs import ResumeJobManager
from tests.conftest import StubLLM
from tests.test_profile_extraction import build_test_container
from tests.test_resume_jobs import REPLY, UID, _resume, _wait_finished

PROD = "/api/prod/profile/resume-jobs"
STAGING = "/api/profile/resume-jobs"


def _users(db_file) -> list[str]:
    if not db_file.exists():
        return []
    conn = sqlite3.connect(db_file)
    try:
        return [r[0] for r in conn.execute("SELECT UserRowId FROM BoncUser")]
    except sqlite3.OperationalError:  # nothing saved there
        return []
    finally:
        conn.close()


def _setup(tmp_path, *, prod: bool = True):
    staging_db, prod_db = tmp_path / "staging.db", tmp_path / "prod.db"
    container = build_test_container(tmp_path, llm=StubLLM(reply=REPLY))
    container.settings.profile_db_url = f"sqlite:///{staging_db.as_posix()}"
    if prod:
        container.settings.prod_profile_db_url = f"sqlite:///{prod_db.as_posix()}"
    return container, staging_db, prod_db


def test_the_prod_endpoints_save_to_the_prod_database_only(tmp_path):
    container, staging_db, prod_db = _setup(tmp_path)
    container.field_memory = FieldMemory(tmp_path / "memory.db")
    with TestClient(create_app(container=container)) as client:
        started = client.post(PROD, files=_resume(), data={"user_id": UID})
        assert started.status_code == 202
        job = started.json()
        assert job["outcome"]["code"] == "WILL_SAVE" and "production" in job["outcome"]["message"]
        # its status is read through the prod endpoints only
        end = _wait_finished(client, job["job_id"], base=PROD)
        assert end["status"] == "done" and end["sql"]["saved"] is True
        assert end["outcome"] == {"code": "SAVED", "message": f"Profile saved to BONC production user {UID}."}
        assert client.get(f"{STAGING}/{job['job_id']}").status_code == 404
        assert _users(prod_db) == [UID] and _users(staging_db) == []

        # the staging endpoints still save to staging, and their jobs are not found under prod
        staged = client.post(STAGING, files=_resume(), data={"user_id": UID}).json()
        assert _wait_finished(client, staged["job_id"])["outcome"]["code"] == "SAVED"
        assert client.get(f"{PROD}/{staged['job_id']}").status_code == 404
        assert _users(staging_db) == [UID]
        # the skills memory follows the same user in each database separately
        assert container.field_memory.summary().users_by_db == {"prod": 1, "staging": 1}


def test_without_a_prod_database_a_prod_save_is_refused(tmp_path):
    container, staging_db, _ = _setup(tmp_path, prod=False)
    assert not container.settings.prod_profile_db_url  # never the developer's real one (tests/conftest.py)
    with TestClient(create_app(container=container)) as client:
        refused = client.post(PROD, files=_resume(), data={"user_id": UID, "save": "true"})
        assert refused.status_code == 503
        err = refused.json()["error"]
        assert err["code"] == "DB_NOT_CONFIGURED" and "LEGAL_PROD_PROFILE_DB_URL" in err["message"]
        # without save=true it is read but not saved, and the outcome says so (as on staging)
        unsaved = client.post(PROD, files=_resume(), data={"user_id": UID}).json()
        assert unsaved["outcome"]["code"] == "NOT_SAVING_NO_DATABASE"
        assert "production database" in unsaved["outcome"]["message"]
        # nothing went to staging instead
        assert _users(staging_db) == []
        # only reading the resume needs no database
        only = client.post(PROD, files=_resume(), data={"save": "false"}).json()
        assert only["outcome"]["code"] == "EXTRACT_ONLY"


def test_prod_jobs_go_before_waiting_staging_jobs():
    async def scenario() -> list[str]:
        jobs = ResumeJobManager()
        order: list[str] = []
        gate = asyncio.Event()

        def work(name: str, hold: bool = False):
            async def run(job):
                order.append(name)
                if hold:
                    await gate.wait()
            return run

        first = jobs.submit(work("staging-1", hold=True), file_name="a", owner=None, save_requested=False)
        await asyncio.sleep(0.01)  # staging-1 runs
        s2 = jobs.submit(work("staging-2"), file_name="b", owner=None, save_requested=False)
        await asyncio.sleep(0.001)
        p1 = jobs.submit(work("prod-1"), file_name="c", owner=None, save_requested=False, target="prod")
        assert jobs.ahead_of(p1) == 1 and jobs.ahead_of(s2) == 2  # only the running job is before prod
        gate.set()
        for j in (first, s2, p1):
            await jobs.wait(j)
        return order

    assert asyncio.run(scenario()) == ["staging-1", "prod-1", "staging-2"]


def test_a_cancelled_waiting_job_leaves_the_queue():
    async def scenario() -> list[str]:
        jobs = ResumeJobManager()
        order: list[str] = []
        gate = asyncio.Event()

        def work(name: str, hold: bool = False):
            async def run(job):
                order.append(name)
                if hold:
                    await gate.wait()
            return run

        first = jobs.submit(work("one", hold=True), file_name="a", owner=None, save_requested=False)
        await asyncio.sleep(0.01)
        gone = jobs.submit(work("cancelled"), file_name="b", owner=None, save_requested=False, target="prod")
        last = jobs.submit(work("two"), file_name="c", owner=None, save_requested=False)
        await asyncio.sleep(0.01)
        jobs.cancel(gone.id, None, "prod")
        gate.set()
        for j in (first, gone, last):
            await jobs.wait(j)
        assert gone.status == "cancelled" and last.status == "done"
        return order

    assert asyncio.run(scenario()) == ["one", "two"]


def test_older_memory_files_keep_their_snapshots_as_staging(tmp_path):
    path = tmp_path / "memory.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE autofill_snapshots (user_id TEXT PRIMARY KEY, saved_at TEXT NOT NULL, skills TEXT NOT NULL, "
                 "tools TEXT NOT NULL, industries TEXT NOT NULL, employer TEXT)")
    conn.execute("INSERT INTO autofill_snapshots VALUES ('u1', '2026-12-15', '[]', '[]', '[]', NULL)")
    conn.commit()
    conn.close()
    assert FieldMemory(path).summary().users_by_db == {"staging": 1}


def test_the_page_is_told_which_database_each_endpoint_saves_to(tmp_path):
    """Names only (never the login, password or host): the profile page labels Staging /
    Production from them, so the production copy's own /api/profile endpoint shows as production."""
    from app.config import Settings
    from app.services.sql_gateway import ProfileDbWriter

    assert ProfileDbWriter(Settings(profile_db_url="mssql://user:secret@db.example:1433/RN_BoncNetwork_Prod")).database_name == "RN_BoncNetwork_Prod"
    assert ProfileDbWriter(Settings(profile_db_url=None)).database_name is None

    container, _, _ = _setup(tmp_path)
    with TestClient(create_app(container=container)) as client:
        d = client.get("/api/admin/sql-schemas").json()
    assert (d["db_name"], d["prod_db_name"]) == ("staging", "prod")  # the SQLite files' names
    assert d["db_configured"] and d["prod_db_configured"]
    assert "secret" not in json.dumps(d)
