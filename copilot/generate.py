from __future__ import annotations

import json
import math
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .providers import AuthError, GenRequest, GenTask, Provider, ProviderError
from .providers import create as create_provider
from .providers.http import sha256_file, sha256_text

Log = Callable[[str], None]


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def parse_shots(spec: str | None) -> set[int] | None:
    if not spec:
        return None
    selected: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            selected.update(range(int(lo), int(hi) + 1))
        else:
            selected.add(int(part))
    return selected


@dataclass
class ModelSpec:
    key: str
    label: str
    provider: str
    model_id: str
    durations: tuple[int, int]
    resolutions: list[str]
    api_resolution: dict[str, str]
    requires_image: bool
    prices: dict[str, float]

    @classmethod
    def from_pricing(cls, key: str, pricing: dict) -> "ModelSpec":
        models = pricing.get("models", {})
        if key not in models:
            raise ValueError(f"unknown model: {key}; choose from {', '.join(models)}")
        spec = models[key]
        lo, hi = spec.get("durations", [4, 15])
        return cls(
            key=key,
            label=spec.get("label", key),
            provider=spec.get("provider", "manual"),
            model_id=spec.get("model_id", ""),
            durations=(int(lo), int(hi)),
            resolutions=list(spec.get("resolutions", list(spec.get("prices_cny_per_sec", {})))),
            api_resolution=dict(spec.get("api_resolution", {})),
            requires_image=bool(spec.get("requires_image", False)),
            prices=dict(spec.get("prices_cny_per_sec", {})),
        )

    def fit_duration(self, seconds: float) -> tuple[int, str]:
        lo, hi = self.durations
        n = max(1, int(math.ceil(float(seconds))))
        note = ""
        if n < lo:
            note = f"镜头 {seconds:g}s 低于模型下限，按 {lo}s 生成"
            n = lo
        elif n > hi:
            note = f"镜头 {seconds:g}s 超过模型上限，按 {hi}s 生成"
            n = hi
        return n, note

    def fit_resolution(self, resolution: str) -> str:
        if resolution not in self.resolutions:
            raise ValueError(f"{self.label} 不支持 {resolution}，可选：{', '.join(self.resolutions)}")
        return self.api_resolution.get(resolution, resolution)

    def price(self, resolution: str) -> float:
        if resolution not in self.prices:
            raise ValueError(f"{self.label} 没有配置 {resolution} 的价格（config/pricing.json）")
        return float(self.prices[resolution])


@dataclass
class PlannedShot:
    seq: int
    prompt: str
    first_frame: str
    beat: str
    model: ModelSpec
    requested_sec: float
    generated_sec: int
    resolution: str
    cost_cny: float
    action: str
    reason: str = ""
    notes: list[str] = field(default_factory=list)


SKIP_REASONS = {
    "skip_generated": "已生成（--force 可重做）",
    "skip_no_prompt": "没有提示词",
    "skip_manual": "模型无 API，只能端内生成",
    "skip_requires_image": "模型需要首帧图，镜头未提供 first_frame",
}


def plan(
    shots: list[dict],
    pricing: dict,
    *,
    model_key: str | None = None,
    resolution: str | None = None,
    selected: set[int] | None = None,
    force: bool = False,
    manifest: dict | None = None,
) -> list[PlannedShot]:
    settings = pricing.get("generate", {})
    default_model = model_key or settings.get("default_model")
    resolution = resolution or settings.get("default_resolution", "720p")
    entries = (manifest or {}).get("shots", {})
    result: list[PlannedShot] = []

    for shot in shots:
        seq = int(shot["seq"])
        if selected and seq not in selected:
            continue
        prompt = str(shot.get("prompt") or "").strip()
        if not prompt:
            model = ModelSpec.from_pricing(default_model, pricing)
            result.append(PlannedShot(seq, prompt, "", "", model, 0, 0, resolution, 0.0, "skip_no_prompt", SKIP_REASONS["skip_no_prompt"]))
            continue

        notes: list[str] = []
        key = model_key or str(shot.get("model") or "").strip() or default_model
        if key not in pricing.get("models", {}):
            notes.append(f"镜头指定的模型 {key} 不存在，回退到 {default_model}")
            key = default_model
        model = ModelSpec.from_pricing(key, pricing)
        requested = float(shot.get("duration_sec") or 0)
        generated, note = model.fit_duration(requested)
        if note:
            notes.append(note)
        shot_resolution = resolution
        try:
            price = model.price(shot_resolution)
        except ValueError:
            shot_resolution = model.resolutions[0]
            price = model.price(shot_resolution)
            notes.append(f"{model.label} 不支持 {resolution}，按 {shot_resolution} 计")
        cost = round(generated * price, 2)
        first_frame = str(shot.get("first_frame") or shot.get("image") or "").strip()

        entry = entries.get(str(seq), {})
        if entry.get("status") == "generated" and not force:
            action, reason = "skip_generated", SKIP_REASONS["skip_generated"]
        elif model.provider == "manual":
            action, reason = "skip_manual", SKIP_REASONS["skip_manual"]
        elif model.requires_image and not first_frame:
            action, reason = "skip_requires_image", SKIP_REASONS["skip_requires_image"]
        else:
            action, reason = "generate", ""
        result.append(
            PlannedShot(seq, prompt, first_frame, str(shot.get("beat") or ""), model, requested, generated, shot_resolution, cost, action, reason, notes)
        )
    return result


def load_manifest(path: Path, slug: str) -> dict:
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    return {"episode": slug, "created_at": now_iso(), "updated_at": now_iso(), "shots": {}}


def save_manifest(path: Path, manifest: dict) -> None:
    manifest["updated_at"] = now_iso()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _record_prompt(entry: dict, prompt: str) -> int:
    digest = sha256_text(prompt)
    history = entry.setdefault("prompt_history", [])
    if not history or history[-1]["sha"] != digest:
        history.append({"version": len(history) + 1, "prompt": prompt, "sha": digest, "at": now_iso()})
    entry["prompt"] = prompt
    entry["prompt_sha"] = digest
    entry["prompt_version"] = history[-1]["version"]
    return entry["prompt_version"]


def _archive_previous(assets_dir: Path, seq: int, entry: dict) -> None:
    current = assets_dir / f"shot-{seq:02d}.mp4"
    if current.exists() and entry.get("file"):
        version = entry.get("prompt_version") or 0
        target = assets_dir / f"shot-{seq:02d}.v{version}.mp4"
        if not target.exists():
            current.replace(target)


def run(
    episode: dict,
    shots: list[dict],
    *,
    pricing: dict,
    episode_dir: Path,
    model_key: str | None = None,
    resolution: str | None = None,
    selected: set[int] | None = None,
    force: bool = False,
    dry_run: bool = False,
    max_cost: float | None = None,
    retries: int | None = None,
    poll_interval: float | None = None,
    timeout: float | None = None,
    with_audio: bool = False,
    provider_factory: Callable[[str], Provider] | None = None,
    log: Log = print,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
) -> dict:
    settings = pricing.get("generate", {})
    max_cost = settings.get("max_cost_per_run_cny") if max_cost is None else max_cost
    retries = int(settings.get("max_retries", 2)) if retries is None else retries
    poll_interval = float(settings.get("poll_interval_sec", 15)) if poll_interval is None else poll_interval
    timeout = float(settings.get("timeout_sec", 1800)) if timeout is None else timeout

    assets_dir = Path(episode_dir) / "assets"
    manifest_path = Path(episode_dir) / "assets.json"
    manifest = load_manifest(manifest_path, episode.get("slug", ""))
    planned = plan(shots, pricing, model_key=model_key, resolution=resolution, selected=selected, force=force, manifest=manifest)

    summary: dict = {
        "episode": episode.get("slug", ""),
        "manifest": str(manifest_path),
        "assets_dir": str(assets_dir),
        "planned": len(planned),
        "submitted": 0,
        "resumed": 0,
        "generated": 0,
        "failed": 0,
        "pending": 0,
        "skipped": {},
        "cost_cny": 0.0,
        "results": [],
    }
    for item in planned:
        if item.action != "generate":
            summary["skipped"][item.action] = summary["skipped"].get(item.action, 0) + 1
    to_generate = [item for item in planned if item.action == "generate"]

    factory = provider_factory or (lambda provider_key: create_provider(provider_key))
    providers: dict[str, Provider] = {}
    for item in to_generate:
        if item.model.provider not in providers:
            providers[item.model.provider] = factory(item.model.provider)

    missing = sorted({name for p in providers.values() for name in p.missing_credentials()})
    if missing and not dry_run:
        raise AuthError("缺少密钥环境变量：" + ", ".join(missing) + "（参考 .env.example）")

    for item in planned:
        summary["results"].append(
            {
                "seq": item.seq,
                "action": item.action,
                "reason": item.reason,
                "model": item.model.key,
                "resolution": item.resolution,
                "requested_sec": item.requested_sec,
                "generated_sec": item.generated_sec,
                "cost_cny": item.cost_cny,
                "notes": item.notes,
            }
        )

    spent = round(sum(float(e.get("cost_cny") or 0) for e in manifest["shots"].values() if e.get("status") == "generated"), 2)
    reserved = 0.0
    pending: dict[int, tuple[PlannedShot, GenTask, Provider]] = {}

    for item in to_generate:
        entry = manifest["shots"].setdefault(str(item.seq), {})
        provider = providers[item.model.provider]
        version = _record_prompt(entry, item.prompt)
        entry.update(
            {
                "seq": item.seq,
                "beat": item.beat,
                "model": item.model.key,
                "model_label": item.model.label,
                "model_id": item.model.model_id,
                "provider": item.model.provider,
                "resolution": item.resolution,
                "requested_sec": item.requested_sec,
                "generated_sec": item.generated_sec,
                "price_per_sec_cny": item.model.price(item.resolution),
                "cost_cny": item.cost_cny,
            }
        )

        if entry.get("task_id") and entry.get("status") in ("submitted", "running", "pending") and not force:
            task = GenTask(task_id=entry["task_id"], provider=item.model.provider, model_id=item.model.model_id)
            pending[item.seq] = (item, task, provider)
            entry["status"] = "running"
            summary["resumed"] += 1
            log(f"[{item.seq:>2}] 恢复轮询 task {task.task_id}")
            continue

        if max_cost is not None and spent + reserved + item.cost_cny > float(max_cost):
            entry["status"] = "skipped"
            entry["error"] = f"超出本次预算上限 {max_cost} 元"
            summary["skipped"]["skip_budget"] = summary["skipped"].get("skip_budget", 0) + 1
            for row in summary["results"]:
                if row["seq"] == item.seq:
                    row["action"], row["reason"] = "skip_budget", entry["error"]
            log(f"[{item.seq:>2}] 跳过：{entry['error']}")
            continue

        request = GenRequest(
            prompt=item.prompt,
            duration_sec=item.generated_sec,
            resolution=item.model.fit_resolution(item.resolution),
            aspect_ratio=str(episode.get("aspect_ratio") or "9:16"),
            first_frame_url=item.first_frame,
            generate_audio=with_audio,
        )
        try:
            task = provider.submit(item.model.model_id, request)
        except ProviderError as exc:
            entry["status"] = "failed"
            entry["error"] = str(exc)
            entry["attempts"] = int(entry.get("attempts", 0)) + 1
            summary["failed"] += 1
            log(f"[{item.seq:>2}] 提交失败：{exc}")
            continue

        reserved += item.cost_cny
        entry.update(
            {
                "status": "submitted",
                "task_id": task.task_id,
                "submitted_at": now_iso(),
                "attempts": int(entry.get("attempts", 0)) + 1,
                "error": "",
            }
        )
        pending[item.seq] = (item, task, provider)
        summary["submitted"] += 1
        log(f"[{item.seq:>2}] 已提交 {item.model.label} {item.generated_sec}s {item.resolution} ≈ ¥{item.cost_cny:.2f} ({task.task_id})")

    save_manifest(manifest_path, manifest)

    deadline = clock() + float(timeout)
    while pending:
        for seq in list(pending):
            item, task, provider = pending[seq]
            entry = manifest["shots"][str(seq)]
            try:
                status = provider.poll(task)
            except ProviderError as exc:
                entry["error"] = str(exc)
                log(f"[{seq:>2}] 轮询出错（稍后重试）：{exc}")
                continue
            if status.state == "running":
                entry["status"] = "running"
                continue
            if status.state == "succeeded":
                try:
                    _archive_previous(assets_dir, seq, entry)
                    dest = assets_dir / f"shot-{seq:02d}.mp4"
                    size = provider.download(status.video_url, dest)
                except ProviderError as exc:
                    entry["status"] = "failed"
                    entry["error"] = f"下载失败：{exc}"
                    summary["failed"] += 1
                    reserved -= item.cost_cny
                    log(f"[{seq:>2}] 下载失败：{exc}")
                    del pending[seq]
                    continue
                entry.update(
                    {
                        "status": "generated",
                        "file": dest.relative_to(Path(episode_dir).parent).as_posix() if dest.is_relative_to(Path(episode_dir).parent) else dest.as_posix(),
                        "bytes": size,
                        "sha256": sha256_file(dest),
                        "url": status.video_url,
                        "generated_at": now_iso(),
                        "error": "",
                    }
                )
                spent = round(spent + item.cost_cny, 2)
                reserved = round(reserved - item.cost_cny, 2)
                summary["generated"] += 1
                del pending[seq]
                log(f"[{seq:>2}] 完成 {size / 1e6:.1f} MB → {dest.name}")
                save_manifest(manifest_path, manifest)
                continue
            attempts = int(entry.get("attempts", 0))
            if attempts <= retries:
                reserved = round(reserved - item.cost_cny, 2)
                request = GenRequest(
                    prompt=item.prompt,
                    duration_sec=item.generated_sec,
                    resolution=item.model.fit_resolution(item.resolution),
                    aspect_ratio=str(episode.get("aspect_ratio") or "9:16"),
                    first_frame_url=item.first_frame,
                    generate_audio=with_audio,
                )
                try:
                    new_task = provider.submit(item.model.model_id, request)
                except ProviderError as exc:
                    entry["status"] = "failed"
                    entry["error"] = str(exc)
                    summary["failed"] += 1
                    del pending[seq]
                    log(f"[{seq:>2}] 重试提交失败：{exc}")
                    continue
                reserved += item.cost_cny
                entry.update(
                    {
                        "status": "submitted",
                        "task_id": new_task.task_id,
                        "attempts": attempts + 1,
                        "error": f"第 {attempts} 次失败：{status.error}",
                        "submitted_at": now_iso(),
                    }
                )
                pending[seq] = (item, new_task, provider)
                log(f"[{seq:>2}] 失败（{status.error}），第 {attempts + 1} 次提交 {new_task.task_id}")
                save_manifest(manifest_path, manifest)
            else:
                entry["status"] = "failed"
                entry["error"] = status.error or "task failed"
                reserved = round(reserved - item.cost_cny, 2)
                summary["failed"] += 1
                del pending[seq]
                log(f"[{seq:>2}] 失败：{entry['error']}（已重试 {retries} 次）")
                save_manifest(manifest_path, manifest)
        if not pending:
            break
        if clock() >= deadline:
            for seq, (item, _, _) in pending.items():
                manifest["shots"][str(seq)]["status"] = "pending"
                summary["pending"] += 1
                log(f"[{seq:>2}] 等待超时，保留 task_id，下次运行会继续轮询")
            break
        sleep(poll_interval)

    summary["cost_cny"] = spent
    save_manifest(manifest_path, manifest)
    return summary


def format_plan(planned: list[PlannedShot]) -> str:
    lines = [f"{'#':>3} {'模型':<18}{'分辨率':<7}{'镜头':>5}{'生成':>5}{'预估':>9}  动作"]
    for item in planned:
        action = item.action if item.action == "generate" else item.reason
        lines.append(
            f"{item.seq:>3} {item.model.label:<18}{item.resolution:<7}{item.requested_sec:>5.1f}{item.generated_sec:>5}"
            f"{item.cost_cny:>9.2f}  {action}"
        )
        for note in item.notes:
            lines.append(f"      · {note}")
    total = sum(item.cost_cny for item in planned if item.action == "generate")
    lines.append(f"\n合计 {sum(1 for i in planned if i.action == 'generate')} 个镜头，预估 ¥{total:.2f}")
    return "\n".join(lines)
