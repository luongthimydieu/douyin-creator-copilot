from __future__ import annotations

from dataclasses import dataclass, field


class ProviderError(Exception):
    def __init__(self, message: str, retryable: bool = False, status: int | None = None):
        super().__init__(message)
        self.retryable = retryable
        self.status = status


class AuthError(ProviderError):
    pass


@dataclass
class GenRequest:
    prompt: str
    duration_sec: int
    resolution: str
    aspect_ratio: str = "9:16"
    first_frame_url: str = ""
    seed: int | None = None
    generate_audio: bool = False


@dataclass
class GenTask:
    task_id: str
    provider: str
    model_id: str
    # How the task was created, when the platform has more than one way and the way decides
    # where the task is asked about later (Kling: "text2video" or "image2video"). It is kept on
    # the task so that a run can rebuild a task from what it wrote down and still ask correctly.
    kind: str = ""
    raw: dict = field(default_factory=dict)


@dataclass
class GenStatus:
    # "running", "succeeded" or "failed". An adapter maps what the platform says onto one of
    # these three. Only the end states it knows for certain are named; anything else is
    # "running", and a task that never reaches an end is stopped by the run's timeout.
    state: str
    video_url: str = ""
    error: str = ""
    raw: dict = field(default_factory=dict)


class Provider:
    key = "base"
    label = "Base"
    env_vars: tuple[str, ...] = ()
    default_base_url = ""

    def __init__(self, credentials: dict[str, str] | None = None, base_url: str | None = None):
        self.credentials = dict(credentials or {})
        self.base_url = (base_url or self.default_base_url).rstrip("/")

    def missing_credentials(self) -> list[str]:
        return [name for name in self.env_vars if not self.credentials.get(name)]

    def is_configured(self) -> bool:
        return not self.missing_credentials()

    def submit(self, model_id: str, request: GenRequest) -> GenTask:
        raise NotImplementedError

    def poll(self, task: GenTask) -> GenStatus:
        raise NotImplementedError

    def download(self, url: str, dest, timeout: int = 600) -> int:
        from .http import download

        return download(url, dest, timeout=timeout)
