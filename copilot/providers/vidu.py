from __future__ import annotations

from .base import GenRequest, GenStatus, GenTask, Provider, ProviderError
from .http import request


class ViduProvider(Provider):
    key = "vidu"
    label = "Vidu"
    env_vars = ("VIDU_API_KEY",)
    default_base_url = "https://api.vidu.cn"

    def _headers(self) -> dict:
        return {"Authorization": f"Token {self.credentials['VIDU_API_KEY']}"}

    def submit(self, model_id: str, req: GenRequest) -> GenTask:
        body: dict = {
            "model": model_id,
            "prompt": req.prompt,
            "duration": int(req.duration_sec),
            "resolution": req.resolution,
            "audio": bool(req.generate_audio),
        }
        if req.first_frame_url:
            body["images"] = [req.first_frame_url]
            endpoint = "img2video"
        else:
            if "q4" in model_id.lower():
                raise ProviderError(f"vidu: {model_id} 只支持图生视频，镜头需要 first_frame（或换用支持文生视频的模型）")
            body["aspect_ratio"] = req.aspect_ratio
            endpoint = "text2video"
        # creates: this request makes a task that is billed, so it is never sent twice.
        data = request("POST", f"{self.base_url}/ent/v2/{endpoint}", self._headers(), body, creates=True)
        task_id = data.get("task_id")
        if not task_id:
            raise ProviderError(f"vidu: no task id in response: {data}")
        # Both endpoints are asked about at the same place, so the endpoint need not travel.
        return GenTask(task_id=task_id, provider=self.key, model_id=model_id, raw=data)

    def poll(self, task: GenTask) -> GenStatus:
        data = request("GET", f"{self.base_url}/ent/v2/tasks/{task.task_id}/creations", self._headers())
        state = str(data.get("state") or "")
        if state == "success":
            creations = data.get("creations") or []
            return GenStatus("succeeded", video_url=creations[0].get("url", "") if creations else "", raw=data)
        if state == "failed":
            return GenStatus("failed", error=data.get("err_code") or "task failed", raw=data)
        return GenStatus("running", raw=data)
