"""Resumes job seekers uploaded on their BONC profile page, processed in bulk and saved to their profile.

The profile page (boncnetwork.com/profile, "Looking for Job") stores the uploaded file in
``CandidateResumes`` (one per user) and its name in ``CandidateProfiles.ResumeFileName``. This reads
them from ``LEGAL_PROFILE_DB_URL`` and runs resume autofill on each, one at a time, through the
resume job queue (``ResumeJobManager``), so uploads made live on the profile page keep getting their
turn instead of waiting behind the whole batch. Each resume is also an ordinary resume job, so it
can be followed live by its ``resume_job_id``.

A save replaces the user's education and experience rows, so a profile saved *after* its resume
was uploaded (already autofilled, or edited by the user) is skipped unless ``overwrite`` is asked.
Batches are kept in memory (not across restarts) for ``keep_seconds`` after they end.
"""

from __future__ import annotations

import asyncio
import logging
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import quote, unquote

from app.config import Settings
from app.errors import FileTooLargeError, LegalBotError
from app.services.resume_jobs import ResumeJob, ResumeJobManager
from app.services.sql_gateway import ProfileDbWriter, SqlGatewayError

logger = logging.getLogger(__name__)

RESUME_SUFFIXES = frozenset({".pdf", ".doc", ".docx", ".png", ".jpg", ".jpeg", ".tif", ".tiff", ".webp", ".bmp"})
MAX_BATCH_SIZE = 500
_DOWNLOAD_TIMEOUT_S = 60


class StoredResumeError(LegalBotError):
    """A stored resume that could not be read; ``code`` says why."""

    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


class ResumeBatchNotFoundError(LegalBotError):
    code = "BATCH_NOT_FOUND"
    status_code = 404


@dataclass
class StoredResume:
    user_id: str
    file_name: str | None
    size_bytes: int | None
    uploaded_at: datetime | str | None
    profile_saved_at: datetime | str | None
    source: str = "profile"
    # job_applications only: the file's path on the BONC site (/uploads/...); not reported (it holds names).
    resume_url: str | None = None

    @property
    def profile_saved_since_upload(self) -> bool:
        """The profile was saved after this resume was uploaded: autofilled already, or edited by the user."""
        up, saved = self.uploaded_at, self.profile_saved_at
        if up is None or saved is None or type(up) is not type(saved):
            return False
        return saved > up  # type: ignore[operator]

    def to_dict(self) -> dict[str, Any]:
        def iso(v: datetime | str | None) -> str | None:
            return v.isoformat() if isinstance(v, datetime) else v

        return {
            "user_id": self.user_id,
            "source": self.source,
            "file_name": self.file_name,
            "size_bytes": self.size_bytes,
            "uploaded_at": iso(self.uploaded_at),
            "profile_saved_at": iso(self.profile_saved_at),
        }


def _naive_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc).replace(tzinfo=None) if value.tzinfo else value


class StoredResumes:
    """Reads the resumes in ``CandidateResumes`` (read only: nothing is written here)."""

    def __init__(self, settings: Settings, writer: ProfileDbWriter) -> None:
        self._settings = settings
        self._writer = writer

    @property
    def is_configured(self) -> bool:
        return self._writer.is_configured

    def list(
        self,
        *,
        user_ids: list[str] | None = None,
        uploaded_after: datetime | None = None,
        limit: int = 100,
        pending_only: bool = False,
        exclude_user_ids: set[str] | None = None,
        saved_after: datetime | None = None,
        saved_before: datetime | None = None,
    ) -> list[StoredResume]:
        """Stored resumes, oldest upload first. ``pending_only``: only those whose profile was not
        saved after the upload (not autofilled yet, not edited), so ``limit`` counts resumes still to
        do and repeated batches move on through the backlog. ``exclude_user_ids``: left out (e.g. those
        a running batch is still processing). ``saved_after``/``saved_before``: only profiles last
        saved in that window (``UpdatedAt``, as stored), to refill what an earlier autofill run saved."""
        conn, dialect = self._writer.connect_for_read()
        try:
            where, params = ["r.Data IS NOT NULL"], []
            if user_ids:
                where.append(f"r.UserId IN ({', '.join(['%s'] * len(user_ids))})")
                params += [u.lower() for u in user_ids]
            if pending_only:
                where.append("(p.UpdatedAt IS NULL OR p.UpdatedAt <= r.UploadedAt)")
            if exclude_user_ids:
                where.append(f"r.UserId NOT IN ({', '.join(['%s'] * len(exclude_user_ids))})")
                params += sorted(u.lower() for u in exclude_user_ids)
            for clause, moment in (("r.UploadedAt >= %s", uploaded_after), ("p.UpdatedAt >= %s", saved_after),
                                   ("p.UpdatedAt < %s", saved_before)):
                if moment is not None:
                    where.append(clause)
                    value = _naive_utc(moment)
                    params.append(value.isoformat(sep=" ") if dialect == "sqlite" else value)
            limit = max(1, min(int(limit), MAX_BATCH_SIZE))
            size = "LENGTH(r.Data)" if dialect == "sqlite" else "DATALENGTH(r.Data)"
            sql = (
                f"SELECT {'' if dialect == 'sqlite' else f'TOP ({limit}) '}"
                f"r.UserId, p.ResumeFileName, {size}, r.UploadedAt, p.UpdatedAt "
                "FROM CandidateResumes r LEFT JOIN CandidateProfiles p ON p.UserId = r.UserId "
                f"WHERE {' AND '.join(where)} ORDER BY r.UploadedAt, r.UserId"
            )
            if dialect == "sqlite":
                sql = sql.replace("%s", "?") + f" LIMIT {limit}"
            cur = conn.cursor()
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
        finally:
            conn.close()
        return [
            StoredResume(
                user_id=str(row[0]).lower(),
                file_name=(str(row[1]).strip() or None) if row[1] is not None else None,
                size_bytes=int(row[2]) if row[2] is not None else None,
                uploaded_at=row[3],
                profile_saved_at=row[4],
            )
            for row in rows
        ]

    def fetch(self, resume: StoredResume, dest_dir: Path) -> tuple[Path, str | None]:
        """Write the user's stored resume to a new file in ``dest_dir``: (its path, its original file name)."""
        if resume.size_bytes is not None and resume.size_bytes > self._settings.max_resume_upload_bytes:
            raise FileTooLargeError(f"Resumes must be {self._settings.max_resume_upload_mb} MB or smaller.")
        conn, dialect = self._writer.connect_for_read()
        try:
            sql = "SELECT Data FROM CandidateResumes WHERE UserId = %s"
            cur = conn.cursor()
            cur.execute(sql.replace("%s", "?") if dialect == "sqlite" else sql, (resume.user_id,))
            row = cur.fetchone()
        finally:
            conn.close()
        data = bytes(row[0]) if row is not None and row[0] is not None else b""
        if not data:
            raise StoredResumeError("RESUME_NOT_FOUND", "No resume is stored for this user any more.", 404)
        if len(data) > self._settings.max_resume_upload_bytes:
            raise FileTooLargeError(f"Resumes must be {self._settings.max_resume_upload_mb} MB or smaller.")
        suffix = PurePosixPath(resume.file_name or "").suffix.lower()
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / f"stored_{uuid.uuid4().hex}{suffix if suffix in RESUME_SUFFIXES else ''}"
        path.write_bytes(data)
        return path, resume.file_name


_UPLOADS_PREFIX = "/uploads/"
# Each job seeker's newest application with a resume file on the BONC site.
_LATEST_APPLICATION_SQL = (
    "SELECT ApplicantUserId AS UserId, ResumeUrl, CreatedOn, ROW_NUMBER() OVER "
    "(PARTITION BY ApplicantUserId ORDER BY CreatedOn DESC, ResumeUrl DESC) AS rn "
    "FROM JobApplications WHERE ApplicantUserId IS NOT NULL AND ResumeUrl LIKE %s "
    "AND COALESCE(IsDeleted, 0) = 0"
)
MAX_ATTACH_BATCH = 100
# The file types the profile page stores (CandidateProfiles.ResumeContentType), and how each file starts.
ATTACH_CONTENT_TYPES = {
    ".pdf": "application/pdf",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".doc": "application/msword",
}
_FILE_SIGNATURES = {".pdf": b"%PDF", ".docx": b"PK\x03\x04", ".doc": b"\xd0\xcf\x11\xe0"}


class JobApplicationResumes:
    """Resumes job seekers attached when applying for a job (``JobApplications.ResumeUrl``), for those
    who have no resume in ``CandidateResumes``: before the profile page stored uploads (8 Dec 2026),
    this was the only place a resume was kept. The file itself is on the BONC site (``/uploads/...``)
    and is downloaded from ``LEGAL_JOB_APPLICATION_FILES_URL``. Only each job seeker's newest
    application counts. Reading needs SELECT on ``JobApplications`` (ApplicantUserId, ResumeUrl,
    CreatedOn, IsDeleted); ``attach`` (store the file on the filled profile) needs INSERT on
    ``CandidateResumes``."""

    source = "job_applications"

    def __init__(self, settings: Settings, writer: ProfileDbWriter) -> None:
        self._settings = settings
        self._writer = writer

    @property
    def is_configured(self) -> bool:
        return self._writer.is_configured

    def list(
        self,
        *,
        user_ids: list[str] | None = None,
        uploaded_after: datetime | None = None,
        limit: int = 100,
        pending_only: bool = False,
        exclude_user_ids: set[str] | None = None,
        saved_after: datetime | None = None,
        saved_before: datetime | None = None,
    ) -> list[StoredResume]:
        """Each job seeker's newest application resume, newest first (recent applicants are the
        likeliest to come back). Filters as ``StoredResumes.list``; ``uploaded_after`` is the
        application time (``CreatedOn``)."""
        conn, dialect = self._writer.connect_for_read()
        try:
            params: list[Any] = [_UPLOADS_PREFIX + "%"]
            where = ["j.rn = 1", "NOT EXISTS (SELECT 1 FROM CandidateResumes r WHERE r.UserId = j.UserId)"]
            if user_ids:
                where.append(f"j.UserId IN ({', '.join(['%s'] * len(user_ids))})")
                params += [u.lower() for u in user_ids]
            if pending_only:
                where.append("(p.UpdatedAt IS NULL OR p.UpdatedAt <= j.CreatedOn)")
            if exclude_user_ids:
                where.append(f"j.UserId NOT IN ({', '.join(['%s'] * len(exclude_user_ids))})")
                params += sorted(u.lower() for u in exclude_user_ids)
            for clause, moment in (("j.CreatedOn >= %s", uploaded_after), ("p.UpdatedAt >= %s", saved_after),
                                   ("p.UpdatedAt < %s", saved_before)):
                if moment is not None:
                    where.append(clause)
                    value = _naive_utc(moment)
                    params.append(value.isoformat(sep=" ") if dialect == "sqlite" else value)
            limit = max(1, min(int(limit), MAX_BATCH_SIZE))
            sql = (
                f"WITH j AS ({_LATEST_APPLICATION_SQL}) SELECT {'' if dialect == 'sqlite' else f'TOP ({limit}) '}"
                "j.UserId, j.ResumeUrl, j.CreatedOn, p.UpdatedAt "
                "FROM j LEFT JOIN CandidateProfiles p ON p.UserId = j.UserId "
                f"WHERE {' AND '.join(where)} ORDER BY j.CreatedOn DESC, j.UserId"
            )
            if dialect == "sqlite":
                sql = sql.replace("%s", "?") + f" LIMIT {limit}"
            cur = conn.cursor()
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
        finally:
            conn.close()
        return [self._resume(row) for row in rows]

    def _resume(self, row: Any) -> StoredResume:
        return StoredResume(
            user_id=str(row[0]).lower(),
            file_name=unquote(PurePosixPath(str(row[1])).name) or None,
            size_bytes=None,
            uploaded_at=row[2],
            profile_saved_at=row[3],
            source=self.source,
            resume_url=str(row[1]),
        )

    def fetch(self, resume: StoredResume, dest_dir: Path) -> tuple[Path, str | None]:
        """Download the application's resume from the BONC site to a new file in ``dest_dir``."""
        data = self._download(resume)
        suffix = PurePosixPath(resume.resume_url or "").suffix.lower()
        dest_dir.mkdir(parents=True, exist_ok=True)
        path = dest_dir / f"applied_{uuid.uuid4().hex}{suffix if suffix in RESUME_SUFFIXES else ''}"
        path.write_bytes(data)
        return path, resume.file_name

    def _download(self, resume: StoredResume) -> bytes:
        """The application's resume file, from the BONC site."""
        base = (self._settings.job_application_files_url or "").rstrip("/")
        path_part = resume.resume_url or ""
        # Only files under /uploads/ on the configured site: never another host or folder.
        if not base or not path_part.startswith(_UPLOADS_PREFIX) or ".." in path_part or "\\" in path_part:
            raise StoredResumeError("RESUME_NOT_FOUND", "This application has no resume file under /uploads/.", 404)
        url = base + quote(unquote(path_part), safe="/")
        max_bytes = self._settings.max_resume_upload_bytes
        req = urllib.request.Request(url, headers={"User-Agent": "bonc-astra-ai/bulk-resumes"})
        try:
            with urllib.request.urlopen(req, timeout=_DOWNLOAD_TIMEOUT_S) as res:
                data = res.read(max_bytes + 1)
        except urllib.error.HTTPError as exc:
            if exc.code in (404, 410):
                raise StoredResumeError("RESUME_NOT_FOUND", "The resume file is no longer on the BONC site.", 404) from None
            raise StoredResumeError("RESUME_DOWNLOAD_FAILED", f"The BONC site answered HTTP {exc.code} for the resume file.", 502) from None
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise StoredResumeError("RESUME_DOWNLOAD_FAILED", f"The resume file could not be downloaded ({reason}).", 502) from None
        if len(data) > max_bytes:
            raise FileTooLargeError(f"Resumes must be {self._settings.max_resume_upload_mb} MB or smaller.")
        if not data:
            raise StoredResumeError("RESUME_NOT_FOUND", "The resume file on the BONC site is empty.", 404)
        return data

    # --- Attach: store the application's resume file on the profile, as the profile page does ----
    def list_attachable(
        self, *, user_ids: list[str] | None = None, after_user_id: str | None = None, limit: int = 25
    ) -> list[StoredResume]:
        """Job seekers whose profile is filled but who have no stored resume file (``CandidateResumes``):
        their newest application's resume can be attached. Only profiles saved after that application
        (autofilled from it, or filled by the user): a profile still waiting for autofill is left to
        ``source=job_applications``, which stops taking a job seeker once a file is stored. In
        ``UserId`` order, from after ``after_user_id``, so repeated calls move through all of them."""
        conn, dialect = self._writer.connect_for_read()
        try:
            params: list[Any] = [_UPLOADS_PREFIX + "%"]
            where = [
                "j.rn = 1",
                "NOT EXISTS (SELECT 1 FROM CandidateResumes r WHERE r.UserId = j.UserId)",
                "p.UpdatedAt > j.CreatedOn",
            ]
            if user_ids:
                where.append(f"j.UserId IN ({', '.join(['%s'] * len(user_ids))})")
                params += [u.lower() for u in user_ids]
            if after_user_id:
                where.append("j.UserId > %s")
                params.append(after_user_id.lower())
            limit = max(1, min(int(limit), MAX_ATTACH_BATCH))
            sql = (
                f"WITH j AS ({_LATEST_APPLICATION_SQL}) SELECT {'' if dialect == 'sqlite' else f'TOP ({limit}) '}"
                "j.UserId, j.ResumeUrl, j.CreatedOn, p.UpdatedAt "
                "FROM j JOIN CandidateProfiles p ON p.UserId = j.UserId "
                f"WHERE {' AND '.join(where)} ORDER BY j.UserId"
            )
            if dialect == "sqlite":
                sql = sql.replace("%s", "?") + f" LIMIT {limit}"
            cur = conn.cursor()
            cur.execute(sql, tuple(params))
            rows = cur.fetchall()
        finally:
            conn.close()
        return [self._resume(row) for row in rows]

    def attach(self, resume: StoredResume, *, dry_run: bool = False) -> dict[str, Any]:
        """Store the application's resume file as the job seeker's profile resume, as the profile page
        does: the file in ``CandidateResumes`` and its name, type, size and upload time on
        ``CandidateProfiles``. The upload time is the application's, so the profile (saved after it)
        does not count as waiting for autofill. A job seeker who has stored a file meanwhile keeps it."""
        out: dict[str, Any] = {**resume.to_dict(), "status": "failed", "error": None}
        try:
            suffix = PurePosixPath(resume.resume_url or "").suffix.lower()
            if suffix not in ATTACH_CONTENT_TYPES:
                raise StoredResumeError("UNSUPPORTED_FILE_TYPE", f"Only PDF and Word resumes are attached, not {suffix or 'this file'}.", 422)
            data = self._download(resume)
            if not data.startswith(_FILE_SIGNATURES[suffix]):
                raise StoredResumeError("NOT_A_DOCUMENT", f"The file on the BONC site is not a {suffix[1:].upper()} document.", 422)
            out["size_bytes"] = len(data)
            if dry_run:
                out["status"] = "would_attach"
                return out
            out["status"] = "attached" if self._store(resume, suffix, data) else "already"
        except (StoredResumeError, FileTooLargeError) as exc:
            out["error"] = {"code": exc.code, "message": str(exc)}
        return out

    def _store(self, resume: StoredResume, suffix: str, data: bytes) -> bool:
        """Write the file; False when the job seeker already has one stored (nothing is changed then)."""
        conn, dialect = self._writer.connect_for_write()

        def q(sql: str) -> str:
            return sql.replace("%s", "?") if dialect == "sqlite" else sql

        uploaded = resume.uploaded_at
        try:
            cur = conn.cursor()
            cur.execute(
                q("INSERT INTO CandidateResumes (UserId, Data, UploadedAt) SELECT %s, %s, %s "
                  "WHERE NOT EXISTS (SELECT 1 FROM CandidateResumes WHERE UserId = %s)"),
                # bytearray: pymssql sends bytes as text, which SQL Server won't put in varbinary
                (resume.user_id, bytearray(data), uploaded, resume.user_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                return False
            cur.execute(
                q("UPDATE CandidateProfiles SET ResumeFileName = %s, ResumeContentType = %s, ResumeSizeBytes = %s, "
                  "ResumeUploadedAt = %s WHERE UserId = %s"),
                ((resume.file_name or f"resume{suffix}")[:260], ATTACH_CONTENT_TYPES[suffix], len(data), uploaded, resume.user_id),
            )
            conn.commit()
            return True
        except Exception as exc:
            conn.rollback()
            text = str(exc)
            if "229" in text or "permission was denied" in text.lower():
                raise SqlGatewayError(
                    "The database login may not store resume files. Run as sa: "
                    "GRANT INSERT ON dbo.CandidateResumes TO <the autofill login>;",
                    "DB_PERMISSION_DENIED",
                    503,
                ) from None
            if "2627" in text or "UNIQUE constraint" in text or "PRIMARY KEY" in text:
                return False  # stored by the profile page a moment ago
            raise
        finally:
            conn.close()


# --- Batches --------------------------------------------------------------------------------------
ItemStatus = Literal["queued", "fetching", "processing", "done", "failed", "skipped", "cancelled"]
_ITEM_STATUSES: tuple[ItemStatus, ...] = ("queued", "fetching", "processing", "done", "failed", "skipped", "cancelled")
_ITEM_OPEN = frozenset({"queued", "fetching", "processing"})


@dataclass
class BatchItem:
    resume: StoredResume
    status: ItemStatus = "queued"
    job: ResumeJob | None = None
    started_at: float | None = None
    finished_at: float | None = None
    profile: dict[str, Any] | None = None
    sql: dict[str, Any] | None = None
    error: dict[str, Any] | None = None
    file_name: str | None = None
    warnings: list[str] = field(default_factory=list)


@dataclass
class Batch:
    id: str
    owner: str | None
    save_requested: bool
    items: list[BatchItem]
    created_at: float = field(default_factory=time.time)
    finished_at: float | None = None
    status: Literal["running", "done", "cancelled"] = "running"


FetchFn = Callable[[StoredResume, Path], tuple[Path, str | None]]
# Queues the resume job for one item and returns it; the job owns (and deletes) the file from then on.
StartJobFn = Callable[[BatchItem, Path], ResumeJob]


class ResumeBatchManager:
    def __init__(self, jobs: ResumeJobManager, tmp_dir: Path, *, keep_seconds: float = 24 * 3600.0, retry_s: float = 5.0) -> None:
        self.jobs = jobs
        self.tmp_dir = tmp_dir
        self.keep_seconds = keep_seconds
        self.retry_s = retry_s
        self._batches: dict[str, Batch] = {}
        self._tasks: dict[str, asyncio.Task] = {}

    def in_progress_user_ids(self) -> set[str]:
        """Job seekers a running batch has still to finish (queued, fetching or processing)."""
        return {
            item.resume.user_id
            for batch in self._batches.values() if batch.status == "running"
            for item in batch.items if item.status in ("queued", "fetching", "processing")
        }

    def start(
        self,
        items: list[BatchItem],
        *,
        fetch: FetchFn,
        start_job: StartJobFn,
        owner: str | None,
        save_requested: bool,
    ) -> Batch:
        """Run the ``queued`` items one at a time; items already ``skipped`` are only reported."""
        self._purge()
        batch = Batch(id=uuid.uuid4().hex, owner=owner, save_requested=save_requested, items=items)
        self._batches[batch.id] = batch
        task = asyncio.get_running_loop().create_task(self._run(batch, fetch, start_job))
        self._tasks[batch.id] = task
        task.add_done_callback(lambda _t, bid=batch.id: self._tasks.pop(bid, None))
        return batch

    async def _run(self, batch: Batch, fetch: FetchFn, start_job: StartJobFn) -> None:
        try:
            for item in batch.items:
                if item.status == "queued":
                    await self._run_item(item, fetch, start_job)
            batch.status = "done"
        except asyncio.CancelledError:
            batch.status = "cancelled"
            now = time.time()
            for item in batch.items:
                if item.status in _ITEM_OPEN:
                    item.status, item.finished_at = "cancelled", now
        finally:
            batch.finished_at = time.time()
            done = sum(1 for i in batch.items if i.status == "done")
            logger.info("resume_batch %s %s: %d of %d resumes done", batch.id, batch.status, done, len(batch.items))

    async def _run_item(self, item: BatchItem, fetch: FetchFn, start_job: StartJobFn) -> None:
        item.status, item.started_at = "fetching", time.time()
        path: Path | None = None
        try:
            path, item.file_name = await asyncio.to_thread(fetch, item.resume, self.tmp_dir)
            # Leave room in the shared queue for uploads made live on the profile page.
            while self.jobs.pending_count() >= self.jobs.max_pending:
                await asyncio.sleep(self.retry_s)
            item.status = "processing"
            item.job, path = start_job(item, path), None  # the job deletes the file when it ends
            await self.jobs.wait(item.job)
        except LegalBotError as exc:
            item.error = {**exc.to_dict(), "status": exc.status_code, "stage": item.status}
            item.status = "failed"
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Stored resume of user %s failed", item.resume.user_id)
            item.error = {"code": "INTERNAL_ERROR", "message": "Unexpected error while reading the resume.", "status": 500, "stage": item.status}
            item.status = "failed"
        else:
            job = item.job
            item.profile, item.sql, item.error = job.result, job.sql, job.error
            item.status = "done" if job.status == "done" else "cancelled" if job.status == "cancelled" else "failed"
        finally:
            if path is not None:
                path.unlink(missing_ok=True)
            if item.status not in _ITEM_OPEN:
                item.finished_at = time.time()

    # --- reading / waiting / cancelling ---------------------------------------------------
    def get(self, batch_id: str, owner: str | None) -> Batch:
        self._purge()
        batch = self._batches.get(batch_id)
        # Someone else's batch is reported as missing, like resume jobs.
        if batch is None or (batch.owner is not None and batch.owner != owner):
            raise ResumeBatchNotFoundError("No such batch (it may have expired or the server restarted).")
        return batch

    def cancel(self, batch_id: str, owner: str | None) -> Batch:
        batch = self.get(batch_id, owner)
        task = self._tasks.get(batch.id)
        if task is not None and not task.done():
            task.cancel()
        return batch

    async def wait(self, batch: Batch) -> None:
        """Return when the batch has ended. Cancelling the caller (e.g. the client hung up) does not stop it."""
        task = self._tasks.get(batch.id)
        if task is not None and not task.done():
            await asyncio.wait({task})

    def snapshot(self, batch: Batch, *, include_profiles: bool = True) -> dict[str, Any]:
        counts = {s: 0 for s in _ITEM_STATUSES}
        for item in batch.items:
            counts[item.status] += 1
        end = batch.finished_at or time.time()
        return {
            "batch_id": batch.id,
            "status": batch.status,
            "save_requested": batch.save_requested,
            "total": len(batch.items),
            "counts": counts,
            "created_at": batch.created_at,
            "finished_at": batch.finished_at,
            "seconds": round(end - batch.created_at, 2),
            "items": [self._item_snapshot(i, include_profiles) for i in batch.items],
        }

    def _item_snapshot(self, item: BatchItem, include_profile: bool) -> dict[str, Any]:
        end = item.finished_at or time.time()
        job = item.job
        snap: dict[str, Any] = {
            **item.resume.to_dict(),
            "item_status": item.status,
            "resume_job_id": job.id if job else None,  # follow it with /api/profile/resume-jobs/{id}/events
            "stage": job.stage if job and item.status == "processing" else None,
            "outcome": job.outcome if job else None,  # the resume job's {code, message} (see resume-jobs)
            "seconds": round(end - item.started_at, 2) if item.started_at else None,
            "sql": item.sql,
            "error": item.error,
            "warnings": item.warnings,
        }
        if include_profile:
            snap["profile"] = item.profile
        return snap

    def _purge(self) -> None:
        now = time.time()
        for bid in [
            b.id for b in self._batches.values() if b.finished_at and now - b.finished_at > self.keep_seconds
        ]:
            self._batches.pop(bid, None)
