from __future__ import annotations

from .base import GenRequest, GenStatus, GenTask, Provider, ProviderError
from .http import request


class SeedanceProvider(Provider):
    key = "seedance"
    label = "Seedance（火山方舟）"
    env_vars = ("ARK_API_KEY",)
    default_base_url = "https://ark.cn-beijing.volces.com/api/v3"

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.credentials['ARK_API_KEY']}"}

    def submit(self, model_id: str, req: GenRequest) -> GenTask:
        content: list[dict] = [{"type": "text", "text": req.prompt}]
        if req.first_frame_url:
            content.append(
                {"type": "image_url", "image_url": {"url": req.first_frame_url}, "role": "first_frame"}
            )
        body: dict = {
            "model": model_id,
            "content": content,
            "duration": int(req.duration_sec),
            "resolution": req.resolution,
            "ratio": req.aspect_ratio,
            "generate_audio": bool(req.generate_audio),
            "watermark": False,
        }
        if req.seed is not None:
            body["seed"] = int(req.seed)
        # creates: this request makes a task that is billed, so it is never sent twice.
        data = request("POST", f"{self.base_url}/contents/generations/tasks", self._headers(), body, creates=True)
        task_id = data.get("id")
        if not task_id:
            raise ProviderError(f"seedance: no task id in response: {data}")
        return GenTask(task_id=task_id, provider=self.key, model_id=model_id, raw=data)

    def poll(self, task: GenTask) -> GenStatus:
        data = request("GET", f"{self.base_url}/contents/generations/tasks/{task.task_id}", self._headers())
        status = str(data.get("status") or "")
        if status == "succeeded":
            url = ""
            for item in data.get("content") or []:
                if item.get("type") == "video_url":
                    url = item.get("video_url", {}).get("url", "")
            return GenStatus("succeeded", video_url=url, raw=data)
        if status == "failed":
            error = data.get("error") or {}
            message = error.get("message") if isinstance(error, dict) else str(error)
            return GenStatus("failed", error=message or "task failed", raw=data)
        return GenStatus("running", raw=data)
