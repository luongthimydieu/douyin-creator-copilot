from __future__ import annotations

import re
from typing import Any, Callable

DEFAULT_FORMAT = "history"

CINEMATIC_PROMPT_TAIL = "{duration:g}s, {aspect}, cinematic lighting, natural motion, no text, no watermark"
PIXEL_PROMPT_TAIL = (
    "{duration:g}s, {aspect}, pixel-perfect 16-bit sprite art, limited color palette, dithering, "
    "crisp hard pixel edges, no anti-aliasing, no motion blur, no text, no watermark"
)

PIXEL_STYLE = (
    "16-bit 像素风（SNES 时代），有限色盘、抖动渐变、硬边像素、无抗锯齿；"
    "角色为原创像素形象，不参考真人肖像"
)

AIGC_NOTE = "本视频画面由 AI 生成，已按平台要求标识"


def _text(value: Any) -> str:
    return str(value or "").strip()


# ---------------------------------------------------------------- account helpers


def format_account(account: dict, key: str) -> dict:
    """Per-format account section, falling back to top-level keys.

    `account["formats"][key]` wins; otherwise the legacy top-level field is used.
    """
    section = dict((account.get("formats") or {}).get(key) or {})
    for field in ("audience", "tone", "series", "positioning", "slogan"):
        if field not in section and field in account:
            section[field] = account[field]
    return section


def _default_series(key: str, account: dict) -> str:
    section = format_account(account, key)
    series = section.get("series")
    if isinstance(series, list):
        series = series[0] if series else ""
    return _text(series) or FORMATS[key]["default_series"]


def _audience(key: str, account: dict) -> str:
    return _text(format_account(account, key).get("audience"))


def default_format(account: dict) -> str:
    key = _text(account.get("default_format")) or DEFAULT_FORMAT
    return key if key in FORMATS else DEFAULT_FORMAT


# ---------------------------------------------------------------- shared validation


def _beats_issues(brief: dict) -> list[str]:
    beats = brief.get("beats") or []
    if not beats:
        return []
    ratios = sum(float(beat.get("ratio", 0) or 0) for beat in beats)
    if abs(ratios - 1.0) > 0.02:
        return [f"beats ratio 合计 {ratios:.2f}，应为 1.0"]
    return []


def _common_issues(brief: dict, hook_hint: str = "") -> list[str]:
    issues: list[str] = []
    if not _text(brief.get("hook")):
        issues.append(f"hook 为空：前 3 秒没有钩子{hook_hint}")
    if not _text(brief.get("thesis")):
        issues.append("thesis 为空：这一期到底想说什么")
    if not _text(brief.get("summary")):
        issues.append("WARN: summary 为空：简介/元数据会缺少内容摘要")
    if not brief.get("scenes"):
        issues.append("WARN: scenes 为空：分镜会缺少场景/角色设定")
    issues.extend(_beats_issues(brief))
    return issues


# ---------------------------------------------------------------- shared metadata pieces


def _default_titles(ctx: dict) -> tuple[str, str]:
    title, hook, series = ctx["title"], ctx["hook"], ctx["series"]
    douyin = f"{hook}｜{title}" if hook else title
    bilibili = f"【{series}】{title}｜{hook}" if hook else f"【{series}】{title}"
    return douyin, bilibili


def _default_extra_tags(brief: dict) -> list[str]:
    return []


def _default_description_lines(brief: dict, fmt: dict) -> list[str]:
    sources = [_text(s) for s in brief.get("sources", []) if _text(s)]
    label = fmt.get("sources_label")
    if sources and label:
        return [f"{label}：" + "；".join(sources)]
    if sources:
        return ["；".join(sources)]
    return []


# ---------------------------------------------------------------- history


def _history_brief(episode: dict, account: dict) -> dict:
    return {
        "format": "history",
        "title": episode.get("title", ""),
        "series": episode.get("series") or _default_series("history", account),
        "hook": episode.get("hook") or "",
        "thesis": "",
        "audience": _audience("history", account),
        "emotional_arc": {"start": "", "turn": "", "end": ""},
        "key_facts": [
            {"fact": "", "source": ""},
            {"fact": "", "source": ""},
            {"fact": "", "source": ""},
        ],
        "beats": [
            {"name": "钩子", "ratio": 0.06, "goal": "3 秒内制造悬念/反常识"},
            {"name": "建场", "ratio": 0.12, "goal": "交代时间、地点、人物与问题"},
            {"name": "第一幕", "ratio": 0.24, "goal": "建立处境与冲突"},
            {"name": "第二幕", "ratio": 0.30, "goal": "转折与代价"},
            {"name": "第三幕", "ratio": 0.18, "goal": "选择与结果"},
            {"name": "收束", "ratio": 0.10, "goal": "情感升华 + 开放问题"},
        ],
        "scenes": [{"name": "", "visual": "", "character": ""}],
        "style": "电影感历史复原，克制、温暖、颗粒感，避免过度饱和",
        "aspect_ratio": "9:16",
        "tags": [],
        "cover_text": "",
        "summary": "",
        "sources": [],
    }


def _history_validate(brief: dict) -> list[str]:
    issues = _common_issues(brief)

    facts = [f for f in brief.get("key_facts", []) if _text(f.get("fact"))]
    if len(facts) < 3:
        issues.append(f"key_facts 只有 {len(facts)} 条：历史类建议至少 3 条有来源的事实")

    missing_sources = [
        str(i + 1)
        for i, fact in enumerate(brief.get("key_facts", []))
        if _text(fact.get("fact")) and not _text(fact.get("source"))
    ]
    if missing_sources:
        issues.append(f"key_facts 第 {', '.join(missing_sources)} 条缺少来源")

    return issues


# ---------------------------------------------------------------- pixel mv


def _pixel_mv_brief(episode: dict, account: dict) -> dict:
    return {
        "format": "pixel_mv",
        "title": episode.get("title", ""),
        "series": episode.get("series") or _default_series("pixel_mv", account),
        "hook": episode.get("hook") or "",
        "thesis": "",
        "audience": _audience("pixel_mv", account),
        "song": {"title": "", "artist": "", "album": "", "year": "", "duration_sec": None},
        "original_mv": {"name": "", "year": "", "director": "", "url": ""},
        "music_source": "",
        "rights_note": "粉丝二创致敬，像素角色为原创设计；音乐版权归原权利人所有。",
        "pixel_style": {
            "era": "16-bit SNES",
            "palette": "怀旧暖色、低饱和；夜景偏蓝紫霓虹",
            "canvas": "低分辨率生成后最近邻放大到 1080×1920",
            "post": "像素网格对齐 + 轻微 CRT 扫描线；不要双线性模糊",
        },
        "emotional_arc": {"start": "", "turn": "", "end": ""},
        "characters": [{"name": "", "look": "", "role": ""}],
        "beats": [
            {"name": "前奏", "ratio": 0.06, "goal": "定调：像素标题卡 + 第一个记忆点画面"},
            {"name": "主歌A", "ratio": 0.22, "goal": "叙事铺垫：原 MV 标志性场景 1-3"},
            {"name": "副歌1", "ratio": 0.20, "goal": "视觉高潮：主角 + 核心意象"},
            {"name": "间奏", "ratio": 0.08, "goal": "转场：空镜 / 像素 UI / 场景切换"},
            {"name": "主歌B", "ratio": 0.18, "goal": "推进：新场景或角色关系变化"},
            {"name": "副歌2", "ratio": 0.16, "goal": "再现 + 变奏"},
            {"name": "尾声", "ratio": 0.10, "goal": "收束：定格 + 歌名/致意卡"},
        ],
        "scenes": [{"name": "", "visual": "", "character": ""}],
        "style": PIXEL_STYLE,
        "aspect_ratio": "9:16",
        "tags": [],
        "cover_text": "",
        "summary": "",
        "sources": [],
    }


def _pixel_mv_validate(brief: dict) -> list[str]:
    issues = _common_issues(brief, hook_hint="（为什么是这首歌）")

    song = brief.get("song") or {}
    if not _text(song.get("title")):
        issues.append("song.title 为空：还没定重制哪首歌")
    if not _text(song.get("artist")):
        issues.append("song.artist 为空：不知道原唱是谁")
    if not _text(brief.get("music_source")):
        issues.append("music_source 为空：必须写明音乐来源（抖音曲库 / B站曲库 / 已授权伴奏 / 原创伴奏）")
    if not _text(brief.get("rights_note")):
        issues.append("WARN: rights_note 为空：简介会缺少二创声明")
    if not _text((brief.get("original_mv") or {}).get("url")):
        issues.append("WARN: original_mv.url 为空：建议记录原 MV 链接，逐镜对照时用得上")

    characters = [c for c in brief.get("characters") or [] if _text(c.get("look"))]
    if not characters:
        issues.append("WARN: characters 为空：像素角色没有固定描述，镜头之间形象容易不一致")

    artist = _text(song.get("artist"))
    if artist:
        texts = [_text(c.get("look")) for c in characters] + [_text(brief.get("style"))]
        texts += [
            _text(shot.get(field))
            for shot in brief.get("shots") or []
            for field in ("description", "prompt")
        ]
        if any(artist in text for text in texts):
            issues.append(
                f"WARN: 角色/画面描述里出现歌手名「{artist}」：不要生成真人肖像，改用 characters 里的原创像素角色"
            )

    return issues


_PIXEL_SUFFIXES = ("像素重制版", "像素版")


def _with_pixel_suffix(base: str) -> str:
    """Name the work after ``base``, adding the pixel remake suffix unless it already has one.

    A new pixel_mv episode starts with an empty song title, so the work is named after the
    episode title, and episode titles from the quick start already read ``… 像素重制版``.
    Appending unconditionally produced ``讨厌红楼梦 像素重制版 像素重制版``.
    """
    base = _text(base)
    stripped = re.sub(r"[\s\-－—:：]*$", "", base)
    return stripped if stripped.endswith(_PIXEL_SUFFIXES) else f"{base} 像素重制版".strip()


def _pixel_mv_work_title(brief: dict, title: str) -> str:
    song_title = _text((brief.get("song") or {}).get("title")) or title
    return _with_pixel_suffix(song_title)


def _pixel_mv_titles(ctx: dict) -> tuple[str, str]:
    brief, hook, series = ctx["brief"], ctx["hook"], ctx["series"]
    work_title = _pixel_mv_work_title(brief, ctx["title"])
    artist = _text((brief.get("song") or {}).get("artist"))
    song_title = _text((brief.get("song") or {}).get("title")) or _text(ctx["title"])
    base = re.sub(r"[\s\-－—:：]*$", "", song_title)
    # 抖音 keeps the short form: the song's name plus 像素版, without the hook's longer wording.
    douyin_title = base if base.endswith(_PIXEL_SUFFIXES) else f"{base}像素版"
    douyin = f"{douyin_title}｜{hook}" if hook else douyin_title
    head = f"【{series}】{work_title}" + (f" - {artist}" if artist else "")
    bilibili = f"{head}｜{hook}" if hook else head
    return douyin, bilibili


def _pixel_mv_extra_tags(brief: dict) -> list[str]:
    song = brief.get("song") or {}
    return [tag for tag in (_text(song.get("title")), _text(song.get("artist"))) if tag]


def _pixel_mv_description_lines(brief: dict, fmt: dict) -> list[str]:
    song = brief.get("song") or {}
    song_title = _text(song.get("title"))
    artist = _text(song.get("artist"))
    original = brief.get("original_mv") or {}
    lines = []
    if song_title or artist:
        lines.append("原曲：" + song_title + (f" - {artist}" if artist else ""))
    original_name = _text(original.get("name"))
    if original_name:
        year = _text(original.get("year"))
        lines.append(f"原 MV：{original_name}" + (f"（{year}）" if year else ""))
    if _text(original.get("url")):
        lines.append(_text(original.get("url")))
    music_source = _text(brief.get("music_source"))
    if music_source:
        lines.append(f"音乐来源：{music_source}")
    rights = _text(brief.get("rights_note"))
    if rights:
        lines.append(rights)
    return lines


# ---------------------------------------------------------------- registry

BriefBuilder = Callable[[dict, dict], dict]
Validator = Callable[[dict], list[str]]
Titles = Callable[[dict], tuple[str, str]]
TagHook = Callable[[dict], list[str]]
DescriptionHook = Callable[[dict, dict], list[str]]

FORMATS: dict[str, dict[str, Any]] = {
    "history": {
        "label": "历史情感叙事",
        "description": "用 AI 复原历史场景，旁白讲人的故事；画面 + 旁白，不做口播。",
        "doc": "docs/formats/history-playbook.md",
        "default_series": "人间旧档",
        "default_duration_sec": 180,
        "shot_sec": 6.0,
        "prompt_tail": CINEMATIC_PROMPT_TAIL,
        "brief": _history_brief,
        "validate": _history_validate,
        "aigc_note": "史料与引用见简介。",
        "sources_label": "参考资料",
        "titles": _default_titles,
        "extra_tags": _default_extra_tags,
        "description_lines": _default_description_lines,
        "bilibili_partition": "人文历史",
        "douyin_tags": ["历史", "历史故事", "人文", "AI创作浪潮计划"],
        "bilibili_tags": ["历史", "人文", "历史故事", "AI生成", "故事"],
        "checklist": {
            "douyin": ["史料来源写在简介或置顶评论"],
            "bilibili": ["简介写清史料来源与引用链接"],
        },
        "reminders": [
            "每个镜头 5-8 秒，按节拍填“画面描述”，提示词可自动生成。",
            "历史事实必须回到 key_facts 和来源；不确定的宁可删掉。",
            "先 720p 草稿，选中的关键镜头再出 1080p。",
        ],
    },
    "pixel_mv": {
        "label": "像素 MV 重制",
        "description": "把一首歌的原 MV 用 AI 重绘成 16-bit 像素风，卡原曲节拍逐镜复刻。",
        "doc": "docs/formats/pixel-mv.md",
        "default_series": "像素重制",
        "default_duration_sec": 180,
        "shot_sec": 3.0,
        "prompt_tail": PIXEL_PROMPT_TAIL,
        "brief": _pixel_mv_brief,
        "validate": _pixel_mv_validate,
        "aigc_note": "像素角色为原创设计，未使用真人肖像。",
        "sources_label": "",
        "titles": _pixel_mv_titles,
        "extra_tags": _pixel_mv_extra_tags,
        "description_lines": _pixel_mv_description_lines,
        "bilibili_partition": "音乐",
        "douyin_tags": ["像素风", "AI新星计划"],
        "bilibili_tags": ["像素", "像素风", "AI生成", "音乐", "MV"],
        "checklist": {
            "douyin": [
                "音乐从抖音站内曲库选择原曲，不上传外部音频文件",
                "像素角色为原创设计，没有使用歌手真人肖像或原 MV 截图",
                "简介/置顶评论写明歌曲、歌手与二创声明",
                "镜头切换落在节拍上，副歌第一拍有视觉高潮",
            ],
            "bilibili": [
                "确认 B站曲库有该曲或已获授权，否则改用授权伴奏",
                "简介写明歌曲、歌手、原 MV 年份与二创声明",
                "画面无原 MV 截图直接拼接，角色为原创像素形象",
            ],
        },
        "reminders": [
            "每个镜头 2-4 秒，切换点落在节拍/重音上；副歌处至少一个视觉高潮。",
            "角色只用 characters 里的原创像素形象；描述里不要写歌手真名。",
            "生成后缩到真实像素网格再用最近邻放大，避免“糊成像素感”。",
        ],
    },
}


def format_keys() -> list[str]:
    return list(FORMATS)


def get_format(name: str | None) -> dict:
    key = name or DEFAULT_FORMAT
    if key not in FORMATS:
        raise ValueError(f"unknown format: {key}; choose from {', '.join(FORMATS)}")
    return FORMATS[key]


def brief_template(episode: dict, account: dict) -> dict:
    return get_format(episode.get("format"))["brief"](episode, account)


def validate_brief(brief: dict) -> list[str]:
    return get_format(brief.get("format"))["validate"](brief)
