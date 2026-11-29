from __future__ import annotations

import re
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from . import config
from .config import load_json
from .db import comment_dedupe_key, db, normalise_timestamp
from .metrics_map import _norm, clean, field_map, read_csv

CJK = re.compile(r"[\u4e00-\u9fff]+")
ASCII_WORD = re.compile(r"[A-Za-z0-9#][A-Za-z0-9_#]{1,}")
HASHTAG = re.compile(r"#([^\s#]+)")


def lexicon() -> dict:
    # The folder is read on each call so that it follows the workspace in use (COPILOT_HOME,
    # serve --workspace): a lexicon bound at import kept pointing at the first workspace.
    return load_json(config.CONFIG_DIR / "sentiment.json")


def comment_mapping(header: list[str]) -> dict[str, str]:
    alias_index = {}
    for field, names in field_map().get("comments", {}).get("aliases", {}).items():
        for name in names:
            alias_index.setdefault(_norm(name), field)
    mapping = {}
    for column in header:
        field = alias_index.get(_norm(column))
        if field and field not in mapping.values():
            mapping[column] = field
    return mapping


def import_comments(text_or_path: str, filename: str = "", encoding: str | None = None, default_platform: str = "douyin") -> dict:
    header, rows = read_csv(text_or_path, filename, encoding)
    mapping = comment_mapping(header)
    if "text" not in mapping.values():
        raise ValueError("CSV 里找不到评论内容列（评论内容/评论/text/content）")
    imported = skipped = duplicates = 0
    with db() as conn:
        episodes = {str(e["title"]).strip(): e for e in conn.execute("SELECT id, slug, title FROM episodes").fetchall()}
        for row in rows:
            item = {field: row.get(column) for column, field in mapping.items()}
            slug = str(item.get("episode_slug") or "").strip()
            episode = None
            if slug:
                hit = conn.execute("SELECT id, slug, title FROM episodes WHERE slug = ?", (slug,)).fetchone()
                episode = dict(hit) if hit else None
            elif item.get("title"):
                episode = episodes.get(str(item["title"]).strip())
            if not episode:
                skipped += 1
                continue
            platform = str(item.get("platform") or default_platform).strip()
            post = conn.execute(
                "SELECT id FROM posts WHERE episode_id = ? AND platform = ?", (episode["id"], platform)
            ).fetchone()
            text = str(item.get("text") or "").strip()
            if not text:
                skipped += 1
                continue
            created_at = normalise_timestamp(str(item.get("created_at") or ""))
            dedupe_key = comment_dedupe_key(platform, item.get("author"), text, created_at)
            cur = conn.execute(
                """
                INSERT OR IGNORE INTO comments (post_id, platform, author, text, likes, created_at, dedupe_key)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (post["id"] if post else None, platform, str(item.get("author") or ""), text,
                 clean(item.get("likes"), "likes"), created_at or None, dedupe_key),
            )
            if cur.rowcount == 0:
                duplicates += 1
            else:
                imported += 1
    tag_all()
    return {"imported": imported, "skipped": skipped, "duplicates": duplicates}


def tokenize(text: str, stop: set[str]) -> list[str]:
    tokens: list[str] = []
    for tag in HASHTAG.findall(text):
        tokens.append(f"#{tag}")
    for word in ASCII_WORD.findall(text):
        w = word.lower()
        if len(w) >= 2 and w not in stop and not w.startswith("#"):
            tokens.append(w)
    for run in CJK.findall(text):
        if len(run) == 1:
            continue
        if len(run) <= 3 and run not in stop:
            tokens.append(run)
        for n in (2, 3):
            if len(run) >= n:
                for i in range(len(run) - n + 1):
                    gram = run[i : i + n]
                    if gram not in stop and not all(ch in stop for ch in gram):
                        tokens.append(gram)
    return tokens


def analyze(text: str, lex: dict) -> tuple[str, list[str]]:
    positive = sum(1 for w in lex["positive"] if w in text)
    negative = sum(1 for w in lex["negative"] if w in text)
    sentiment = "positive" if positive > negative else "negative" if negative > positive else "neutral"
    tags = [name for name, words in lex["needs"].items() if any(w in text for w in words)]
    return sentiment, tags


def tag_all() -> int:
    lex = lexicon()
    with db() as conn:
        rows = conn.execute("SELECT id, text FROM comments").fetchall()
        for row in rows:
            sentiment, tags = analyze(row["text"] or "", lex)
            conn.execute(
                "UPDATE comments SET sentiment = ?, topic = ? WHERE id = ?",
                (sentiment, ",".join(tags), row["id"]),
            )
        return len(rows)


def _phrases(run: str, hot: set[str], max_len: int = 12) -> list[str]:
    """Longest recurring phrases inside one Chinese run.

    ``hot`` holds the 2-character windows that reach the minimum count across the corpus. A
    window that never repeats cannot be part of a recurring phrase, so it is skipped. From each
    remaining position the phrase is extended to the right as long as every added 2-character
    window is also hot, which yields whole phrases such as ``什么时候更新下一集`` instead of the
    overlapping fragments of it that a fixed n-gram size produces.
    """
    out: list[str] = []
    seen: set[tuple[int, int]] = set()
    i = 0
    n = len(run)
    while i < n - 1:
        if run[i : i + 2] not in hot:
            i += 1
            continue
        end = i + 2
        while end < n and run[end - 1 : end + 1] in hot and end + 1 - i <= max_len:
            end += 1
        span = (i, end)
        if span not in seen:
            seen.add(span)
            out.append(run[i:end])
        i = end
    return out


def clusters(days: int | None = 7, episode_slug: str | None = None, top: int = 25, min_count: int = 2) -> list[dict]:
    """Rank recurring terms in comments.

    Chinese has no word boundaries, so terms come from repeated character windows rather than
    from a tokenizer. Two passes keep the output readable: 2-character windows are counted
    first and only the ones that recur are grown into phrases (``_phrases``), so a phrase and
    the arbitrary slices inside it are never reported side by side. A phrase is dropped when a
    longer phrase occurs in every comment it does, because it then adds nothing. A shorter term
    that also stands on its own (``更新`` in five comments, ``更新下一集`` in two) survives.
    """
    lex = lexicon()
    stop = set(lex["stopwords"])
    sql = """
        SELECT c.id, c.text, c.likes, c.sentiment, c.topic, e.slug, e.title
        FROM comments c
        LEFT JOIN posts p ON p.id = c.post_id
        LEFT JOIN episodes e ON e.id = p.episode_id
        WHERE 1=1
    """
    params: list[Any] = []
    if days:
        # Comment timestamps are stored through normalise_timestamp (``2026-11-26 08:12:00``), so the
        # cutoff must use the same layout: as text, ``2026-11-26 08:12:00`` sorts before
        # ``2026-11-26T00:00:00`` because a space is smaller than ``T``.
        cutoff = datetime.now() - timedelta(days=days)
        sql += " AND (c.created_at IS NULL OR c.created_at = '' OR c.created_at >= ?)"
        params.append(cutoff.strftime("%Y-%m-%d %H:%M:%S"))
    if episode_slug:
        sql += " AND e.slug = ?"
        params.append(episode_slug)
    with db() as conn:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

    # Frequency alone decides whether a window is hot. Stopwords are applied only when a term is
    # reported: filtering them out of the windows would cut every phrase that happens to contain
    # one (``什么时候更新下一集`` lost ``什么`` and ``时候`` and came out as ``候更新下一集``).
    window_docs: dict[str, set[int]] = {}
    for row in rows:
        text = row["text"] or ""
        windows = {run[i : i + 2] for run in CJK.findall(text) for i in range(len(run) - 1)}
        for window in windows:
            window_docs.setdefault(window, set()).add(row["id"])
    hot = {w for w, docs in window_docs.items() if len(docs) >= min_count}
    # Lexicon words are curated by hand, so they are always kept and never treated as fragments.
    protected = {w.strip() for group in ("positive", "negative") for w in lex[group]}
    protected |= {w.strip() for words in lex["needs"].values() for w in words}

    index: dict[str, dict] = {}
    for row in rows:
        text = row["text"] or ""
        sentiment, tags = analyze(text, lex)
        # Hashtags, latin words and lexicon words are terms in their own right. Chinese n-grams
        # are not: on their own they are arbitrary slices (``下一`` from ``下一集`` and
        # ``下一期``), so only the recurring phrases grown by ``_phrases`` are admitted.
        terms = {t for t in tokenize(text, stop) if t.startswith("#") or t.isascii()}
        terms.update(w for w in protected if w in text)
        for run in CJK.findall(text):
            terms.update(_phrases(run, hot))
        for token in terms:
            entry = index.setdefault(
                token, {"term": token, "count": 0, "likes": 0, "slug": row["slug"], "examples": [], "tags": Counter(), "docs": set()}
            )
            entry["count"] += 1
            entry["likes"] += row["likes"] or 0
            entry["tags"].update(tags)
            entry["docs"].add(row["id"])
            if len(entry["examples"]) < 3 and text not in entry["examples"]:
                entry["examples"].append(text[:80])

    def stopword(term: str) -> bool:
        return term in stop or (len(term) <= 3 and all(ch in stop for ch in term))

    candidates = [e for e in index.values() if e["count"] >= min_count and not stopword(e["term"])]
    longer = sorted(candidates, key=lambda e: -len(e["term"]))

    def fragment(entry: dict) -> bool:
        term = entry["term"]
        if term in protected or term.startswith("#") or not CJK.search(term):
            return False
        for other in longer:
            if other is entry or len(other["term"]) <= len(term):
                continue
            if term in other["term"] and entry["docs"] <= other["docs"]:
                return True
        return False

    ranked = [
        {
            "term": entry["term"],
            "count": entry["count"],
            "likes": entry["likes"],
            "slug": entry["slug"],
            "tags": [t for t, _ in entry["tags"].most_common(2)],
            "examples": entry["examples"],
        }
        for entry in candidates
        if not fragment(entry)
    ]
    ranked.sort(key=lambda e: (-e["count"], -e["likes"]))
    return ranked[:top]


def summary(episode_slug: str | None = None) -> dict:
    with db() as conn:
        sql = """
            SELECT c.sentiment, c.topic, COUNT(*) AS n FROM comments c
            LEFT JOIN posts p ON p.id = c.post_id
            LEFT JOIN episodes e ON e.id = p.episode_id WHERE 1=1
        """
        params: list[Any] = []
        if episode_slug:
            sql += " AND e.slug = ?"
            params.append(episode_slug)
        rows = conn.execute(sql + " GROUP BY c.sentiment, c.topic", params).fetchall()
    sentiments: Counter = Counter()
    topics: Counter = Counter()
    total = 0
    for row in rows:
        total += row["n"]
        sentiments[row["sentiment"] or "untagged"] += row["n"]
        for tag in (row["topic"] or "").split(","):
            if tag:
                topics[tag] += row["n"]
    return {"total": total, "sentiment": dict(sentiments), "topics": dict(topics.most_common())}
