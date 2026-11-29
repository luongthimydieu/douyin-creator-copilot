from __future__ import annotations

from pathlib import Path

from .base import GenRequest, GenStatus, GenTask, Provider

PLACEHOLDER = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00moovmock-provider-placeholder"


class MockProvider(Provider):
    """Offline provider: succeeds immediately and writes a placeholder file.

    fail_times makes the first N polls return ``failed`` so retry logic can be exercised.
    """

    key = "mock"
    label = "Mock（离线测试）"
    env_vars = ()
    default_base_url = "mock://"

    def __init__(self, credentials: dict[str, str] | None = None, base_url: str | None = None):
        super().__init__(credentials, base_url)
        self.fail_times = int(self.credentials.get("fail_times", "0"))
        self.submits = 0
        self.polls = 0

    def submit(self, model_id: str, req: GenRequest) -> GenTask:
        self.submits += 1
        return GenTask(task_id=f"mock-{self.submits}", provider=self.key, model_id=model_id)

    def poll(self, task: GenTask) -> GenStatus:
        self.polls += 1
        if self.polls <= self.fail_times:
            return GenStatus("failed", error="mock failure")
        return GenStatus("succeeded", video_url=f"mock://{task.task_id}.mp4")

    def download(self, url: str, dest, timeout: int = 600) -> int:
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(PLACEHOLDER)
        return len(PLACEHOLDER)
