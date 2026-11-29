from __future__ import annotations

import threading
import time
import uuid
from dataclasses import dataclass, field
from typing import Callable


class JobCancelled(Exception):
    pass


@dataclass
class Job:
    id: str
    slug: str
    kind: str
    options: dict = field(default_factory=dict)
    status: str = "queued"
    log: list[str] = field(default_factory=list)
    started_at: float = 0.0
    finished_at: float = 0.0
    summary: dict = field(default_factory=dict)
    error: str = ""
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def to_dict(self, log_tail: int = 300) -> dict:
        return {
            "id": self.id,
            "slug": self.slug,
            "kind": self.kind,
            "options": self.options,
            "status": self.status,
            "log": self.log[-log_tail:],
            "log_lines": len(self.log),
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "summary": self.summary,
            "error": self.error,
        }


class JobManager:
    def __init__(self, max_log: int = 2000):
        self._jobs: dict[str, Job] = {}
        self._active: dict[str, str] = {}
        self._lock = threading.Lock()
        self.max_log = max_log

    def start(self, slug: str, kind: str, options: dict, fn_factory: Callable[[Job], Callable[[], dict]]) -> Job:
        with self._lock:
            active = self._jobs.get(self._active.get(slug, ""))
            if active and active.status in ("queued", "running"):
                raise ValueError(f"这个剧集已有任务在跑（{active.kind} {active.id}），等它结束或先取消")
            job = Job(id=uuid.uuid4().hex[:10], slug=slug, kind=kind, options=options)
            self._jobs[job.id] = job
            self._active[slug] = job.id
        threading.Thread(target=self._run, args=(job, fn_factory(job)), daemon=True).start()
        return job

    def _log(self, job: Job) -> Callable[[str], None]:
        def log(message: str) -> None:
            if job.cancel_event.is_set():
                raise JobCancelled("用户取消")
            job.log.append(f"{time.strftime('%H:%M:%S')} {message}")
            if len(job.log) > self.max_log:
                del job.log[: len(job.log) - self.max_log]

        return log

    def _run(self, job: Job, fn: Callable[[], dict]) -> None:
        job.status = "running"
        job.started_at = time.time()
        try:
            job.summary = fn()
            job.status = "done"
        except JobCancelled:
            job.status = "cancelled"
            job.log.append("已取消；已提交的任务在平台侧继续生成，下次运行会接着轮询结果")
        except Exception as exc:
            job.status = "failed"
            job.error = str(exc)
            job.log.append(f"错误: {exc}")
        finally:
            job.finished_at = time.time()
            with self._lock:
                if self._active.get(job.slug) == job.id:
                    self._active.pop(job.slug, None)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def latest(self, slug: str) -> Job | None:
        jobs = [j for j in self._jobs.values() if j.slug == slug]
        return max(jobs, key=lambda j: j.started_at) if jobs else None

    def active_for(self, slug: str) -> Job | None:
        job = self._jobs.get(self._active.get(slug, ""))
        return job if job and job.status in ("queued", "running") else None

    def cancel(self, job_id: str) -> bool:
        job = self._jobs.get(job_id)
        if not job or job.status not in ("queued", "running"):
            return False
        job.cancel_event.set()
        return True
