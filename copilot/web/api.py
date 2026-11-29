from __future__ import annotations

import re
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import FileResponse, PlainTextResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel

from .. import config, workflow
from ..analytics import suggest_topics, weekly_report
from ..comments import clusters as comment_clusters
from ..comments import import_comments, summary as comment_summary
from ..cost import estimate
from ..db import db
from ..formats import FORMATS, get_format, validate_brief
from ..generate import GenerationBusy, ManifestError, manifest_cost
from ..metrics_map import ALL_FIELDS, aliases_for, field_map, import_mapped, preview
from ..providers import PROVIDERS, ProviderError, create as create_provider
from ..providers.http import sha256_text
from ..stats import METRICS, compare, experiment_rows
from . import llm
from .export import asset_rows, to_csv
from .jobs import JobManager


class ErrorTranslatingRoute(APIRoute):
    """Give the generation errors an HTTP status instead of a 500.

    ``ManifestError`` means the episode's asset manifest cannot be read, so the request
    cannot be carried out as sent: 400. ``GenerationBusy`` means another run holds the
    episode's lock: 409, the same thing the command line reports as exit code 2. Without
    this the workbench showed both as "Internal Server Error".
    """

    def get_route_handler(self):
        original = super().get_route_handler()

        async def handler(request: Request):
            try:
                return await original(request)
            except GenerationBusy as exc:
                raise HTTPException(409, str(exc)) from exc
            except ManifestError as exc:
                raise HTTPException(400, str(exc)) from exc

        return handler


router = APIRouter(route_class=ErrorTranslatingRoute)
jobs = JobManager()


# ---------------------------------------------------------------- helpers


def _episode_or_404(slug: str) -> dict:
    episode = workflow.get_episode(slug)
    if not episode:
        raise HTTPException(404, f"episode not found: {slug}")
    return episode


def _job_dict(job):
    return job.to_dict() if job else None


def _episode_detail(slug: str) -> dict:
    episode = _episode_or_404(slug)
    try:
        _, shots, folder = workflow.generation_inputs(slug)
    except ValueError as exc:
        raise HTTPException(404, str(exc))
    brief = workflow.load_brief(slug)
    manifest = workflow.load_manifest(folder / "assets.json", slug)
    entries = manifest.get("shots", {})
    for shot in shots:
        entry = entries.get(str(shot["seq"]), {})
        shot["asset"] = entry or None
        shot["prompt_changed"] = bool(
            entry.get("status") == "generated" and entry.get("prompt_sha") != sha256_text(str(shot.get("prompt") or ""))
        )
    return {
        "episode": episode,
        "format": get_format(episode.get("format"))["label"],
        "brief": brief,
        "issues": validate_brief(brief) if brief else [],
        "shots": shots,
        "assets": manifest,
        "job": _job_dict(jobs.latest(slug)),
    }


def _start_generation(slug: str, options: dict) -> dict:
    selected = workflow.parse_shots(options.get("shots") or "")
    try:
        planned = workflow.plan(
            slug,
            model_key=options.get("model") or None,
            resolution=options.get("resolution") or None,
            selected=selected,
            force=bool(options.get("force")),
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    if options.get("dry_run"):
        return {"planned": [p.__dict__ for p in planned]}

    def factory(job):
        def run():
            return workflow.run_generation_job(
                slug,
                log=jobs._log(job),
                sleep=job.cancel_event.wait,
                provider_override=options.get("provider") or "auto",
                model_key=options.get("model") or None,
                resolution=options.get("resolution") or None,
                selected=selected,
                force=bool(options.get("force")),
                max_cost=options.get("max_cost"),
                retries=options.get("retries"),
                poll_interval=options.get("poll_interval"),
                timeout=options.get("timeout"),
                with_audio=bool(options.get("with_audio")),
            )

        return run

    try:
        job = jobs.start(slug, "generate", options, factory)
    except ValueError as exc:
        raise HTTPException(409, str(exc))
    return {"job": job.to_dict(), "planned": [p.__dict__ for p in planned]}


# ---------------------------------------------------------------- models


class TopicIn(BaseModel):
    title: str
    series: str = ""
    angle: str = ""
    source: str = ""
    heat: int = 0
    fit: int = 0
    status: str = "backlog"
    format: str = ""


class TopicPatch(BaseModel):
    title: str | None = None
    series: str | None = None
    angle: str | None = None
    heat: int | None = None
    fit: int | None = None
    status: str | None = None
    # None leaves the format alone; "" clears it back to "use the account default".
    format: str | None = None


class EpisodeIn(BaseModel):
    title: str
    format: str = ""
    series: str = ""
    hook: str = ""
    duration: int | None = None
    slug: str = ""


class EpisodePatch(BaseModel):
    title: str | None = None
    hook: str | None = None
    series: str | None = None
    status: str | None = None
    target_duration_sec: int | None = None


class BriefIn(BaseModel):
    brief: dict


class StoryboardIn(BaseModel):
    duration: float | None = None
    shot_sec: float | None = None


class ShotPatch(BaseModel):
    description: str | None = None
    prompt: str | None = None
    model: str | None = None
    beat: str | None = None
    duration_sec: float | None = None
    status: str | None = None
    regenerate_prompt: bool = False


class PlanIn(BaseModel):
    shots: str = ""
    model: str = ""
    resolution: str = ""
    force: bool = False
    dry_run: bool = False


class GenerateIn(PlanIn):
    max_cost: float | None = None
    retries: int | None = None
    poll_interval: float | None = None
    timeout: float | None = None
    with_audio: bool = False
    provider: str = "auto"


class CsvIn(BaseModel):
    content: str
    filename: str = ""
    platform: str = ""
    encoding: str | None = None
    mapping: dict | None = None


class SuggestIn(BaseModel):
    days: int = 7
    add: bool = False


class LlmIn(BaseModel):
    slug: str
    count: int = 20


# ---------------------------------------------------------------- meta / overview


@router.get("/meta")
def meta():
    account = config.account()
    from ..formats import default_format

    pricing = config.pricing()
    return {
        "workspace": str(config.ROOT),
        "account": account,
        "default_format": default_format(account),
        "formats": [
            {"key": key, "label": spec["label"], "description": spec["description"], "doc": spec.get("doc", ""), "default_duration_sec": spec["default_duration_sec"], "shot_sec": spec["shot_sec"]}
            for key, spec in FORMATS.items()
        ],
        "models": {key: {"label": m["label"], "provider": m.get("provider"), "resolutions": m.get("resolutions", []), "durations": m.get("durations")} for key, m in pricing["models"].items()},
        "generate": pricing.get("generate", {}),
        "providers": {key: {"label": p.label, "configured": create_provider(key).is_configured()} for key, p in PROVIDERS.items()},
        "llm": llm.info(),
        "platforms": ["douyin", "bilibili"],
    }


@router.get("/overview")
def overview():
    with db() as conn:
        episodes = [dict(r) for r in conn.execute("SELECT * FROM episodes ORDER BY id DESC").fetchall()]
        topics = [dict(r) for r in conn.execute("SELECT * FROM topics ORDER BY id DESC").fetchall()]
        counts = {
            "episodes": len(episodes),
            "topics": len(topics),
            "shots": conn.execute("SELECT COUNT(*) FROM shots").fetchone()[0],
            "snapshots": conn.execute("SELECT COUNT(*) FROM metric_snapshots").fetchone()[0],
            "comments": conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0],
            "experiments": conn.execute("SELECT COUNT(*) FROM experiments").fetchone()[0],
        }
    todos = []
    month = datetime.now().strftime("%Y-%m")
    spent_month = 0.0
    spent_total = 0.0
    for ep in episodes:
        folder = config.episode_dir(ep["slug"])
        manifest = workflow.load_manifest(folder / "assets.json", ep["slug"])
        # Counted by what was submitted, which is the most the platform could have charged. The
        # clips that were downloaded are a part of it; failed and retried attempts make up the rest.
        cost = manifest_cost(manifest)
        spent_total += cost["submitted_cny"]
        # A shot is taken as spent when its last submission was made.
        for item in manifest.get("submissions", []):
            if str(item.get("at", "")).startswith(month):
                spent_month += float(item.get("cost_cny") or 0)
        if not manifest.get("submissions"):
            # An episode generated before submissions were recorded has no ledger with dates;
            # its entries are dated by when each clip arrived.
            for entry in manifest.get("shots", {}).values():
                if str(entry.get("generated_at", "")).startswith(month):
                    spent_month += float(entry.get("cost_cny") or 0)
        brief = workflow.load_brief(ep["slug"])
        if brief:
            issues = [i for i in validate_brief(brief) if not i.startswith("WARN")]
            if issues:
                todos.append({"slug": ep["slug"], "title": ep["title"], "todo": f"brief 未通过校验：{issues[0]}"})
        shots = workflow.list_shots(ep["slug"])
        if brief and not shots and ep["status"] not in ("published", "done"):
            todos.append({"slug": ep["slug"], "title": ep["title"], "todo": "还没有生成分镜"})
    budget = float(config.account().get("budget_cny_month") or 0)
    report = weekly_report(7)
    return {
        "counts": counts,
        "budget_cny_month": budget,
        "spent_month_cny": round(spent_month, 2),
        "spent_total_cny": round(spent_total, 2),
        "todos": todos[:12],
        "report": {"items": len(report["items"]), "recommendations": report["recommendations"], "path": report.get("path")},
        "recent_episodes": [
            {"slug": e["slug"], "title": e["title"], "format": get_format(e.get("format"))["label"], "status": e["status"]} for e in episodes[:6]
        ],
    }


# ---------------------------------------------------------------- topics


@router.get("/topics")
def list_topics(status: str = ""):
    with db() as conn:
        rows = conn.execute("SELECT * FROM topics ORDER BY id DESC").fetchall() if not status else conn.execute(
            "SELECT * FROM topics WHERE status = ? ORDER BY id DESC", (status,)
        ).fetchall()
    return [dict(r) for r in rows]


def _valid_format(value: str) -> str:
    if not value:
        return ""
    if value not in FORMATS:
        raise HTTPException(400, f"unknown format: {value}; choose from {', '.join(FORMATS)}")
    return value


@router.post("/topics")
def create_topic(body: TopicIn):
    fmt = _valid_format(body.format)
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO topics (title, series, angle, source, heat, fit, status, format) VALUES (?, ?, ?, ?, ?, ?, ?, NULLIF(?, ''))",
            (body.title, body.series, body.angle, body.source, body.heat, body.fit, body.status, fmt),
        )
        row = conn.execute("SELECT * FROM topics WHERE id = ?", (cur.lastrowid,)).fetchone()
    return dict(row)


@router.patch("/topics/{topic_id}")
def patch_topic(topic_id: int, body: TopicPatch):
    # exclude_none so that an absent field is left alone; an empty PATCH is a no-op, not an error.
    fields = body.model_dump(exclude_none=True)
    if "format" in fields:
        fields["format"] = _valid_format(fields["format"]) or None
    with db() as conn:
        if fields:
            conn.execute(
                f"UPDATE topics SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                (*fields.values(), topic_id),
            )
        row = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
    if not row:
        raise HTTPException(404, "topic not found")
    return dict(row)


@router.delete("/topics/{topic_id}")
def delete_topic(topic_id: int):
    with db() as conn:
        conn.execute("DELETE FROM topics WHERE id = ?", (topic_id,))
    return {"ok": True}


@router.post("/topics/{topic_id}/to-episode")
def topic_to_episode(topic_id: int, body: EpisodeIn):
    with db() as conn:
        topic = conn.execute("SELECT * FROM topics WHERE id = ?", (topic_id,)).fetchone()
    if not topic:
        raise HTTPException(404, "topic not found")
    from ..formats import default_format

    # The topic's own format wins only when the caller did not choose one for this request.
    fmt_key = body.format or topic["format"] or default_format(config.account())
    try:
        episode = workflow.create_episode(
            body.title or topic["title"], fmt_key, series=body.series or topic["series"] or "", hook=body.hook, duration=body.duration, slug=body.slug
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    with db() as conn:
        conn.execute("UPDATE topics SET status = 'selected' WHERE id = ?", (topic_id,))
    return episode


# ---------------------------------------------------------------- episodes


@router.get("/episodes")
def list_episodes():
    episodes = workflow.list_episodes()
    out = []
    for ep in episodes:
        manifest = workflow.load_manifest(config.episode_dir(ep["slug"]) / "assets.json", ep["slug"])
        generated = sum(1 for e in manifest.get("shots", {}).values() if e.get("status") == "generated")
        shots = workflow.list_shots(ep["slug"])
        cost = manifest_cost(manifest)
        out.append(
            {
                **ep,
                "format_label": get_format(ep.get("format"))["label"],
                "shots": len(shots),
                "generated": generated,
                "cost_cny": cost["generated_cny"],
                "submitted_cost_cny": cost["submitted_cny"],
                "job": _job_dict(jobs.active_for(ep["slug"])),
            }
        )
    return out


@router.post("/episodes")
def create_episode(body: EpisodeIn):
    from ..formats import default_format

    try:
        return workflow.create_episode(
            body.title, body.format or default_format(config.account()), series=body.series, hook=body.hook, duration=body.duration, slug=body.slug
        )
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/episodes/{slug}")
def episode_detail(slug: str):
    return _episode_detail(slug)


@router.patch("/episodes/{slug}")
def patch_episode(slug: str, body: EpisodePatch):
    _episode_or_404(slug)
    workflow.update_episode(slug, body.model_dump(exclude_none=True))
    return workflow.get_episode(slug)


@router.put("/episodes/{slug}/brief")
def put_brief(slug: str, body: BriefIn):
    _episode_or_404(slug)
    if not isinstance(body.brief, dict) or "format" not in body.brief:
        raise HTTPException(400, "brief 必须是带 format 字段的 JSON 对象")
    issues = workflow.save_brief(slug, body.brief)
    return {"brief": body.brief, "issues": issues}


@router.post("/episodes/{slug}/storyboard/build")
def build_storyboard(slug: str, body: StoryboardIn):
    _episode_or_404(slug)
    result = workflow.build_storyboard(slug, duration=body.duration, shot_sec=body.shot_sec)
    return {"shots": len(result["shots"]), "total_sec": result["total_sec"], "issues": result["issues"]}


@router.patch("/episodes/{slug}/shots/{seq}")
def patch_shot(slug: str, seq: int, body: ShotPatch):
    fields = body.model_dump(exclude_none=True, exclude={"regenerate_prompt"})
    if body.regenerate_prompt:
        fields["prompt"] = "__auto__"
    try:
        return workflow.update_shot(slug, seq, fields)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/episodes/{slug}/plan")
def episode_plan(slug: str, shots: str = "", model: str = "", resolution: str = "", force: bool = False):
    try:
        planned = workflow.plan(slug, model_key=model or None, resolution=resolution or None, selected=workflow.parse_shots(shots), force=force)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {"planned": [p.__dict__ for p in planned]}


@router.post("/episodes/{slug}/generate")
def generate(slug: str, body: GenerateIn):
    _episode_or_404(slug)
    return _start_generation(slug, body.model_dump())


@router.get("/jobs/{job_id}")
def get_job(job_id: str):
    job = jobs.get(job_id)
    if not job:
        raise HTTPException(404, "job not found")
    return job.to_dict()


@router.post("/jobs/{job_id}/cancel")
def cancel_job(job_id: str):
    return {"cancelled": jobs.cancel(job_id)}


@router.get("/episodes/{slug}/metadata")
def episode_metadata(slug: str):
    _episode_or_404(slug)
    metadata = workflow.write_metadata(slug)
    lines = workflow.publish_checklist(slug, metadata)
    return {"metadata": metadata, "checklist": lines}


@router.get("/episodes/{slug}/metrics")
def episode_metrics(slug: str):
    episode = _episode_or_404(slug)
    with db() as conn:
        rows = conn.execute(
            """
            SELECT p.platform, s.captured_at, s.hours_since_publish, s.views, s.likes, s.comments, s.shares,
                   s.favorites, s.followers_delta, s.avg_watch_sec, s.completion_rate, s.traffic_search, s.traffic_recommend
            FROM metric_snapshots s JOIN posts p ON p.id = s.post_id WHERE p.episode_id = ? ORDER BY s.captured_at
            """,
            (episode["id"],),
        ).fetchall()
    return [dict(r) for r in rows]


@router.get("/episodes/{slug}/export")
def episode_export(slug: str, format: str = "csv"):
    rows = asset_rows(slug)
    if format == "json":
        return {"rows": rows}
    return PlainTextResponse(to_csv(rows), media_type="text/csv", headers={"Content-Disposition": f'attachment; filename="{slug}-assets.csv"'})


class DraftIn(BaseModel):
    force: bool = False


@router.post("/episodes/{slug}/draft")
def episode_draft(slug: str, body: DraftIn):
    """Write a JianYing draft for the episode into JianYing's draft folder.

    A POST, not a download link: it writes a folder onto the disk, and into another
    application's data folder at that, so it must not be set off by a prefetch or a
    middle-click the way a GET can.

    With ``force`` an existing draft is not overwritten but renamed aside, because by then it
    may hold an edit; ``archived`` in the result says where it went.
    """
    _episode_or_404(slug)
    from .. import jianying

    try:
        info = workflow.write_jianying_draft(slug, overwrite=body.force)
    except ValueError as exc:
        raise HTTPException(400, str(exc))
    return {
        "dir": info["dir"],
        "name": info["name"],
        "duration_sec": info["duration_sec"],
        "clips": len(info["clips"]),
        "archived": info.get("archived"),
        "draft_root": str(jianying.default_draft_root()),
        # Shots whose file is shorter than the storyboard wants: they hold a frozen frame at the end.
        "shortened": [
            {
                "seq": c["index"] + 1,
                "file": c["file"],
                "file_sec": round((c.get("probe") or {}).get("duration_us", 0) / 1_000_000, 2),
                "shot_sec": round(c["duration_us"] / 1_000_000, 2),
            }
            for c in info["clips"]
            if c.get("shortened")
        ],
        # Shots whose file length could not be read, so the cut was not checked.
        "unknown": [c["index"] + 1 for c in info["clips"] if c.get("duration_unknown")],
    }


@router.get("/media/{slug}/{name}")
def media(slug: str, name: str):
    if not re.fullmatch(r"[A-Za-z0-9_.\-]+\.mp4", name):
        raise HTTPException(404, "not found")
    path: Path = config.episode_dir(slug) / "assets" / name
    if not path.exists():
        raise HTTPException(404, "not found")
    return FileResponse(path)


@router.post("/llm/shots")
def llm_shots(body: LlmIn):
    if not llm.available():
        raise HTTPException(400, "未配置 OPENAI_BASE_URL / OPENAI_API_KEY")
    episode, shots, _ = workflow.generation_inputs(body.slug)
    brief = workflow.load_brief(body.slug) or {}
    try:
        descriptions = llm.suggest_shot_descriptions(brief, episode, shots, count=min(body.count, 60))
    except Exception as exc:
        raise HTTPException(502, f"LLM 调用失败：{exc}")
    return {"descriptions": descriptions}


# ---------------------------------------------------------------- data center


@router.get("/metrics/fields")
def metrics_fields():
    return {"fields": ALL_FIELDS, "aliases": {p: aliases_for(p) for p in ("douyin", "bilibili")}, "raw": field_map()}


@router.post("/metrics/preview")
def metrics_preview(body: CsvIn):
    try:
        return preview(body.content, filename=body.filename, platform=body.platform or None, encoding=body.encoding, overrides=body.mapping)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/metrics/import")
def metrics_import(body: CsvIn):
    try:
        return import_mapped(body.content, filename=body.filename, platform=body.platform or None, encoding=body.encoding, overrides=body.mapping)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.post("/comments/import")
def comments_import(body: CsvIn):
    try:
        return import_comments(body.content, filename=body.filename, encoding=body.encoding, default_platform=body.platform or "douyin")
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/comments/clusters")
def comments_clusters(days: int | None = 7, slug: str = "", top: int = 30):
    return {"summary": comment_summary(slug or None), "clusters": comment_clusters(days=days, episode_slug=slug or None, top=top)}


@router.get("/stats/experiments")
def stats_experiments(metric: str = "views", platform: str = "", at_hours: float | None = None):
    try:
        return {"metric": metric, "at_hours": at_hours, "rows": experiment_rows(metric, platform or None, at_hours)}
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/stats/compare")
def stats_compare(variable: str, metric: str = "views", platform: str = "", at_hours: float = 24):
    try:
        return compare(variable, metric, platform or None, at_hours=at_hours or None)
    except ValueError as exc:
        raise HTTPException(400, str(exc))


@router.get("/stats/meta")
def stats_meta():
    with db() as conn:
        variables = [r[0] for r in conn.execute("SELECT DISTINCT variable FROM experiments WHERE variable IS NOT NULL AND variable != ''").fetchall()]
    return {"metrics": list(METRICS), "variables": variables}


# ---------------------------------------------------------------- costs / report


@router.get("/costs")
def costs():
    rows = []
    by_model: dict[str, float] = {}
    month = datetime.now().strftime("%Y-%m")
    month_total = 0.0
    for ep in workflow.list_episodes():
        manifest = workflow.load_manifest(config.episode_dir(ep["slug"]) / "assets.json", ep["slug"])
        cost = manifest_cost(manifest)
        generated = 0
        for entry in manifest.get("shots", {}).values():
            if entry.get("status") == "generated":
                generated += 1
            label = entry.get("model_label") or entry.get("model") or "-"
            # Every submission is money the platform could have charged, not only the ones
            # that produced a clip.
            shot_cost = cost["per_shot_cny"].get(str(entry.get("seq")), 0.0)
            by_model[label] = round(by_model.get(label, 0.0) + shot_cost, 2)
        for item in manifest.get("submissions", []):
            if str(item.get("at", "")).startswith(month):
                month_total += float(item.get("cost_cny") or 0)
        if not manifest.get("submissions"):
            for entry in manifest.get("shots", {}).values():
                if str(entry.get("generated_at", "")).startswith(month):
                    month_total += float(entry.get("cost_cny") or 0)
        est = estimate(float(ep["target_duration_sec"] or 180), "standard", config.pricing())
        rows.append(
            {
                "slug": ep["slug"],
                "title": ep["title"],
                "generated": generated,
                "cost_cny": cost["generated_cny"],
                "submitted_cost_cny": cost["submitted_cny"],
                "estimate_standard_cny": est["total_cny"],
            }
        )
    rows.sort(key=lambda r: -r["submitted_cost_cny"])
    return {
        "rows": rows,
        "by_model": sorted([{"model": k, "cost_cny": v} for k, v in by_model.items()], key=lambda r: -r["cost_cny"]),
        "month": month,
        "month_total_cny": round(month_total, 2),
        "budget_cny_month": float(config.account().get("budget_cny_month") or 0),
    }


@router.get("/report/weekly")
def report_weekly(days: int = 7):
    return weekly_report(days)


@router.post("/report/suggest")
def report_suggest(body: SuggestIn):
    return {"suggestions": suggest_topics(weekly_report(body.days), add=body.add)}
