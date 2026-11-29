from __future__ import annotations

# Platform rules that are the same for every content format. Format-specific items
# (tags, partition, source/credit requirements) live in copilot/formats.py.

PLATFORMS = {
    "douyin": {
        "label": "抖音",
        "max_title": 30,
        "max_tags": 5,
        "aspect": "9:16",
        "notes": "竖屏原生；前 3 秒钩子；标题短、口语化；话题 3-5 个。",
    },
    "bilibili": {
        "label": "B站",
        "max_title": 80,
        "max_tags": 10,
        "aspect": "9:16（或 16:9 特别版）",
        "notes": "标题可信息密度更高；简介写清来源与 AI 声明；分区按内容格式选择。",
    },
}

CHECKLISTS = {
    "douyin": [
        "画面/配音已按平台要求添加“内容由 AI 生成”标识",
        "标题 ≤30 字，前 3 秒有钩子",
        "话题 3-5 个：元数据里的默认标签 + 本期关键词",
        "封面字 6-12 字，主体完整、不遮挡",
        "音乐来自抖音/剪映商用曲库",
        "无其他平台水印；未使用未授权的真人肖像或影视/音乐作品素材",
        "发布后 1-2 小时回复评论，记录 1h/24h/7d 数据",
    ],
    "bilibili": [
        "标题 ≤80 字，系列名 + 本期看点",
        "分区按元数据里的分区填写；标签 ≤10 个",
        "简介写清 AI 辅助声明、来源/署名",
        "封面 16:9 或竖屏版，字不打在安全区外",
        "BGM 使用 B站曲库或已授权音乐",
        "合集/系列已创建，本期归入对应合集",
        "AIGC 标识按 B站规则声明",
        "发布后维护弹幕/评论，记录 24h/7d 数据",
    ],
}
