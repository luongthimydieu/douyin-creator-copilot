"""Workflow steps shared by the CLI and the web workbench."""

from __future__ import annotations

from pathlib import Path

from . import config
from .db import db
from .formats import brief_template, get_format, validate_brief
from .generate import format_plan, load_manifest, parse_shots, plan as plan_generation, run as run_generation
from .metadata import build as build_metadata
from .metadata import to_markdown as metadata_markdown
from .platforms import CHECKLISTS
from .providers import create as create_provider
from .providers.mock import MockProvider
from .storyboard import build_shots, fill_prompts
from .storyboard import to_markdown as storyboard_markdown


def brief_path(slug: str) -> Path:
    return config.episode_dir(slug) / "brief.json"


def load_brief(slug: str) -> dict | None:
    path = brief_path(slug)
    return config.load_json(path) if path.exists() else None


def save_brief(slug: str, brief: dict) -> list[str]:
    config.write_json(brief_path(slug), brief)
    return validate_brief(brief)


def get_episode(slug: str) -> dict | None:
    with db() as conn:
        row = conn.execute("SELECT * FROM episodes WHERE slug = ?", (slug,)).fetchone()
        return dict(row) if row else None


def list_episodes() -> list[dict]:
    with db() as conn:
        return [dict(r) for r in conn.execute("SELECT * FROM episodes ORDER BY id DESC").fetchall()]


def create_episode(title: str, fmt_key: str, *, series: str = "", hook: str = "", duration: int | None = None, slug: str = "") -> dict:
    from datetime import datetime

    from .db import init_db

    fmt = get_format(fmt_key)
    slug = slug or f"ep-{datetime.now():%Y%m%d-%H%M%S}"
    duration = int(duration or fmt["default_duration_sec"])
    init_db()
    with db() as conn:
        if conn.execute("SELECT 1 FROM episodes WHERE slug = ?", (slug,)).fetchone():
            raise ValueError(f"episode already exists: {slug}")
        cur = conn.execute(
            """
            INSERT INTO episodes (slug, title, series, format, hook, target_duration_sec, status)
            VALUES (?, ?, ?, ?, ?, ?, 'idea')
            """,
            (slug, title, series, fmt_key, hook, duration),
        )
        episode = dict(conn.execute("SELECT * FROM episodes WHERE id = ?", (cur.lastrowid,)).fetchone())
    folder = config.episode_dir(slug)
    folder.mkdir(parents=True, exist_ok=True)
    config.write_json(folder / "brief.json", brief_template(episode, config.account()))
    return episode


def update_episode(slug: str, fields: dict) -> dict:
    allowed = {k: v for k, v in fields.items() if k in ("title", "hook", "series", "status", "target_duration_sec", "thesis", "topic_id")}
    if allowed:
        with db() as conn:
            sets = ", ".join(f"{k} = ?" for k in allowed)
            conn.execute(f"UPDATE episodes SET {sets}, updated_at = datetime('now','localtime') WHERE slug = ?", (*allowed.values(), slug))
    return get_episode(slug)


def list_shots(slug: str) -> list[dict]:
    with db() as conn:
        episode = conn.execute("SELECT id FROM episodes WHERE slug = ?", (slug,)).fetchone()
        if not episode:
            raise ValueError(f"episode not found: {slug}")
        return [dict(r) for r in conn.execute("SELECT * FROM shots WHERE episode_id = ? ORDER BY seq", (episode["id"],)).fetchall()]


def update_shot(slug: str, seq: int, fields: dict) -> dict:
    allowed = {k: v for k, v in fields.items() if k in ("description", "prompt", "model", "duration_sec", "status", "beat", "asset_path")}
    if "prompt" in fields and fields["prompt"] == "__auto__":
        brief = load_brief(slug) or {}
        rows = [s for s in list_shots(slug) if int(s["seq"]) == int(seq)]
        style = str(brief.get("style", "")).strip()
        from .storyboard import prompt_for

        tail = get_format(brief.get("format"))["prompt_tail"]
        shot = rows[0] if rows else {}
        fields["prompt"] = prompt_for(
            str(fields.get("description", shot.get("description", ""))),
            style,
            duration=float(fields.get("duration_sec", shot.get("duration_sec", 6))),
            aspect=str(brief.get("aspect_ratio", "9:16")),
            tail=tail,
        )
        allowed["prompt"] = fields["prompt"]
    if not allowed:
        raise ValueError("no editable fields")
    with db() as conn:
        episode = conn.execute("SELECT id FROM episodes WHERE slug = ?", (slug,)).fetchone()
        sets = ", ".join(f"{k} = ?" for k in allowed)
        conn.execute(
            f"UPDATE shots SET {sets} WHERE episode_id = ? AND seq = ?",
            (*allowed.values(), episode["id"], int(seq)),
        )
    return next(s for s in list_shots(slug) if int(s["seq"]) == int(seq))


def generation_inputs(slug: str) -> tuple[dict, list[dict], Path]:
    with db() as conn:
        row = conn.execute("SELECT * FROM episodes WHERE slug = ?", (slug,)).fetchone()
        if not row:
            raise ValueError(f"episode not found: {slug}")
        episode = dict(row)
        rows = conn.execute("SELECT * FROM shots WHERE episode_id = ? ORDER BY seq", (episode["id"],)).fetchall()
    folder = config.episode_dir(slug)
    brief = load_brief(slug) or {}
    brief_shots = {int(shot.get("seq", i + 1)): shot for i, shot in enumerate(brief.get("shots") or [])}
    shots = []
    for row in rows:
        shot = dict(row)
        extra = brief_shots.get(int(row["seq"])) or {}
        if extra.get("first_frame"):
            shot["first_frame"] = extra["first_frame"]
        shots.append(shot)
    episode = {**episode, "aspect_ratio": brief.get("aspect_ratio", "9:16")}
    return episode, shots, folder


def build_storyboard(slug: str, duration: float | None = None, shot_sec: float | None = None) -> dict:
    episode, _, folder = generation_inputs(slug)
    brief = load_brief(slug) or brief_template(episode, config.account())
    duration = float(duration or episode["target_duration_sec"] or get_format(brief.get("format"))["default_duration_sec"])
    shot_sec = shot_sec if shot_sec is not None else float(get_format(brief.get("format"))["shot_sec"])
    shots = fill_prompts(build_shots(duration, brief, shot_sec), brief)
    issues = validate_brief(brief)
    with db() as conn:
        conn.execute("DELETE FROM shots WHERE episode_id = ?", (episode["id"],))
        for shot in shots:
            conn.execute(
                """
                INSERT INTO shots (episode_id, seq, beat, duration_sec, description, prompt, model, status)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (episode["id"], shot["seq"], shot["beat"], shot["duration_sec"], shot["description"], shot["prompt"], shot["model"], shot["status"]),
            )
    config.write_json(folder / "storyboard.json", {"episode": episode, "brief": brief, "shots": shots})
    (folder / "storyboard.md").write_text(storyboard_markdown(episode, brief, shots, issues), encoding="utf-8")
    return {"shots": shots, "issues": issues, "total_sec": round(sum(float(s["duration_sec"]) for s in shots), 1)}


def plan(slug: str, **options) -> list:
    episode, shots, folder = generation_inputs(slug)
    manifest = load_manifest(folder / "assets.json", slug)
    return plan_generation(shots, config.pricing(), manifest=manifest, **options)


def run_generation_job(slug: str, log=print, sleep=None, provider_override: str = "auto", **options) -> dict:
    episode, shots, folder = generation_inputs(slug)
    kwargs = dict(
        pricing=config.pricing(),
        episode_dir=folder,
        provider_factory=provider_factory(provider_override),
        log=log,
    )
    if sleep is not None:
        kwargs["sleep"] = sleep
    summary = run_generation(episode, shots, **kwargs, **options)
    manifest = load_manifest(folder / "assets.json", slug)
    # What the database calls each state of the manifest. The two that need the user are kept
    # apart from "failed", because the video may exist: an uncertain shot may have been made
    # and billed, and a shot whose download failed was made and is waiting to be fetched.
    db_status = {
        "generated": "generated",
        "failed": "failed",
        "submitted": "generating",
        "running": "generating",
        "pending": "generating",
        "downloading": "generating",
        "download_failed": "download_failed",
        "uncertain": "uncertain",
    }
    with db() as conn:
        for key, entry in manifest["shots"].items():
            status = db_status.get(entry.get("status", ""))
            if not status:
                continue
            conn.execute(
                "UPDATE shots SET status = ?, model = ?, asset_path = ? WHERE episode_id = ? AND seq = ?",
                (status, entry.get("model", ""), entry.get("file", ""), episode["id"], int(key)),
            )
    return summary


def timeline_clips(slug: str) -> list[dict]:
    """The generated shots of an episode as clips for the editor, in timeline order.

    Each clip is cut to the length the storyboard asked for, starting from the beginning of the
    file, so the timeline follows the storyboard even when a model generated more seconds than
    requested (a 3s shot is generated as 4s on Seedance and the rest is trimmed in the edit).

    Unfinished shots are a problem rather than something to skip past. Leaving one out would
    pull every later shot forward and desync them from the narration, so instead the first one
    stops the list and ``missing_from`` says where.
    """
    episode, shots, folder = generation_inputs(slug)
    manifest = load_manifest(folder / "assets.json", slug)
    entries = {int(k): v for k, v in manifest.get("shots", {}).items()}
    # The manifest stores each file relative to the episodes folder ("mv-a/assets/shot-01.mp4"),
    # not to the episode's own folder.
    episodes_dir = folder.parent
    clips: list[dict] = []
    for shot in shots:
        entry = entries.get(int(shot["seq"])) or {}
        path = episodes_dir / str(entry.get("file") or "")
        if entry.get("status") != "generated" or not entry.get("file") or not path.is_file():
            return {"clips": clips, "missing_from": int(shot["seq"]), "total_shots": len(shots)}
        clips.append(
            {
                "seq": int(shot["seq"]),
                "path": path,
                "seconds": float(shot["duration_sec"] or 0),
                "generated_sec": entry.get("generated_sec"),
                "name": f"{int(shot['seq']):02d}-{path.name}",
            }
        )
    return {"clips": clips, "missing_from": None, "total_shots": len(shots)}


def write_jianying_draft(
    slug: str,
    *,
    target_dir: Path | None = None,
    draft_root: Path | None = None,
    copy_media: bool = True,
    overwrite: bool = False,
) -> dict:
    """Write a JianYing draft for ``slug`` and return what was written.

    With no ``target_dir`` the draft goes into ``draft_root``, which is where JianYing lists
    its drafts (``jianying.default_draft_root()`` unless given), so it shows up in the editor.
    Media is copied into the draft folder by default: a draft that points back at this
    workspace breaks as soon as the workspace moves.
    """
    from . import jianying

    placed = timeline_clips(slug)
    if not placed["clips"]:
        raise ValueError("这个剧集还没有生成好的镜头，先生成再导出草稿")
    if placed["missing_from"] is not None:
        raise ValueError(
            f"第 {placed['missing_from']} 号镜头还没有生成好的文件；草稿会从它开始断开，先补上这个镜头"
        )
    name = f"{slug}"
    root = Path(draft_root) if draft_root else jianying.default_draft_root()
    folder = Path(target_dir) if target_dir else root / f"copilot-{slug}"
    return jianying.write_draft(
        placed["clips"],
        name=name,
        target_dir=folder,
        width=1080,
        height=1920,
        copy_media=copy_media,
        overwrite=overwrite,
    )


def provider_factory(override: str):
    if override == "mock":
        return lambda _key: MockProvider()
    return create_provider


def write_metadata(slug: str) -> dict:
    episode = get_episode(slug)
    brief = load_brief(slug) or {}
    metadata = build_metadata(config.account(), episode, brief)
    folder = config.episode_dir(slug)
    config.write_json(folder / "metadata.json", metadata)
    text = metadata_markdown(metadata, episode)
    (folder / "metadata.md").write_text(text, encoding="utf-8")
    return metadata


def publish_checklist(slug: str, metadata: dict | None = None) -> list[str]:
    episode = get_episode(slug)
    folder = config.episode_dir(slug)
    metadata = metadata or write_metadata(slug)
    fmt = get_format(episode.get("format") or metadata.get("format"))
    lines = [f"# 发布检查清单：{episode['title']}", ""]
    for key in ("douyin", "bilibili"):
        item = metadata[key]
        lines.extend(
            [
                f"## {item['label']}",
                "",
                f"- 标题：{item['title']}",
                f"- 封面字：{item['cover_text']}",
                f"- 标签：{' '.join(item['tags']) if key == 'douyin' else ' / '.join(item['tags'])}",
                f"- 画幅：{item['aspect_ratio']}",
                f"- 分区：{item['partition'] or '无'}",
                "",
                "检查项：",
                "",
            ]
        )
        lines.extend(f"- [ ] {check}" for check in CHECKLISTS[key] + fmt["checklist"][key])
        lines.append("")
    lines.extend(
        [
            "## 数据记录",
            "",
            "- [ ] 发布后 1 小时记录播放/点赞/评论",
            "- [ ] 24 小时记录完播率、涨粉、流量来源",
            "- [ ] 7 天记录长尾数据",
            "- [ ] 把数据填入 CSV，在数据中心导入，或 `python -m copilot metrics import --file data/metrics.csv`",
        ]
    )
    path = folder / "publish_checklist.md"
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return lines


def format_plan_for(slug: str, planned: list) -> str:
    return format_plan(planned)


__all__ = [
    "brief_path",
    "build_storyboard",
    "create_episode",
    "format_plan_for",
    "generation_inputs",
    "get_episode",
    "list_episodes",
    "list_shots",
    "load_brief",
    "load_manifest",
    "parse_shots",
    "plan",
    "provider_factory",
    "publish_checklist",
    "run_generation_job",
    "save_brief",
    "timeline_clips",
    "update_episode",
    "update_shot",
    "write_jianying_draft",
    "write_metadata",
]
