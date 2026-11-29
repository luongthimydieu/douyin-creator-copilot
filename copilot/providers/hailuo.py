from __future__ import annotations

from .base import GenRequest, GenStatus, GenTask, Provider
from .http import request


class HailuoProvider(Provider):
    key = "hailuo"
    label = "海螺（MiniMax-H3）"
    env_vars = ("MINIMAX_API_KEY",)
    default_base_url = "https://api.minimaxi.com"

    def _headers(self) -> dict:
        return {"Authorization": f"Bearer {self.credentials['MINIMAX_API_KEY']}"}

    def submit(self, model_id: str, req: GenRequest) -> GenTask:
        content: list[dict] = [{"type": "text", "text": req.prompt}]
        if req.first_frame_url:
            content.append(
                {"type": "image_url", "image_url": {"url": req.first_frame_url}, "role": "first_frame"}
            )
        body = {
            "model": model_id,
            "content": content,
            "duration": int(req.duration_sec),
            "resolution": req.resolution,
            "generate_audio": bool(req.generate_audio),
        }
        if req.first_frame_url:
            body["ratio"] = "adaptive"
        else:
            body["ratio"] = req.aspect_ratio
        data = request("POST", f"{self.base_url}/v2/video_generation", self._headers(), body)
        task_id = data.get("task_id")
        if not task_id:
            base = data.get("base_resp") or {}
            raise RuntimeError(f"hailuo: no task id: {base.get('status_code')} {base.get('status_msg')}")
        return GenTask(task_id=task_id, provider=self.key, model_id=model_id, raw=data)

    def poll(self, task: GenTask) -> GenStatus:
        data = request("GET", f"{self.base_url}/v2/query/video_generation/{task.task_id}", self._headers())
        info = data.get("task") or {}
        status = str(info.get("status") or "")
        if status == "succeeded":
            return GenStatus("succeeded", video_url=(info.get("content") or {}).get("url", ""), raw=data)
        if status in ("failed", "cancelled"):
            error = info.get("error") or {}
            message = error.get("message") if isinstance(error, dict) else str(error)
            return GenStatus("failed", error=message or status, raw=data)
        return GenStatus("running", raw=data)
