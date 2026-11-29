from __future__ import annotations

from .formats import get_format


def build_shots(
    duration_sec: float, brief: dict, shot_sec: float | None = None
) -> list[dict]:
    if duration_sec <= 0:
        raise ValueError("duration_sec must be > 0")
    fmt = get_format(brief.get("format"))
    if shot_sec is None:
        shot_sec = float(fmt["shot_sec"])
    if shot_sec <= 0:
        raise ValueError("shot_sec must be > 0")

    if brief.get("shots"):
        shots = []
        start = 0.0
        for index, shot in enumerate(brief["shots"], start=1):
            length = round(float(shot.get("duration_sec", shot_sec)), 1)
            shots.append(
                {
                    "seq": index,
                    "beat": shot.get("beat", ""),
                    "start_sec": round(start, 1),
                    "duration_sec": length,
                    "goal": shot.get("goal", ""),
                    "description": shot.get("description", ""),
                    "prompt": shot.get("prompt", ""),
                    "model": shot.get("model", ""),
                    "status": shot.get("status", "todo"),
                }
            )
            start += length
        return shots

    beats = brief.get("beats") or [{"name": "全片", "ratio": 1.0, "goal": ""}]
    shots: list[dict] = []
    seq = 1
    start = 0.0

    for beat in beats:
        if beat.get("seconds"):
            beat_sec = float(beat["seconds"])
        else:
            beat_sec = duration_sec * float(beat.get("ratio", 0) or 0)
        if beat_sec <= 0:
            continue

        count = max(1, round(beat_sec / shot_sec))
        per_shot = round(beat_sec / count, 1)
        for _ in range(count):
            shots.append(
                {
                    "seq": seq,
                    "beat": beat.get("name", ""),
                    "start_sec": round(start, 1),
                    "duration_sec": per_shot,
                    "goal": beat.get("goal", ""),
                    "description": "",
                    "prompt": "",
                    "model": "",
                    "status": "todo",
                }
            )
            start += per_shot
            seq += 1

    return shots


def prompt_for(
    description: str,
    style: str,
    camera: str = "",
    character: str = "",
    duration: float = 6.0,
    aspect: str = "9:16",
    tail: str | None = None,
) -> str:
    parts = [style.strip(), description.strip()]
    if character.strip():
        parts.append(f"consistent character: {character.strip()}")
    if camera.strip():
        parts.append(f"camera: {camera.strip()}")
    tail = tail or get_format(None)["prompt_tail"]
    parts.append(tail.format(duration=duration, aspect=aspect))
    return ", ".join(part for part in parts if part)


def fill_prompts(shots: list[dict], brief: dict) -> list[dict]:
    style = str(brief.get("style", "")).strip()
    aspect = str(brief.get("aspect_ratio", "9:16")).strip()
    tail = get_format(brief.get("format"))["prompt_tail"]
    for shot in shots:
        if shot.get("description") and not shot.get("prompt"):
            shot["prompt"] = prompt_for(
                shot["description"],
                style,
                duration=float(shot.get("duration_sec", 6)),
                aspect=aspect,
                tail=tail,
            )
    return shots


def _timecode(seconds: float) -> str:
    seconds = int(round(seconds))
    return f"{seconds // 60}:{seconds % 60:02d}"


def to_markdown(episode: dict, brief: dict, shots: list[dict], issues: list[str] | None = None) -> str:
    fmt = get_format(brief.get("format") or episode.get("format"))
    lines = [
        f"# {episode.get('title', '')}",
        "",
        f"- 格式：{fmt['label']}",
        f"- 系列：{episode.get('series') or brief.get('series') or ''}",
        f"- 时长：{episode.get('target_duration_sec', '')}s",
        f"- 钩子：{brief.get('hook', '')}",
        f"- 主题：{brief.get('thesis', '')}",
        f"- 风格：{brief.get('style', '')}",
        "",
        "## 分镜",
        "",
        "| # | 节拍 | 起点 | 时长 | 目标 | 画面描述 | 提示词 | 状态 |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for shot in shots:
        desc = str(shot.get("description", "")).replace("|", "\\|")
        prompt = str(shot.get("prompt", "")).replace("|", "\\|")
        lines.append(
            f"| {shot.get('seq')} | {shot.get('beat', '')} | {_timecode(float(shot.get('start_sec', 0)))} | "
            f"{shot.get('duration_sec')}s | "
            f"{shot.get('goal', '')} | {desc} | {prompt} | {shot.get('status', 'todo')} |"
        )

    if issues:
        lines.extend(["", "## 校验", ""])
        lines.extend(f"- {issue}" for issue in issues)

    lines.extend(["", "## 制作提醒", ""])
    lines.extend(f"- {reminder}" for reminder in fmt["reminders"])
    return "\n".join(lines) + "\n"
