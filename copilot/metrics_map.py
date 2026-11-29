from __future__ import annotations

import csv
import io
import re
from pathlib import Path
from typing import Any

from . import config
from .analytics import CSV_FIELDS, insert_rows
from .config import load_json
from .db import db

META_FIELDS = ["episode_slug", "title", "published_at", "captured_at", "hours_since_publish"]
ALL_FIELDS = [*META_FIELDS, *CSV_FIELDS]
RATE_FIELDS = {"completion_rate"}
FLOAT_FIELDS = {"avg_watch_sec", "completion_rate"}

_WS = re.compile(r"[\s_\-（）()：:/\\.]+")
_CN_UNITS = {"万": 10_000, "w": 10_000, "W": 10_000, "亿": 100_000_000}


def _norm(value: Any) -> str:
    return _WS.sub("", str(value or "")).lower()


def field_map() -> dict:
    # Read on each call from the workspace in use, so a column map edited in that workspace takes effect.
    return load_json(config.CONFIG_DIR / "metrics_fields.json")


def aliases_for(platform: str) -> dict[str, list[str]]:
    platforms = field_map()["platforms"]
    return platforms[platform]["aliases"] if platform in platforms else {}


def detect_platform(filename: str, header: list[str], default: str = "douyin") -> str:
    haystack = _norm(filename) + "|" + _norm(" ".join(header))
    for key, spec in field_map()["platforms"].items():
        if any(_norm(hint) in haystack for hint in spec.get("hints", [])):
            return key
    return default


def map_columns(header: list[str], platform: str, overrides: dict | None = None) -> dict[str, str]:
    alias_index: dict[str, str] = {}
    for field, names in aliases_for(platform).items():
        for name in names:
            alias_index.setdefault(_norm(name), field)
    mapping: dict[str, str] = {}
    for column in header:
        field = alias_index.get(_norm(column))
        if field and field not in mapping.values():
            mapping[column] = field
    for column, field in (overrides or {}).items():
        if not field:
            mapping.pop(column, None)
        elif column in header and field in ALL_FIELDS:
            mapping[column] = field
    return mapping


def parse_number(value: Any) -> float | None:
    text = str(value if value is not None else "").strip().replace(",", "")
    if not text or text.lower() in ("nan", "none", "--", "-"):
        return None
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*([万亿wW亿]?)", text)
    if m:
        return float(m.group(1)) * _CN_UNITS.get(m.group(2), 1)
    m = re.fullmatch(r"(-?\d+(?:\.\d+)?)\s*%", text)
    if m:
        return float(m.group(1)) / 100
    m = re.fullmatch(r"(\d{1,2}):(\d{1,2})(?::(\d{1,2}))?", text)
    if m:
        if m.group(3) is not None:
            return float(int(m.group(1)) * 3600 + int(m.group(2)) * 60 + int(m.group(3)))
        return float(int(m.group(1)) * 60 + int(m.group(2)))
    try:
        return float(text)
    except ValueError:
        return None


def clean(value: Any, field: str) -> Any:
    if field in ("episode_slug", "title", "published_at", "captured_at"):
        text = str(value or "").strip()
        return text or None
    number = parse_number(value)
    if number is None:
        return None
    if field in RATE_FIELDS and number > 1:
        number = number / 100
    if field in FLOAT_FIELDS or field == "hours_since_publish":
        return round(number, 4)
    return int(number)


def _decode(raw: bytes, encoding: str | None) -> str:
    for enc in [encoding, "utf-8-sig", "utf-8", "gb18030"]:
        if not enc:
            continue
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def read_csv(text_or_path: str, filename: str = "", encoding: str | None = None) -> tuple[list[str], list[dict]]:
    """Read a CSV export into a header and a list of rows.

    A row with a different number of cells than the header is an error. It used to be lined up
    by position, so a row that was one cell short silently shifted every later value one column
    to the left: a watch time landed in the completion column and the numbers still looked
    plausible. Only fully empty trailing cells are tolerated (some exports pad short lines).
    """
    if isinstance(text_or_path, (str, Path)) and (isinstance(text_or_path, Path) or ("\n" not in text_or_path and Path(text_or_path).exists())):
        path = Path(text_or_path)
        raw = path.read_bytes()
        filename = filename or path.name
    elif isinstance(text_or_path, bytes):
        raw = text_or_path
    else:
        raw = str(text_or_path).encode("utf-8")
    text = _decode(raw, encoding)
    first_line = next((line for line in text.splitlines() if line.strip()), "")
    delimiter = ";" if first_line.count(";") > first_line.count(",") else ","
    reader = csv.reader(io.StringIO(text), delimiter=delimiter)
    rows_iter = iter(reader)
    try:
        header = [h.strip() for h in next(rows_iter)]
    except StopIteration:
        return [], []
    rows: list[dict] = []
    for line_no, values in enumerate(rows_iter, start=2):
        while values and str(values[-1]).strip() == "":
            # Trailing empties are removed only down to the header width; see the check below.
            if len(values) <= len(header):
                break
            values.pop()
        if not any(str(v).strip() for v in values):
            continue
        if len(values) != len(header):
            raise ValueError(
                f"{filename or 'CSV'} 第 {line_no} 行有 {len(values)} 列，表头有 {len(header)} 列；"
                "列数不一致会让数值整体错位，请修正后再导入"
            )
        keys = [(k.strip() if k else k) for k in header]
        rows.append({k: v for k, v in zip(keys, values)})
    return header, rows


def normalize_rows(rows: list[dict], mapping: dict[str, str], platform: str) -> list[dict]:
    out = []
    for row in rows:
        item: dict[str, Any] = {"platform": platform}
        for column, field in mapping.items():
            item[field] = clean(row.get(column), field)
        out.append(item)
    return out


def match_episodes(rows: list[dict], episodes: list[dict]) -> tuple[list[dict], list[str]]:
    by_title = {str(e["title"]).strip(): e["slug"] for e in episodes}
    unmatched = []
    for row in rows:
        if row.get("episode_slug"):
            continue
        slug = by_title.get(str(row.get("title") or "").strip())
        if slug:
            row["episode_slug"] = slug
        elif row.get("title"):
            unmatched.append(str(row["title"]))
    return rows, unmatched


def preview(
    text_or_path: str,
    filename: str = "",
    platform: str | None = None,
    encoding: str | None = None,
    overrides: dict | None = None,
    limit: int = 5,
) -> dict:
    header, rows = read_csv(text_or_path, filename, encoding)
    if not header:
        raise ValueError("CSV 没有表头")
    platform = platform or detect_platform(filename, header)
    mapping = map_columns(header, platform, overrides)
    normalized = normalize_rows(rows, mapping, platform)
    with db() as conn:
        episodes = [dict(r) for r in conn.execute("SELECT slug, title FROM episodes").fetchall()]
    normalized, unmatched = match_episodes(normalized, episodes)
    mapped_fields = set(mapping.values())
    known = {e["slug"] for e in episodes}
    unknown_slugs = sorted({r["episode_slug"] for r in normalized if r.get("episode_slug") and r["episode_slug"] not in known})
    warnings = []
    if "episode_slug" not in mapped_fields and "title" not in mapped_fields:
        warnings.append("没有能定位剧集的列（episode_slug 或 标题），无法导入")
    if "views" not in mapped_fields:
        warnings.append("没有映射到播放量列")
    if unmatched:
        warnings.append(f"{len(unmatched)} 行按标题找不到剧集，例如：{unmatched[:3]}")
    if unknown_slugs:
        warnings.append(f"这些 slug 本地不存在：{unknown_slugs[:5]}")
    blocking = [w for w in warnings if not w.startswith(f"{len(unmatched)} 行按标题")]
    return {
        "filename": filename,
        "platform": platform,
        "rows": len(rows),
        "columns": header,
        "mapping": mapping,
        "unmapped_columns": [c for c in header if c not in mapping],
        "missing_fields": [f for f in ALL_FIELDS if f not in mapped_fields],
        "preview": normalized[:limit],
        "warnings": warnings,
        "can_import": not blocking,
    }


def import_mapped(
    text_or_path: str,
    filename: str = "",
    platform: str | None = None,
    encoding: str | None = None,
    overrides: dict | None = None,
) -> dict:
    info = preview(text_or_path, filename, platform, encoding, overrides)
    header, rows = read_csv(text_or_path, filename, encoding)
    normalized = normalize_rows(rows, info["mapping"], info["platform"])
    with db() as conn:
        episodes = [dict(r) for r in conn.execute("SELECT slug, title FROM episodes").fetchall()]
        normalized, _ = match_episodes(normalized, episodes)
        rows_with_slug = [r for r in normalized if r.get("episode_slug")]
        imported = insert_rows(conn, rows_with_slug, default_platform=info["platform"])
    return {"imported": imported, "skipped": len(normalized) - imported, "platform": info["platform"]}
