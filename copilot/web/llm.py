from __future__ import annotations

import json
import os
import urllib.request

from ..formats import get_format


def available() -> bool:
    return bool(os.environ.get("OPENAI_BASE_URL") and os.environ.get("OPENAI_API_KEY"))


def info() -> dict:
    return {
        "available": available(),
        "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        "base_url": os.environ.get("OPENAI_BASE_URL", ""),
    }


def chat(messages: list[dict], temperature: float = 0.7) -> str:
    base = os.environ["OPENAI_BASE_URL"].rstrip("/")
    body = {
        "model": os.environ.get("OPENAI_MODEL", "gpt-4o-mini"),
        "messages": messages,
        "temperature": temperature,
    }
    req = urllib.request.Request(
        f"{base}/chat/completions",
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {os.environ['OPENAI_API_KEY']}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=120) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return data["choices"][0]["message"]["content"]


def suggest_shot_descriptions(brief: dict, episode: dict, shots: list[dict], count: int = 20) -> list[str]:
    fmt = get_format(brief.get("format") or episode.get("format"))
    beats = [f"{b.get('name', '')}（{int(float(b.get('ratio', 0)) * 100)}%）：{b.get('goal', '')}" for b in brief.get("beats", [])]
    style = brief.get("style", "")
    extra = []
    for key in ("song", "characters", "key_facts", "scenes", "pixel_style"):
        if brief.get(key):
            extra.append(f"{key}: {json.dumps(brief[key], ensure_ascii=False)}")
    system = (
        f"你是短视频分镜师。内容格式：{fmt['label']}。只输出 JSON 数组，不要解释。"
        "每个元素是一个镜头的纯画面描述（不含风格词、不含时长/画幅，这些由系统拼接），一句话，30-80 字，中文，具体到景别、动作、光线。"
    )
    user = (
        f"标题：{episode.get('title', '')}\n钩子：{brief.get('hook', '')}\n主题：{brief.get('thesis', '')}\n"
        f"风格：{style}\n节拍：{'；'.join(beats)}\n" + "\n".join(extra)
        + f"\n\n请为接下来的 {count} 个镜头各写一条画面描述，按顺序输出 {count} 条。"
    )
    raw = chat(
        [{"role": "system", "content": system}, {"role": "user", "content": user}],
        temperature=0.6,
    )
    start, end = raw.find("["), raw.rfind("]")
    if start == -1 or end == -1:
        raise ValueError("LLM 没有返回 JSON 数组")
    items = json.loads(raw[start : end + 1])
    if not isinstance(items, list):
        raise ValueError("LLM 返回的不是数组")
    return [str(x).strip() for x in items if str(x).strip()]
