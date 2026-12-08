"""Resume autofill as a background job.

The upload returns at once with a job id. The backend then reads the resume, extracts the profile
and (optionally) saves it to SQL, and finishes even if the page is closed or the connection drops.
The page follows the job live (``events``: fields fill in while the model writes them) or checks
its status; the .NET backend can simply poll the status.

Jobs run one at a time (one model, one CPU), in upload order, and are kept in memory for
``keep_seconds`` after they finish. Only the latest partial profile is kept, so a page that
reconnects gets the current state at once instead of a replay.
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any, Literal

from app.errors import LegalBotError

logger = logging.getLogger(__name__)

JobStatus = Literal["queued", "running", "done", "failed", "cancelled"]
_FINISHED = frozenset({"done", "failed", "cancelled"})


class ResumeJobNotFoundError(LegalBotError):
    code = "JOB_NOT_FOUND"
    status_code = 404


class ResumeJobQueueFullError(LegalBotError):
    code = "SERVER_BUSY"
    status_code = 503


@dataclass
class ResumeJob:
    id: str
    file_name: str
    owner: str | None  # the signed-in admin who uploaded it; None when sign-in is off
    save_requested: bool
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    status: JobStatus = "queued"
    stage: str = "queued"
    partial: dict[str, Any] | None = None  # the latest partial profile while the model writes
    partial_seq: int = 0
    result: dict[str, Any] | None = None  # the finished profile, before the save
    sql: dict[str, Any] | None = None  # the save (or sandbox / preview) outcome
    error: dict[str, Any] | None = None  # {"code", "message", "status", "stage"}
    version: int = 0

    @property
    def finished(self) -> bool:
        return self.status in _FINISHED


WorkFn = Callable[[ResumeJob], Awaitable[None]]


class ResumeJobManager:
    def __init__(self, *, max_pending: int = 20, keep_seconds: float = 3600.0) -> None:
        self.max_pending = max_pending
        self.keep_seconds = keep_seconds
        self._jobs: dict[str, ResumeJob] = {}
        self._tasks: dict[str, asyncio.Task] = {}
        self._loop: asyncio.AbstractEventLoop | None = None
        self._slot: asyncio.Semaphore | None = None
        self._changed: asyncio.Condition | None = None

    # --- asyncio primitives belong to one event loop (tests start a new loop per client) ---
    def _prims(self) -> tuple[asyncio.Semaphore, asyncio.Condition]:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._slot is None or self._changed is None:
            self._loop, self._slot, self._changed = loop, asyncio.Semaphore(1), asyncio.Condition()
        return self._slot, self._changed

    async def _notify(self) -> None:
        _, changed = self._prims()
        async with changed:
            changed.notify_all()

    def _touch(self, job: ResumeJob) -> None:
        job.version += 1
        asyncio.get_running_loop().create_task(self._notify())

    # --- updates from the running job ---------------------------------------------------
    def set_stage(self, job: ResumeJob, stage: str) -> None:
        if job.stage != stage:
            job.stage = stage
            self._touch(job)

    def set_partial(self, job: ResumeJob, partial: dict[str, Any]) -> None:
        job.partial, job.partial_seq = partial, job.partial_seq + 1
        self._touch(job)

    def set_result(self, job: ResumeJob, result: dict[str, Any]) -> None:
        job.result, job.partial = result, None
        self._touch(job)

    def set_sql(self, job: ResumeJob, sql: dict[str, Any] | None) -> None:
        job.sql = sql
        self._touch(job)

    # --- lifecycle ------------------------------------------------------------------------
    def submit(
        self,
        work: WorkFn,
        *,
        file_name: str,
        owner: str | None,
        save_requested: bool,
        cleanup: Callable[[], None] | None = None,
    ) -> ResumeJob:
        """Queue ``work(job)``. ``cleanup`` runs when the job ends however it ends (e.g. deletes the upload)."""
        self._purge()
        if self.pending_count() >= self.max_pending:
            if cleanup:
                cleanup()
            raise ResumeJobQueueFullError(
                f"{self.max_pending} resumes are already waiting. Please try again in a few minutes."
            )
        job = ResumeJob(id=uuid.uuid4().hex, file_name=file_name, owner=owner, save_requested=save_requested)
        self._jobs[job.id] = job
        task = asyncio.get_running_loop().create_task(self._run(job, work, cleanup))
        self._tasks[job.id] = task
        task.add_done_callback(lambda _t, jid=job.id: self._tasks.pop(jid, None))
        self._touch(job)  # queue positions of the others are unchanged, but followers see the new job
        return job

    async def _run(self, job: ResumeJob, work: WorkFn, cleanup: Callable[[], None] | None) -> None:
        slot, _ = self._prims()
        try:
            async with slot:
                job.status, job.started_at = "running", time.time()
                self.set_stage(job, "starting")
                await work(job)
            job.status = "done"
            job.stage = "done"
        except asyncio.CancelledError:
            job.status, job.stage = "cancelled", "cancelled"
            job.error = {"code": "CANCELLED", "message": "The upload was cancelled.", "status": 499, "stage": job.stage}
        except LegalBotError as exc:
            job.status = "failed"
            job.error = {**exc.to_dict(), "status": exc.status_code, "stage": job.stage}
            logger.warning("Resume job %s failed at %s: %s", job.id, job.stage, exc.message)
        except Exception:
            logger.exception("Resume job %s failed unexpectedly at %s", job.id, job.stage)
            job.status = "failed"
            job.error = {
                "code": "INTERNAL_ERROR",
                "message": "Unexpected error while reading the resume.",
                "status": 500,
                "stage": job.stage,
            }
        finally:
            job.finished_at = time.time()
            job.partial = None
            if cleanup:
                try:
                    cleanup()
                except Exception:  # pragma: no cover - best effort
                    logger.warning("Resume job %s cleanup failed", job.id, exc_info=True)
            self._touch(job)

    async def wait(self, job: ResumeJob) -> None:
        """Return when the job has ended. Cancelling the caller cancels the job too."""
        task = self._tasks.get(job.id)
        if task is None or task.done():
            return
        try:
            await asyncio.wait({task})
        except asyncio.CancelledError:
            task.cancel()
            raise

    def cancel(self, job_id: str, owner: str | None) -> ResumeJob:
        job = self.get(job_id, owner)
        task = self._tasks.get(job.id)
        if task is not None and not task.done():
            task.cancel()
        return job

    # --- reading ----------------------------------------------------------------------------
    def get(self, job_id: str, owner: str | None) -> ResumeJob:
        self._purge()
        job = self._jobs.get(job_id)
        # Someone else's job is reported as missing: a job id is not a way into another admin's data.
        if job is None or (job.owner is not None and job.owner != owner):
            raise ResumeJobNotFoundError("No such resume job (it may have expired). Please upload the resume again.")
        return job

    def pending_count(self) -> int:
        return sum(1 for j in self._jobs.values() if not j.finished)

    def ahead_of(self, job: ResumeJob) -> int:
        """How many jobs run before this one starts (0 once it runs)."""
        if job.status != "queued":
            return 0
        return sum(
            1
            for j in self._jobs.values()
            if j.id != job.id and (j.status == "running" or (j.status == "queued" and j.created_at <= job.created_at))
        )

    def snapshot(self, job: ResumeJob) -> dict[str, Any]:
        end = job.finished_at or time.time()
        return {
            "job_id": job.id,
            "file_name": job.file_name,
            "status": job.status,
            "stage": job.stage,
            "ahead": self.ahead_of(job),
            "save_requested": job.save_requested,
            "created_at": job.created_at,
            "finished_at": job.finished_at,
            "seconds": round(end - job.created_at, 2),
            # While the model writes: the fields finished so far; afterwards: the full profile.
            "partial": job.result is None and job.partial is not None,
            "profile": job.result if job.result is not None else job.partial,
            "sql": job.sql,
            "error": job.error,
        }

    async def follow(self, job: ResumeJob, *, heartbeat_s: float = 15.0) -> AsyncIterator[tuple[str, dict[str, Any]] | None]:
        """Events for one job, starting from its current state: ``stage``, ``partial``, ``result``,
        ``saved`` and ``error``; ends when the job ends. ``None`` means "nothing new" (a heartbeat)."""
        _, changed = self._prims()
        sent_stage: tuple[str, int] | None = None
        sent_result = sent_sql = sent_error = False
        partial_seq = 0
        seen = -1
        while True:
            if job.version == seen:
                async with changed:
                    try:
                        await asyncio.wait_for(changed.wait_for(lambda: job.version != seen), heartbeat_s)
                    except TimeoutError:
                        yield None
                        continue
            seen = job.version
            stage = (job.stage, self.ahead_of(job))
            if stage != sent_stage and job.stage not in _FINISHED:
                sent_stage = stage
                yield "stage", {"stage": stage[0], "ahead": stage[1]}
            if job.result is None and job.partial is not None and job.partial_seq != partial_seq:
                partial_seq = job.partial_seq
                yield "partial", job.partial
            if job.result is not None and not sent_result:
                sent_result = True
                yield "result", job.result
            if job.sql is not None and not sent_sql:
                sent_sql = True
                yield "saved", {"_sql": job.sql}
            if job.error is not None and not sent_error:
                sent_error = True
                yield "error", job.error
            if job.finished:
                return

    def _purge(self) -> None:
        now = time.time()
        for jid in [j.id for j in self._jobs.values() if j.finished and j.finished_at and now - j.finished_at > self.keep_seconds]:
            self._jobs.pop(jid, None)
