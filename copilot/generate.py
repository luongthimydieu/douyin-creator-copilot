from __future__ import annotations

import json
import math
import os
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Callable

from .providers import AuthError, GenRequest, GenTask, Provider, ProviderError
from .providers import create as create_provider
from .providers.http import OutcomeUnknown, sha256_file, sha256_text

Log = Callable[[str], None]


class GenerationBusy(RuntimeError):
    """Another run is generating for this episode."""


def now_iso() -> str:
    return datetime.now().isoformat(timespec="seconds")


def parse_shots(spec: str | None) -> set[int] | None:
    """Turn a ``--shots`` value such as ``1-3,7`` into a set of shot numbers.

    None means every shot. Anything that is not a well-formed list of numbers is an error
    rather than an empty set: ``5-2`` used to come out empty, and empty meant every shot, so
    one reversed range generated the whole episode without a word.
    """
    if not spec:
        return None
    selected: set[int] = set()
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            try:
                start, end = int(lo.strip()), int(hi.strip())
            except ValueError:
                raise ValueError(f"--shots 的范围写得不对：{part!r}（应写成 1-3 这样的递增范围）") from None
            if start > end:
                raise ValueError(f"--shots 的范围写反了：{part!r}（起点 {start} 大于终点 {end}）")
            if start < 1:
                raise ValueError(f"--shots 的范围要从 1 开始：{part!r}")
            selected.update(range(start, end + 1))
        else:
            try:
                number = int(part)
            except ValueError:
                raise ValueError(f"--shots 的编号写得不对：{part!r}") from None
            if number < 1:
                raise ValueError(f"--shots 的编号要从 1 开始：{part!r}")
            selected.add(number)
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


class ManifestError(Exception):
    """The asset manifest cannot be read. ``path`` and ``detail`` say which file and why."""


def load_manifest(path: Path, slug: str) -> dict:
    """Read the asset manifest, or start an empty one if there is none yet.

    A manifest that cannot be parsed is reported as ``ManifestError`` with the file named.
    It used to come out as a JSON error wherever the file happened to be read, so one damaged
    file made every command on the episode fail, ``--dry-run`` included.
    """
    path = Path(path)
    if not path.exists():
        return {"episode": slug, "created_at": now_iso(), "updated_at": now_iso(), "shots": {}, "submissions": []}
    try:
        manifest = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ManifestError(f"资产清单读不了：{path}（{exc}）。可以把它改名备份后重新生成；已生成的视频文件不受影响") from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("shots"), dict):
        raise ManifestError(f"资产清单的格式不对：{path}（顶层应是一个对象，且带 shots 对象）")
    manifest.setdefault("submissions", [])
    manifest.setdefault("episode", slug)
    return manifest


def save_manifest(path: Path, manifest: dict) -> None:
    """Write the manifest so that it is either the old file or the new one, never half of either.

    The new content goes to a temporary file next to the target, which is then moved over it in
    one step. A run that is interrupted while writing leaves the previous manifest whole, with
    every task id it held.
    """
    manifest["updated_at"] = now_iso()
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(f".{path.name}.part")
    partial.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    partial.replace(path)


@contextmanager
def episode_lock(episode_dir: Path, on_busy=None):
    """Hold the episode's generation lock for the length of the ``with`` block.

    Two runs on one episode (the command line and the workbench, or two terminals) each read
    the manifest at the start and wrote it back at the end, so whichever finished second
    erased the other's entries: six clips were generated and paid for, and the manifest listed
    three. The lock is a file that is created exclusively and removed on the way out.
    ``on_busy`` is called with the path when another run holds it.
    """
    lock_path = Path(episode_dir) / "assets.lock"
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        handle = open(lock_path, "x", encoding="utf-8")
    except FileExistsError:
        age = time.time() - lock_path.stat().st_mtime
        if on_busy:
            on_busy(lock_path, age)
        raise GenerationBusy(f"这个剧集已经有一个生成任务在跑（锁文件 {lock_path}，{age / 60:.0f} 分钟前创建）。如果没有别的任务在跑，删掉这个文件再试") from None
    try:
        handle.write(json.dumps({"pid": os.getpid(), "at": now_iso()}))
        handle.close()
        yield lock_path
    finally:
        lock_path.unlink(missing_ok=True)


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


def manifest_cost(manifest: dict) -> dict:
    """What the episode has cost, by what was submitted rather than by what was downloaded.

    Every task that was sent counts, finished or not: that is the most a platform could have
    charged. A task marked ``uncertain`` (the request was sent and no answer came back) counts
    too, because it may have been accepted. Failed and retried attempts used to be counted as
    zero everywhere, including by the budget check.

    A shot records each of its submissions. A shot written before submissions were recorded has
    none, and its cost is read from the shot itself, so that an episode begun with an earlier
    version keeps counting what it spent.

    ``generated_cny`` is the part that produced a file.
    """
    per_shot: dict[str, float] = {}
    for seq, entry in manifest.get("shots", {}).items():
        submissions = entry.get("submissions") or []
        if submissions:
            total = sum(float(s.get("cost_cny") or 0) for s in submissions)
        elif entry.get("task_id") or entry.get("status") in ("generated", "failed", "download_failed", "uncertain"):
            total = float(entry.get("cost_cny") or 0)
        else:
            total = 0.0
        if total:
            per_shot[seq] = round(total, 2)
    generated = sum(float(e.get("cost_cny") or 0) for e in manifest.get("shots", {}).values() if e.get("status") == "generated")
    return {
        "submitted_cny": round(sum(per_shot.values()), 2),
        "generated_cny": round(generated, 2),
        "per_shot_cny": per_shot,
    }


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
    """Generate the shots of an episode that are ready to be generated.

    What this promises about money:

    * A task id is written to the manifest as soon as the platform returns it, not when the run
      ends. A run that is interrupted at any point keeps every task it started, and the next run
      continues those tasks instead of paying for them again.
    * A request that creates a task is never sent twice on this side. When such a request gets
      no answer the shot is marked ``uncertain`` and left for the user: it may have been
      accepted, and sending it again could bill it twice.
    * The budget is checked against every task ever submitted for the episode, including tasks
      left by an earlier run and retries, not only against the clips that were downloaded.
    * Only one run may work on an episode at a time.
    """
    settings = pricing.get("generate", {})
    max_cost = settings.get("max_cost_per_run_cny") if max_cost is None else max_cost
    retries = int(settings.get("max_retries", 2)) if retries is None else retries
    poll_interval = float(settings.get("poll_interval_sec", 15)) if poll_interval is None else poll_interval
    timeout = float(settings.get("timeout_sec", 1800)) if timeout is None else timeout

    assets_dir = Path(episode_dir) / "assets"
    manifest_path = Path(episode_dir) / "assets.json"
    # Read and plan before taking the lock, so that a damaged manifest or a bad range is
    # reported first and nothing is held.
    manifest = load_manifest(manifest_path, episode.get("slug", ""))
    planned = plan(shots, pricing, model_key=model_key, resolution=resolution, selected=selected, force=force, manifest=manifest)

    summary: dict = {
        "episode": episode.get("slug", ""),
        "manifest": str(manifest_path),
        "assets_dir": str(assets_dir),
        "planned": 0,
        "submitted": 0,
        "resumed": 0,
        "generated": 0,
        "failed": 0,
        "pending": 0,
        "uncertain": 0,
        "download_failed": 0,
        "skipped": {},
        "cost_cny": 0.0,
        "submitted_cost_cny": 0.0,
        "results": [],
    }

    def describe_plan() -> list[PlannedShot]:
        """Fill the summary's per-shot table from the current plan and return what is to be generated."""
        summary["planned"] = len(planned)
        summary["skipped"] = {}
        summary["results"] = []
        for item in planned:
            if item.action != "generate":
                summary["skipped"][item.action] = summary["skipped"].get(item.action, 0) + 1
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
        return [item for item in planned if item.action == "generate"]

    to_generate = describe_plan()

    factory = provider_factory or (lambda provider_key: create_provider(provider_key))
    providers: dict[str, Provider] = {}
    for item in to_generate:
        if item.model.provider not in providers:
            providers[item.model.provider] = factory(item.model.provider)
    missing = sorted({name for p in providers.values() for name in p.missing_credentials()})
    if missing and not dry_run:
        raise AuthError("缺少密钥环境变量：" + ", ".join(missing) + "（参考 .env.example）")

    cost = manifest_cost(manifest)
    summary["submitted_cost_cny"] = cost["submitted_cny"]
    if dry_run:
        return summary

    with episode_lock(episode_dir):
        # The manifest is read again under the lock, and the plan is made again from it: a run
        # that finished while this one was waiting for the lock may have generated some of the
        # shots, and submitting those again would pay for them twice.
        manifest = load_manifest(manifest_path, episode.get("slug", ""))
        planned = plan(shots, pricing, model_key=model_key, resolution=resolution, selected=selected, force=force, manifest=manifest)
        to_generate = describe_plan()
        needed = {item.model.provider for item in to_generate}
        for key in needed - set(providers):
            providers[key] = factory(key)
        return _generate(
            episode,
            to_generate,
            summary,
            manifest,
            manifest_path,
            assets_dir,
            providers,
            force,
            max_cost,
            retries,
            poll_interval,
            timeout,
            with_audio,
            log,
            sleep,
            clock,
        )


def _request_for(episode: dict, item: PlannedShot, with_audio: bool) -> GenRequest:
    return GenRequest(
        prompt=item.prompt,
        duration_sec=item.generated_sec,
        resolution=item.model.fit_resolution(item.resolution),
        aspect_ratio=str(episode.get("aspect_ratio") or "9:16"),
        first_frame_url=item.first_frame,
        generate_audio=with_audio,
    )


def _task_from(entry: dict, item: PlannedShot) -> GenTask:
    """Rebuild the task a shot is waiting on from what the manifest recorded."""
    return GenTask(
        task_id=str(entry.get("task_id") or ""),
        provider=str(entry.get("provider") or item.model.provider),
        model_id=str(entry.get("model_id") or item.model.model_id),
        kind=str(entry.get("task_kind") or ""),
    )


def _in_flight(entry: dict) -> bool:
    """The shot has a task that the platform may still be working on."""
    return bool(entry.get("task_id")) and entry.get("status") in ("submitted", "running", "pending")


def _generate(
    episode: dict,
    to_generate: list[PlannedShot],
    summary: dict,
    manifest: dict,
    manifest_path: Path,
    assets_dir: Path,
    providers: dict[str, Provider],
    force: bool,
    max_cost: float | None,
    retries: int,
    poll_interval: float,
    timeout: float,
    with_audio: bool,
    log: Log,
    sleep: Callable[[float], None],
    clock: Callable[[], float],
) -> dict:
    """Submit what must be submitted, then wait for it. The episode lock is held by the caller.

    ``force`` only matters for a shot whose last submission got no answer: without it the shot
    is left alone, with it the shot is submitted again because the user has checked on the
    platform. A task that is still running is picked up either way.
    """

    def save() -> None:
        save_manifest(manifest_path, manifest)

    def record(seq: int, entry: dict, task_id: str, cost: float, result: str = "submitted", detail: str = "") -> None:
        """Write one submission into the ledgers and onto the disk.

        Every submission counts against the budget, and the task id must survive even if the
        process dies on the next line, so the manifest is written here and not later.
        """
        item = {"task_id": task_id, "cost_cny": round(cost, 2), "at": now_iso(), "result": result}
        if detail:
            item["detail"] = detail
        entry.setdefault("submissions", []).append(dict(item))
        manifest["submissions"].append({"seq": seq, **item})
        save()

    def close(seq: int, task_id: str, result: str, detail: str = "") -> None:
        """Mark the newest open submission of a shot with how it ended."""
        for submission in reversed(manifest["shots"][str(seq)].get("submissions", [])):
            if submission["task_id"] == task_id and submission["result"] == "submitted":
                submission["result"] = result
                if detail:
                    submission["detail"] = detail
                break
        for submission in reversed(manifest["submissions"]):
            if submission.get("seq") == seq and submission["task_id"] == task_id and submission["result"] == "submitted":
                submission["result"] = result
                if detail:
                    submission["detail"] = detail
                break

    def result_of(seq: int, action: str, reason: str = "", **extra) -> None:
        for row in summary["results"]:
            if row["seq"] == seq:
                row["action"] = action
                row["reason"] = reason
                row.update(extra)

    def budget_allows(item: PlannedShot) -> bool:
        spent = manifest_cost(manifest)["submitted_cny"]
        return max_cost is None or spent + item.cost_cny <= float(max_cost)

    def submit_again(item: PlannedShot, entry: dict, provider: Provider, previous_error: str) -> tuple[GenTask, Provider] | None:
        """Submit a shot, or record why it was not. Returns the task to wait for, if there is one.

        Whatever happens, what is known about the shot is on the disk before this returns.
        """
        seq = item.seq
        if not budget_allows(item):
            spent = manifest_cost(manifest)["submitted_cny"]
            entry["status"] = "skipped" if not previous_error else "failed"
            entry["error"] = f"超出预算上限 {float(max_cost):g} 元（已提交 ¥{spent:.2f}），没有提交"
            if previous_error:
                summary["failed"] += 1
                result_of(seq, "failed", f"{previous_error}；{entry['error']}")
            else:
                summary["skipped"]["skip_budget"] = summary["skipped"].get("skip_budget", 0) + 1
                result_of(seq, "skip_budget", entry["error"])
            log(f"[{seq:>2}] 没有提交：{entry['error']}")
            return None
        try:
            task = provider.submit(item.model.model_id, _request_for(episode, item, with_audio))
        except OutcomeUnknown as exc:
            # Sent, and no answer. All that is known is that it must not be sent again.
            entry.update({"status": "uncertain", "task_id": "", "task_kind": "", "attempts": int(entry.get("attempts", 0)) + 1, "error": f"{previous_error + '；' if previous_error else ''}提交后没有收到答复：{exc}"})
            # It may have been accepted and billed, so it is written into the ledgers like any
            # other submission, as a task without an id.
            record(seq, entry, "", item.cost_cny, "uncertain", str(exc))
            summary["uncertain"] += 1
            result_of(seq, "uncertain", "提交后没有收到答复，结果不明；没有重复提交。到平台后台核对后，用 --force 重新提交")
            log(f"[{seq:>2}] 提交后没有收到答复，结果不明（{exc}）。没有重复提交。到平台后台核对后，用 --force 重新提交")
            return None
        except ProviderError as exc:
            entry.update({"status": "failed", "attempts": int(entry.get("attempts", 0)) + 1, "error": f"{previous_error + '；' if previous_error else ''}提交失败：{exc}"})
            summary["failed"] += 1
            result_of(seq, "failed", entry["error"])
            log(f"[{seq:>2}] 提交失败：{exc}")
            return None
        entry.update(
            {
                "status": "submitted",
                "task_id": task.task_id,
                "task_kind": task.kind,
                "submitted_at": now_iso(),
                "attempts": int(entry.get("attempts", 0)) + 1,
                "error": previous_error,
                "url": "",
            }
        )
        record(seq, entry, task.task_id, item.cost_cny)
        log(f"[{seq:>2}] 已提交 {item.model.label} {item.generated_sec}s {item.resolution} ≈ ¥{item.cost_cny:.2f} ({task.task_id})")
        return task, provider

    pending: dict[int, tuple[PlannedShot, GenTask, Provider]] = {}

    for item in to_generate:
        seq = item.seq
        entry = manifest["shots"].setdefault(str(seq), {})
        provider = providers[item.model.provider]
        # Which prompt the entry describes follows what is done below: a shot that is picked up
        # keeps the prompt its task was submitted with.
        describe = {
            "seq": seq,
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

        if entry.get("status") == "download_failed" and entry.get("url"):
            # The video was made and paid for; only the fetching is missing.
            entry.update(describe)
            entry["status"] = "downloading"
            summary["resumed"] += 1
            result_of(seq, "download", "视频已生成，重新下载")
            log(f"[{seq:>2}] 视频已生成，重新下载")
            pending[seq] = (item, _task_from(entry, item), provider)

        elif _in_flight(entry):
            # A task the platform may still be running is always picked up, with or without
            # --force. A new one next to it would keep generating and being billed with nobody
            # to collect it.
            task = _task_from(entry, item)
            entry.update(describe)
            entry.update({"status": "running", "task_kind": task.kind})
            summary["resumed"] += 1
            changed = entry.get("prompt_sha") != sha256_text(item.prompt)
            result_of(seq, "resume", "恢复上次提交的任务，没有重复提交" + ("；任务是按旧提示词提交的" if changed else ""))
            log(f"[{seq:>2}] 恢复轮询 task {task.task_id}" + ("（按旧提示词提交的，拿到的视频属于旧提示词）" if changed else ""))
            if changed:
                # The entry keeps describing the prompt the task was made from, so that the
                # file is not recorded under the newer prompt.
                entry["pending_prompt"] = item.prompt
            pending[seq] = (item, task, provider)

        elif entry.get("status") == "uncertain" and not force:
            # Sent before, and no answer came back. Not sent again on its own.
            entry.update(describe)
            summary["uncertain"] += 1
            result_of(seq, "uncertain", "上次提交后没有收到答复，结果不明；没有重复提交。到平台后台核对后，用 --force 重新提交")
            log(f"[{seq:>2}] 上次提交后没有收到答复，结果不明，没有重复提交。到平台后台核对后，用 --force 重新提交")

        else:
            _record_prompt(entry, item.prompt)
            entry.update(describe)
            submitted = submit_again(item, entry, provider, "")
            if submitted:
                pending[seq] = (item, *submitted)
                summary["submitted"] += 1
        # Saved after every shot: an interrupt here keeps the task ids of the shots before it.
        save()

    deadline = clock() + float(timeout)
    try:
        while pending:
            for seq in list(pending):
                item, task, provider = pending[seq]
                entry = manifest["shots"][str(seq)]
                if not entry.get("url"):
                    try:
                        status = provider.poll(task)
                    except AuthError as exc:
                        # Refused outright: asking again will not change the answer.
                        entry.update({"status": "failed", "error": f"查询被拒绝：{exc}"})
                        close(seq, task.task_id, "failed", str(exc))
                        summary["failed"] += 1
                        result_of(seq, "failed", entry["error"])
                        log(f"[{seq:>2}] 查询被拒绝，不再等待：{exc}")
                        del pending[seq]
                        save()
                        continue
                    except ProviderError as exc:
                        # Could not be asked just now; asked again next time round.
                        entry["error"] = str(exc)
                        log(f"[{seq:>2}] 轮询出错（稍后重试）：{exc}")
                        continue
                    if status.state == "running":
                        entry["status"] = "running"
                        continue
                    if status.state == "failed":
                        close(seq, task.task_id, "failed", status.error)
                        attempts = int(entry.get("attempts", 0))
                        if attempts > retries:
                            entry.update({"status": "failed", "error": status.error or "task failed", "task_id": ""})
                            summary["failed"] += 1
                            result_of(seq, "failed", f"{entry['error']}（已重试 {retries} 次）")
                            log(f"[{seq:>2}] 失败：{entry['error']}（已重试 {retries} 次）")
                            del pending[seq]
                            save()
                            continue
                        log(f"[{seq:>2}] 任务失败（{status.error}），第 {attempts + 1} 次提交")
                        submitted = submit_again(item, entry, provider, f"第 {attempts} 次失败：{status.error}")
                        if not submitted:
                            del pending[seq]
                            save()
                            continue
                        pending[seq] = (item, *submitted)
                        save()
                        continue
                    # succeeded
                    if not status.video_url:
                        close(seq, task.task_id, "failed", "no video address in the answer")
                        entry.update({"status": "failed", "error": "平台报告已生成，但没有给出下载地址"})
                        summary["failed"] += 1
                        result_of(seq, "failed", entry["error"])
                        log(f"[{seq:>2}] {entry['error']}")
                        del pending[seq]
                        save()
                        continue
                    entry["url"] = status.video_url

                # The video exists. Fetch it beside the old take first: the take already paid for
                # is only moved aside once the new one is on the disk whole, so a download that
                # fails leaves it in place.
                entry["status"] = "downloading"
                dest = assets_dir / f"shot-{seq:02d}.mp4"
                incoming = assets_dir / f".shot-{seq:02d}.incoming.mp4"
                try:
                    size = provider.download(entry["url"], incoming)
                except ProviderError as exc:
                    # Made and paid for. The address is kept and tried again next run.
                    incoming.unlink(missing_ok=True)
                    entry.update({"status": "download_failed", "error": f"下载失败：{exc}"})
                    close(seq, task.task_id, "download_failed", str(exc))
                    summary["download_failed"] += 1
                    result_of(seq, "download_failed", f"下载失败：{exc}。视频已生成，下次运行只重新下载")
                    log(f"[{seq:>2}] 下载失败（视频已生成，下次运行只重新下载）：{exc}")
                    del pending[seq]
                    save()
                    continue
                _archive_previous(assets_dir, seq, entry)
                incoming.replace(dest)
                entry.update(
                    {
                        "status": "generated",
                        "file": dest.relative_to(assets_dir.parent.parent).as_posix() if dest.is_relative_to(assets_dir.parent.parent) else dest.as_posix(),
                        "bytes": size,
                        "sha256": sha256_file(dest),
                        "generated_at": now_iso(),
                        "error": "",
                    }
                )
                close(seq, task.task_id, "generated")
                newer = entry.pop("pending_prompt", None)
                if newer:
                    # The task was made from an earlier prompt and the entry still says so. The
                    # prompt was changed while the task ran; note it for the next run.
                    entry["newer_prompt"] = newer
                    entry["error"] = "这个视频是按旧提示词生成的（任务提交后提示词改过）；要新提示词的版本，用 --force"
                    log(f"[{seq:>2}] 完成，但视频是按旧提示词生成的：{dest.name}")
                else:
                    entry["error"] = ""
                    log(f"[{seq:>2}] 完成 {size / 1e6:.1f} MB → {dest.name}")
                summary["generated"] += 1
                result_of(seq, "generated", entry.get("error", ""), file=entry["file"])
                del pending[seq]
                save()

            if not pending:
                break
            if clock() >= deadline:
                _mark_waiting(pending, manifest, summary, log)
                save()
                break
            sleep(poll_interval)
    except BaseException:
        # The wait was cut short: a cancel from the workbench, a Ctrl-C, an unexpected error.
        # Whatever it was, what was started goes onto the disk before it goes up, with every
        # task id still in it.
        _mark_waiting(pending, manifest, summary, log)
        save()
        raise

    cost = manifest_cost(manifest)
    summary["cost_cny"] = cost["generated_cny"]
    summary["submitted_cost_cny"] = cost["submitted_cny"]
    save()
    return summary


def _mark_waiting(pending: dict, manifest: dict, summary: dict, log: Log) -> None:
    """Say of each shot still waited on that its task is open and will be picked up next run.

    Called when the wait ends without the tasks ending: the timeout, a cancel, a Ctrl-C or an
    unexpected error. Their task ids stay in the manifest, so nothing is submitted again. The
    manifest is not written here; the caller saves it.
    """
    for seq, (item, task, _) in pending.items():
        entry = manifest["shots"][str(seq)]
        if entry.get("status") in ("pending", "generated", "failed", "download_failed", "uncertain"):
            continue
        entry["status"] = "pending"
        summary["pending"] += 1
        log(f"[{seq:>2}] 没等到结果，保留 task_id {task.task_id}，下次运行继续轮询")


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
