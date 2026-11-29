from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time

from .base import GenRequest, GenStatus, GenTask, Provider, ProviderError
from .http import request


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def sign_jwt(access_key: str, secret_key: str, ttl_sec: int = 1800) -> str:
    now = int(time.time())
    header = _b64url(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    payload = _b64url(
        json.dumps({"iss": access_key, "exp": now + ttl_sec, "nbf": now - 5}, separators=(",", ":")).encode()
    )
    signature = _b64url(hmac.new(secret_key.encode(), f"{header}.{payload}".encode(), hashlib.sha256).digest())
    return f"{header}.{payload}.{signature}"


class KlingProvider(Provider):
    key = "kling"
    label = "可灵"
    env_vars = ("KLING_ACCESS_KEY", "KLING_SECRET_KEY")
    default_base_url = "https://api.klingai.com/v1"

    def _headers(self) -> dict:
        token = sign_jwt(self.credentials["KLING_ACCESS_KEY"], self.credentials["KLING_SECRET_KEY"])
        return {"Authorization": f"Bearer {token}"}

    def _mode(self, resolution: str) -> str:
        return "pro" if resolution.startswith("1080") else "std"

    def submit(self, model_id: str, req: GenRequest) -> GenTask:
        body: dict = {
            "model_name": model_id,
            "prompt": req.prompt,
            "duration": str(int(req.duration_sec)),
            "aspect_ratio": req.aspect_ratio,
            "resolution": req.resolution,
            "mode": self._mode(req.resolution),
            "enable_audio": bool(req.generate_audio),
        }
        if req.first_frame_url:
            body["image"] = req.first_frame_url
            endpoint = "image2video"
        else:
            endpoint = "text2video"
        # creates: this request makes a task that is billed, so it is never sent twice.
        data = request("POST", f"{self.base_url}/videos/{endpoint}", self._headers(), body, creates=True)
        if data.get("code") not in (0, None):
            raise ProviderError(f"kling: {data.get('code')} {data.get('message')}")
        task_id = (data.get("data") or {}).get("task_id")
        if not task_id:
            raise ProviderError(f"kling: no task id in response: {data}")
        # The endpoint decides where this task is asked about later, so it travels with the task.
        return GenTask(task_id=task_id, provider=self.key, model_id=model_id, kind=endpoint, raw=data)

    def poll(self, task: GenTask) -> GenStatus:
        endpoint = task.kind or task.raw.get("_endpoint", "text2video")
        data = request("GET", f"{self.base_url}/videos/{endpoint}/{task.task_id}", self._headers())
        payload = data.get("data") or {}
        status = str(payload.get("task_status") or "")
        if status == "succeed":
            videos = (payload.get("task_result") or {}).get("videos") or []
            return GenStatus("succeeded", video_url=videos[0].get("url", "") if videos else "", raw=data)
        if status == "failed":
            return GenStatus("failed", error=payload.get("task_status_msg") or "task failed", raw=data)
        # Everything else is taken as still running, as before. Which other words the platform
        # uses for its states is not known here (this adapter has not been run against the live
        # API), so none is guessed; a task that never finishes is ended by the run's timeout.
        return GenStatus("running", raw=data)
