from __future__ import annotations

from .formats import AIGC_NOTE, DEFAULT_FORMAT, get_format
from .platforms import PLATFORMS


def _clip(text: str, limit: int) -> str:
    text = (text or "").strip()
    if len(text) <= limit:
        return text
    return text[: max(0, limit - 1)].rstrip() + "…"


def _unique(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        item = (item or "").strip()
        if item and item not in seen:
            seen.add(item)
            out.append(item)
    return out


def _text(value) -> str:
    return str(value or "").strip()


def build(account: dict, episode: dict, brief: dict) -> dict:
    fmt_key = episode.get("format") or brief.get("format") or DEFAULT_FORMAT
    fmt = get_format(fmt_key)
    douyin_cfg = PLATFORMS["douyin"]
    bilibili_cfg = PLATFORMS["bilibili"]

    title = _text(episode.get("title"))
    hook = _text(episode.get("hook") or brief.get("hook"))
    series = _text(episode.get("series") or brief.get("series") or fmt["default_series"])
    base_tags = [_text(tag) for tag in brief.get("tags", []) if _text(tag)]
    summary = _text(brief.get("summary") or brief.get("thesis"))
    cover = _text(brief.get("cover_text") or title)

    douyin_title, bili_title = fmt["titles"]({"title": title, "hook": hook, "series": series, "brief": brief})
    extra_tags = fmt["extra_tags"](brief)
    douyin_tags = _unique([f"#{tag}" for tag in extra_tags + fmt["douyin_tags"] + base_tags])[: douyin_cfg["max_tags"]]
    bili_tags = _unique(extra_tags + fmt["bilibili_tags"] + base_tags)[: bilibili_cfg["max_tags"]]

    description = "\n".join(
        part
        for part in (summary, f"{AIGC_NOTE}；{fmt['aigc_note']}".rstrip("；"), *fmt["description_lines"](brief, fmt))
        if part
    )

    return {
        "format": fmt_key,
        "douyin": {
            "platform": "douyin",
            "label": douyin_cfg["label"],
            "title": _clip(douyin_title, douyin_cfg["max_title"]),
            "cover_text": _clip(cover, 12),
            "tags": douyin_tags,
            "description": description,
            "aspect_ratio": douyin_cfg["aspect"],
            "partition": "",
        },
        "bilibili": {
            "platform": "bilibili",
            "label": bilibili_cfg["label"],
            "title": _clip(bili_title, bilibili_cfg["max_title"]),
            "cover_text": _clip(cover, 16),
            "tags": bili_tags,
            "description": description,
            "aspect_ratio": bilibili_cfg["aspect"],
            "partition": fmt["bilibili_partition"],
        },
    }


def to_markdown(metadata: dict, episode: dict) -> str:
    lines = [f"# 发布元数据：{episode.get('title', '')}", ""]
    for key in ("douyin", "bilibili"):
        item = metadata[key]
        lines.extend(
            [
                f"## {item['label']}",
                "",
                f"- 标题：{item['title']}",
                f"- 封面字：{item['cover_text']}",
                f"- 标签：{' '.join(item['tags']) if item['platform'] == 'douyin' else ' / '.join(item['tags'])}",
                f"- 画幅：{item['aspect_ratio']}",
                f"- 分区：{item['partition'] or '无'}",
                "",
                "简介：",
                "",
                item["description"],
                "",
            ]
        )
    return "\n".join(lines)
