from __future__ import annotations

import math
from statistics import mean, median

from .db import db

METRICS = ("views", "likes", "comments", "shares", "followers_delta", "completion_rate", "avg_watch_sec", "engagement")
MIN_SAMPLE = 5


def _beta_cf(a: float, b: float, x: float) -> float:
    """Regularized incomplete beta via continued fraction (Numerical Recipes)."""
    MAXIT, EPS, FPMIN = 200, 3e-12, 1e-300
    qab, qap, qam = a + b, a + 1.0, a - 1.0
    c = 1.0
    d = 1.0 - qab * x / qap
    if abs(d) < FPMIN:
        d = FPMIN
    d = 1.0 / d
    h = d
    for m in range(1, MAXIT + 1):
        m2 = 2 * m
        aa = m * (b - m) * x / ((qam + m2) * (a + m2))
        d = 1.0 + aa * d
        if abs(d) < FPMIN:
            d = FPMIN
        c = 1.0 + aa / c
        if abs(c) < FPMIN:
            c = FPMIN
        d = 1.0 / d
        h *= d * c
        aa = -(a + m) * (qab + m) * x / ((a + m2) * (qap + m2))
        d = 1.0 + aa * d
        if abs(d) < FPMIN:
            d = FPMIN
        c = 1.0 + aa / c
        if abs(c) < FPMIN:
            c = FPMIN
        d = 1.0 / d
        delta = d * c
        h *= delta
        if abs(delta - 1.0) < EPS:
            break
    return h


def _betai(a: float, b: float, x: float) -> float:
    if x <= 0:
        return 0.0
    if x >= 1:
        return 1.0
    bt = math.exp(math.lgamma(a + b) - math.lgamma(a) - math.lgamma(b) + a * math.log(x) + b * math.log(1 - x))
    if x < (a + 1) / (a + b + 2):
        return bt * _beta_cf(a, b, x) / a
    return 1.0 - bt * _beta_cf(b, a, 1 - x) / b


def t_two_sided_p(t: float, df: float) -> float:
    if df <= 0 or math.isnan(t):
        return 1.0
    x = df / (df + t * t)
    return _betai(df / 2.0, 0.5, x)


def welch(a: list[float], b: list[float]) -> dict:
    na, nb = len(a), len(b)
    if na < 2 or nb < 2:
        return {"t": None, "p": None, "df": None, "note": "每组至少 2 个样本"}
    ma, mb = mean(a), mean(b)
    va = sum((x - ma) ** 2 for x in a) / (na - 1)
    vb = sum((x - mb) ** 2 for x in b) / (nb - 1)
    se2 = va / na + vb / nb
    if se2 == 0:
        return {"t": None, "p": None, "df": None, "note": "两组数值完全相同"}
    t = (ma - mb) / math.sqrt(se2)
    df = se2**2 / ((va / na) ** 2 / (na - 1) + (vb / nb) ** 2 / (nb - 1))
    return {"t": round(t, 3), "p": round(t_two_sided_p(t, df), 4), "df": round(df, 1)}


def _metric_value(snapshot: dict, metric: str) -> float | int | None:
    """The metric's value in one snapshot. Counts stay integers; rates are floats."""
    if metric == "engagement":
        views = snapshot["views"] or 0
        if not views:
            return None
        interactions = sum(snapshot.get(f) or 0 for f in ("likes", "comments", "shares", "favorites"))
        return interactions / views
    value = snapshot.get(metric)
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return value
    return float(value)


AT_HOURS = 24.0
# How far a snapshot may be from the requested age and still stand in for it. A 1h reading
# is not a fair stand-in for a 24h one, and neither is a 7d reading.
AT_HOURS_TOLERANCE = 0.5


def _snapshot_at(conn, post_id: int, at_hours: float | None) -> dict | None:
    """The snapshot of a post that best answers ``at_hours`` hours after publishing.

    With ``at_hours`` unset the latest snapshot is returned, which is what the table of
    experiments shows. For a comparison that would be wrong: a video published a day ago and
    one published a week ago both have a "latest" snapshot, but they are 24h and 7d readings.
    """
    if at_hours is None:
        row = conn.execute(
            "SELECT * FROM metric_snapshots WHERE post_id = ? ORDER BY captured_at DESC LIMIT 1", (post_id,)
        ).fetchone()
        return dict(row) if row else None
    rows = conn.execute("SELECT * FROM metric_snapshots WHERE post_id = ? ORDER BY captured_at", (post_id,)).fetchall()
    dated = [dict(r) for r in rows if r["hours_since_publish"] is not None]
    if not dated:
        return None
    best = min(dated, key=lambda r: abs(float(r["hours_since_publish"]) - at_hours))
    if abs(float(best["hours_since_publish"]) - at_hours) > AT_HOURS_TOLERANCE * at_hours:
        return None
    return best


def experiment_rows(
    metric: str = "views", platform: str | None = None, at_hours: float | None = None
) -> list[dict]:
    """One row per experiment with its value on ``metric``.

    ``at_hours=None`` reads each post's latest snapshot, for display. Pass an age to read the
    snapshot nearest that age on every post, so that experiments are compared like with like.
    Without a platform the value sums the platforms for count metrics and takes the best one
    for rates; that is fine for a glance at one experiment, and ``compare`` does not use it.
    """
    if metric not in METRICS:
        raise ValueError(f"unknown metric: {metric}; choose from {', '.join(METRICS)}")
    rates = ("completion_rate", "avg_watch_sec", "engagement")
    with db() as conn:
        experiments = [dict(r) for r in conn.execute("SELECT * FROM experiments ORDER BY id").fetchall()]
        out = []
        for exp in experiments:
            if not exp["episode_id"]:
                out.append({**exp, "slug": None, "value": None, "hours": None, "off_target": False})
                continue
            episode = conn.execute("SELECT slug, title, series FROM episodes WHERE id = ?", (exp["episode_id"],)).fetchone()
            posts = conn.execute(
                "SELECT id, platform FROM posts WHERE episode_id = ?" + (" AND platform = ?" if platform else ""),
                (exp["episode_id"], platform) if platform else (exp["episode_id"],),
            ).fetchall()
            value = None
            hours = None
            any_snapshot = False  # the experiment has at least one snapshot, whatever its age
            any_at_age = False  # at least one snapshot is near the age asked for
            for post in posts:
                if not any_snapshot and conn.execute(
                    "SELECT 1 FROM metric_snapshots WHERE post_id = ? LIMIT 1", (post["id"],)
                ).fetchone():
                    any_snapshot = True
                snap = _snapshot_at(conn, post["id"], at_hours)
                if not snap:
                    continue
                any_at_age = True
                v = _metric_value(snap, metric)
                if v is None:
                    continue
                h = snap["hours_since_publish"]
                hours = h if hours is None else max(hours, h or 0)
                if value is None:
                    value = v
                elif metric in rates:
                    value = max(value, v)
                else:
                    value += v
            # The experiment has data, but none near the age being compared. Kept apart from
            # "no data at all" so the UI can say which of the two it is.
            off_target = at_hours is not None and value is None and any_snapshot and not any_at_age
            out.append(
                {
                    **exp,
                    "slug": episode["slug"],
                    "title": episode["title"],
                    "series": episode["series"],
                    "value": value,
                    "hours": hours,
                    "off_target": off_target,
                }
            )
        return out


def _groups(rows: list[dict], variable: str) -> dict[str, list[float]]:
    """Variant -> the values recorded for it. ``rows`` must come from one platform."""
    groups: dict[str, list[float]] = {}
    for row in rows:
        if row["variable"] != variable or row["value"] is None:
            continue
        groups.setdefault(row["variant"] or "(无)", []).append(float(row["value"]))
    return groups


def _pair(a: str, b: str, values: dict[str, list[float]], groups: dict[str, dict]) -> dict:
    w = welch(values[a], values[b])
    diff = (groups[a]["mean"] - groups[b]["mean"]) / groups[b]["mean"] if groups[b]["mean"] else None
    pair = {"a": a, "b": b, "diff_pct": round(diff * 100, 1) if diff is not None else None, **w}
    if groups[a]["n"] < MIN_SAMPLE or groups[b]["n"] < MIN_SAMPLE:
        pair["verdict"] = f"样本不足（{groups[a]['n']} vs {groups[b]['n']}，各需 ≥{MIN_SAMPLE}），不下结论"
    elif diff is None:
        pair["verdict"] = "对照组均值为 0，算不出提升幅度"
    elif w["p"] is not None and w["p"] < 0.05:
        pair["verdict"] = f"{a if diff > 0 else b} 显著更好（p={w['p']}）"
    else:
        pair["verdict"] = "无显著差异"
    return pair


def compare(
    variable: str, metric: str = "views", platform: str | None = None, at_hours: float | None = AT_HOURS
) -> dict:
    """Compare variants of one variable on one metric.

    Every reading is taken at the same age after publishing (``at_hours``, 24h by default), so
    the comparison is not between a day-old video and a week-old one. Without ``platform`` the
    platforms are compared separately rather than pooled: they have different baselines and
    different audiences, and pooling them can pass platform differences off as an effect.
    """
    requested_platform = platform or None
    with db() as conn:
        platforms = [r[0] for r in conn.execute("SELECT DISTINCT platform FROM posts ORDER BY platform").fetchall()]
    scoped = [requested_platform] if requested_platform else platforms
    result: dict = {
        "variable": variable,
        "metric": metric,
        "platform": requested_platform,
        "at_hours": at_hours,
        "groups": {},
        "pairs": [],
        "conclusion": "",
        "skipped": {"no_data": 0, "off_target": 0},
    }
    for name in scoped:
        rows = experiment_rows(metric, name, at_hours)
        attached = [r for r in rows if r["variable"] == variable and r["episode_id"]]
        result["skipped"]["no_data"] += sum(1 for r in attached if r["value"] is None and not r["off_target"])
        result["skipped"]["off_target"] += sum(1 for r in attached if r["off_target"])
        values = _groups(rows, variable)
        groups = {
            k: {"n": len(v), "mean": round(mean(v), 4), "median": round(median(v), 4), "values": [round(x, 4) for x in v]}
            for k, v in values.items()
        }
        keys = list(groups)
        if len(scoped) > 1:
            for k in keys:
                result["groups"][f"{name}:{k}"] = {"platform": name, "variant": k, **groups[k]}
        else:
            result["groups"].update(groups)
        for i in range(len(keys)):
            for j in range(i + 1, len(keys)):
                pair = _pair(keys[i], keys[j], values, groups)
                result["pairs"].append({**pair, "platform": name})
    if not result["pairs"]:
        if result["skipped"]["off_target"] and not result["groups"]:
            result["conclusion"] = (
                f"有 {result['skipped']['off_target']} 条实验没有发布后 {at_hours:g} 小时前后的数据；"
                f"先等数据到齐（容差 ±{AT_HOURS_TOLERANCE:.0%}），或用 --at-hours 换一个对比时点"
            )
        else:
            result["conclusion"] = f"没有变量「{variable}」的成对数据；用 experiment add 记录后再导入数据"
    else:
        result["conclusion"] = "；".join(
            f"{p['platform']} {p['a']} vs {p['b']}：{p['verdict']}" for p in result["pairs"]
        )
    return result
