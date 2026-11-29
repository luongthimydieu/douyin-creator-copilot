from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from . import config, workflow
from .analytics import format_console, import_csv, suggest_topics, weekly_report
from .comments import clusters as comment_clusters
from .comments import import_comments
from .comments import summary as comment_summary
from .cost import estimate, format_estimate
from .db import db, init_db
from .formats import FORMATS, default_format, get_format, validate_brief
from .generate import GenerationBusy, ManifestError, format_plan, load_manifest, manifest_cost, parse_shots
from .metadata import to_markdown as metadata_markdown
from .metrics_map import import_mapped, preview as preview_mapping, read_csv
from .providers import PROVIDERS, ProviderError, create as create_provider
from .providers.http import sha256_text
from .stats import compare, experiment_rows


def _print_json(data: dict) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _episode(conn, slug: str) -> dict:
    row = conn.execute("SELECT * FROM episodes WHERE slug = ?", (slug,)).fetchone()
    if not row:
        raise SystemExit(f"episode not found: {slug}")
    return dict(row)


def _brief_path(slug: str):
    return config.episode_dir(slug) / "brief.json"


def _load_brief(slug: str) -> dict:
    path = _brief_path(slug)
    if not path.exists():
        raise SystemExit(f"brief not found: {path}")
    return config.load_json(path)


def cmd_init(args) -> None:
    init_db()
    config.ensure_dirs()
    print(f"initialized: {config.DB_PATH}")


def cmd_account(args) -> None:
    _print_json(config.account())


def _topic_row(row) -> str:
    fmt = row["format"]
    return (
        f"#{row['id']:<3} [{row['status']}] {row['title']} | 格式: {get_format(fmt)['label'] if fmt else '默认'} "
        f"| 系列: {row['series'] or '-'} | 热度 {row['heat']} | 契合 {row['fit']} | 来源: {row['source'] or '-'}"
    )


def cmd_topic_add(args) -> None:
    if args.format and args.format not in FORMATS:
        raise SystemExit(f"unknown format: {args.format}; choose from {', '.join(FORMATS)}")
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO topics (title, series, angle, source, heat, fit, format) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (args.title, args.series or "", args.angle or "", args.source or "", args.heat, args.fit, args.format or None),
        )
    print(f"topic #{cur.lastrowid} added: {args.title}")


def cmd_topic_list(args) -> None:
    with db() as conn:
        rows = conn.execute("SELECT * FROM topics ORDER BY id DESC").fetchall()
    if not rows:
        print("no topics")
        return
    for row in rows:
        print(_topic_row(row))


def cmd_episode_new(args) -> None:
    fmt_key = args.format or default_format(config.account())
    fmt = get_format(fmt_key)
    try:
        episode = workflow.create_episode(
            args.title, fmt_key, series=args.series or "", hook=args.hook or "", duration=args.duration, slug=args.slug
        )
    except ValueError as exc:
        raise SystemExit(str(exc))
    print(f"episode created: {episode['slug']} [{fmt['label']}]")
    print(f"brief: {workflow.brief_path(episode['slug'])}")


def cmd_episode_list(args) -> None:
    rows = workflow.list_episodes()
    if not rows:
        print("no episodes")
        return
    for row in rows:
        fmt = get_format(row.get("format"))
        print(
            f"{row['slug']} | {row['title']} | [{fmt['label']}] | {row['series'] or '-'} | "
            f"{row['target_duration_sec']}s | {row['status']}"
        )


def cmd_episode_show(args) -> None:
    episode = workflow.get_episode(args.slug)
    if not episode:
        raise SystemExit(f"episode not found: {args.slug}")
    episode["brief_exists"] = workflow.brief_path(args.slug).exists()
    _print_json(episode)


def cmd_brief_show(args) -> None:
    brief = _load_brief(args.slug)
    _print_json(brief)
    issues = validate_brief(brief)
    print("\n校验:")
    if issues:
        for issue in issues:
            print(f"- {issue}")
    else:
        print("- OK")


def cmd_brief_validate(args) -> None:
    issues = validate_brief(_load_brief(args.slug))
    if not issues:
        print("OK")
        return
    for issue in issues:
        print(f"- {issue}")
    raise SystemExit(1)


def cmd_storyboard_build(args) -> None:
    result = workflow.build_storyboard(args.slug, duration=args.duration, shot_sec=args.shot_sec)
    print(f"storyboard built: {len(result['shots'])} shots, {result['total_sec']:.1f}s")
    print(f"file: {config.episode_dir(args.slug) / 'storyboard.md'}")


def cmd_shots_list(args) -> None:
    rows = workflow.list_shots(args.slug)
    if not rows:
        print("no shots; run storyboard build first")
        return
    start = 0.0
    for row in rows:
        print(
            f"{row['seq']:>2} | {row['beat'] or '-':<6} | {int(start // 60)}:{int(start % 60):02d} | "
            f"{row['duration_sec']:>4.1f}s | {row['status']:<6} | {row['description'] or '(待填)'}"
        )
        start += float(row["duration_sec"] or 0)


def cmd_cost(args) -> None:
    duration = args.duration
    if args.episode:
        episode = workflow.get_episode(args.episode)
        if not episode:
            raise SystemExit(f"episode not found: {args.episode}")
        duration = float(
            episode["target_duration_sec"] or duration or get_format(episode.get("format"))["default_duration_sec"]
        )
    if not duration:
        raise SystemExit("--duration or --episode is required")
    result = estimate(float(duration), args.profile, config.pricing(), args.overhead)
    print(format_estimate(result))


def cmd_generate(args) -> None:
    selected = parse_shots(args.shots)
    try:
        planned = workflow.plan(
            args.slug, model_key=args.model or None, resolution=args.resolution or None, selected=selected, force=args.force
        )
        print(format_plan(planned))
        if args.dry_run:
            return
        summary = workflow.run_generation_job(
            args.slug,
            log=print,
            provider_override=args.provider,
            model_key=args.model or None,
            resolution=args.resolution or None,
            selected=selected,
            force=args.force,
            max_cost=args.max_cost,
            retries=args.retries,
            poll_interval=args.poll_interval,
            timeout=args.timeout,
            with_audio=args.with_audio,
        )
    except ValueError as exc:
        raise SystemExit(str(exc))
    print(
        f"\n提交 {summary['submitted']} | 恢复 {summary['resumed']} | 完成 {summary['generated']} | "
        f"失败 {summary['failed']} | 等待中 {summary['pending']} | 跳过 {sum(summary['skipped'].values())}"
    )
    if summary.get("uncertain"):
        print(
            f"结果不明 {summary['uncertain']}：提交后没有收到答复，没有重复提交。"
            "请到平台后台确认是否已生成；确认没有后，用 --force 重新提交"
        )
    if summary.get("download_failed"):
        print(f"下载失败 {summary['download_failed']}：视频已经生成，再运行一次只会重新下载，不会重新生成")
    # Two figures on purpose: what produced a file, and what was submitted. The second is the
    # most the platform could have charged, and the two differ by every failed and retried attempt.
    print(
        f"本次已生成素材 ¥{summary['cost_cny']:.2f}；"
        f"加上失败和重试的提交，这一集共提交 ¥{summary['submitted_cost_cny']:.2f}。清单 {summary['manifest']}"
    )
    if summary["uncertain"] or summary["download_failed"] or summary["failed"] or summary["pending"]:
        raise SystemExit(1)


def cmd_assets(args) -> None:
    episode, shots, folder = workflow.generation_inputs(args.slug)
    manifest = load_manifest(folder / "assets.json", args.slug)
    entries = sorted(manifest["shots"].values(), key=lambda e: int(e.get("seq", 0)))
    if not entries:
        print("no assets; run generate first")
        return
    current_sha = {int(shot["seq"]): sha256_text(str(shot.get("prompt") or "")) for shot in shots}
    cost = manifest_cost(manifest)
    print(f"{'#':>3} {'状态':<18}{'模型':<18}{'分辨率':<7}{'秒':>4}{'已提交':>8}{'次数':>4}  {'版本':>4}  文件 / 备注")
    for entry in entries:
        seq = int(entry["seq"])
        notes = []
        if entry.get("status") == "generated" and entry.get("prompt_sha") != current_sha.get(seq):
            notes.append("提示词已修改，当前文件是旧版本")
        if entry.get("error"):
            notes.append(entry["error"])
        attempts = len(entry.get("submissions") or [])
        print(
            f"{seq:>3} {entry.get('status', '-'):<18}{entry.get('model_label') or entry.get('model', '-'):<18}{entry.get('resolution', '-'):<7}"
            f"{entry.get('generated_sec', 0):>4}{cost['per_shot_cny'].get(str(seq), 0.0):>8.2f}{attempts or '-':>4}  "
            f"v{entry.get('prompt_version', 0):<3} "
            f"{Path(entry['file']).name if entry.get('file') else '-'}{'  ' + '；'.join(notes) if notes else ''}"
        )
    print(
        f"\n共提交 ¥{cost['submitted_cny']:.2f}（含失败和重试的提交），其中已生成素材 ¥{cost['generated_cny']:.2f}；"
        f"清单 {folder / 'assets.json'}"
    )


def cmd_draft(args) -> None:
    from . import jianying

    if not args.out:
        print(f"草稿将写入剪映草稿目录: {jianying.default_draft_root()}")
    info = workflow.write_jianying_draft(
        args.slug,
        target_dir=Path(args.out) if args.out else None,
        copy_media=not args.link,
        overwrite=args.force,
    )
    clipped = [c for c in info["clips"] if c.get("shortened")]
    unknown = [c for c in info["clips"] if c.get("duration_unknown")]
    print(f"草稿已写入: {info['dir']}")
    if info.get("archived"):
        print(f"  旧草稿已改名保留（剪过的内容都在里面，确认不需要了可以删）: {info['archived']}")
    print(f"  {len(info['clips'])} 个镜头，共 {info['duration_sec']:.2f} 秒{'，素材已复制进草稿' if info['copied'] else '，草稿引用工作区里的原文件'}")
    for clip in clipped:
        file_sec = (clip.get("probe") or {}).get("duration_us", 0) / 1_000_000
        print(
            f"  注意：第 {clip['index'] + 1} 个素材（{clip['file']}）只有 {file_sec:.2f} 秒，比分镜要求的 {clip['duration_us'] / 1_000_000:.2f} 秒短；"
            "草稿里这个镜头仍占分镜时长，结尾会是定格画面，需要重新生成"
        )
    if unknown:
        print(f"  注意：有 {len(unknown)} 个素材读不出时长，草稿按分镜长度截取，请在剪映里核对")
    if not args.out:
        print("  打开剪映，在草稿列表里找这个名字；如果没出现，见 --help 里的说明")


def cmd_providers(args) -> None:
    pricing = config.pricing()
    for key, provider_cls in PROVIDERS.items():
        provider = create_provider(key)
        models = [m for m in pricing.get("models", {}).values() if m.get("provider") == key]
        state = "已配置" if provider.is_configured() else "缺少 " + ", ".join(provider.missing_credentials())
        print(f"{provider.label}  [{state}]  {provider.base_url}")
        for model in models:
            print(
                f"    {model['label']:<18} model_id={model.get('model_id') or '-'}  "
                f"{model['durations'][0]}-{model['durations'][1]}s  {', '.join(model.get('resolutions', []))}"
                + ("  需要首帧图" if model.get("requires_image") else "")
            )
    print("\n密钥从环境变量或项目根目录 .env 读取；见 .env.example。")


def cmd_serve(args) -> None:
    try:
        import uvicorn  # noqa: F401
        import fastapi  # noqa: F401
    except ImportError:
        raise SystemExit("缺少依赖：py -3.13 -m pip install -e \".[web]\"（fastapi + uvicorn）")
    if args.workspace:
        config.switch_root(args.workspace)
    config.load_env()
    from .web.app import serve

    serve(
        host=args.host,
        port=args.port,
        base_path=args.base_path,
        token=args.token,
        log_level=args.log_level,
    )


def cmd_metadata(args) -> None:
    episode = workflow.get_episode(args.slug)
    if not episode:
        raise SystemExit(f"episode not found: {args.slug}")
    metadata = workflow.write_metadata(args.slug)
    print(metadata_markdown(metadata, episode))


def cmd_publish_checklist(args) -> None:
    workflow.publish_checklist(args.slug)
    print(f"checklist written: {config.episode_dir(args.slug) / 'publish_checklist.md'}")


def cmd_metrics_import(args) -> None:
    mapping = json.loads(args.mapping) if args.mapping else None
    header, _ = read_csv(args.file, encoding=args.encoding)
    if "episode_slug" in header and "views" in header and not mapping and not args.platform:
        count = import_csv(args.file, args.platform or "douyin")
        print(f"imported {count} rows (canonical CSV)")
        return
    info = import_mapped(
        args.file, platform=args.platform or None, encoding=args.encoding, overrides=mapping
    )
    print(f"imported {info['imported']} rows via column mapping ({info['platform']}), skipped {info['skipped']}")


def cmd_metrics_map(args) -> None:
    info = preview_mapping(args.file, platform=args.platform or None, encoding=args.encoding, overrides=json.loads(args.mapping) if args.mapping else None)
    print(f"文件: {info['filename']} | 平台: {info['platform']} | 行数: {info['rows']}")
    print("列映射:")
    for column, field in info["mapping"].items():
        print(f"  {column:<24} -> {field}")
    if info["unmapped_columns"]:
        print(f"未映射的列: {', '.join(info['unmapped_columns'])}")
    if info["missing_fields"]:
        print(f"未覆盖的字段: {', '.join(info['missing_fields'])}")
    for warning in info["warnings"]:
        print(f"! {warning}")
    print("预览:")
    _print_json({"columns": info["preview"] and list(info["preview"][0].keys()), "rows": info["preview"]})
    print("可以导入" if info["can_import"] else "不能导入：先修正列映射（--mapping '{\"列名\": \"字段\"}'）")


def cmd_comments_import(args) -> None:
    info = import_comments(args.file, encoding=args.encoding, default_platform=args.platform)
    print(
        f"imported {info['imported']} comments, skipped {info['skipped']}, duplicates {info['duplicates']}; "
        "tagged sentiment/topic"
    )


def cmd_comments_clusters(args) -> None:
    rows = comment_clusters(days=args.days, episode_slug=args.slug or None, top=args.top)
    if not rows:
        print("no comments; run comments import first")
        return
    summary_info = comment_summary(args.slug or None)
    print(f"评论 {summary_info['total']} 条 | 情绪 {summary_info['sentiment']} | 需求 {summary_info['topics']}")
    for row in rows:
        print(f"{row['count']:>4} × {row['term']:<12} 情绪倾向: {','.join(row['tags']) or '-'} | 例：{row['examples'][0]}")


def _fmt_stat(value) -> str:
    return f"{value:.4f}" if isinstance(value, float) else str(value)


def cmd_stats_compare(args) -> None:
    result = compare(args.variable, args.metric, args.platform or None, at_hours=args.at_hours or None)
    for key, stats in result["groups"].items():
        print(f"{key}: n={stats['n']} mean={_fmt_stat(stats['mean'])} median={_fmt_stat(stats['median'])}")
    for pair in result["pairs"]:
        print(f"{pair['platform']} {pair['a']} vs {pair['b']}: {pair['verdict']}" + (f" (diff {pair['diff_pct']}%)" if pair.get("diff_pct") is not None else ""))
    print(result["conclusion"])
    if result["skipped"]["no_data"]:
        print(f"另有 {result['skipped']['no_data']} 条实验还没有任何数据；导入 CSV 后再对比")


def cmd_stats_experiments(args) -> None:
    rows = experiment_rows(args.metric, args.platform or None, at_hours=args.at_hours)
    if not rows:
        print("no experiments")
        return
    for row in rows:
        value = row["value"]
        shown = "-" if value is None else _fmt_stat(value)
        if value is None and row.get("off_target"):
            shown = f"无 {args.at_hours:g}h 附近的数据"
        age = f" @ {float(row['hours']):g}h" if row.get("hours") is not None else ""
        print(
            f"#{row['id']} [{row['status']}] {row['slug'] or '-'} | {row['variable']}={row['variant'] or '-'} | "
            f"{args.metric}={shown}{age}"
        )


def cmd_report_weekly(args) -> None:
    print(format_console(weekly_report(args.days)))


def cmd_report_suggest(args) -> None:
    suggestions = suggest_topics(weekly_report(args.days), add=args.add, warn=lambda m: print(m, file=sys.stderr))
    if not suggestions:
        print("no suggestions (no data or nothing notable)")
        return
    for s in suggestions:
        fmt = get_format(s["format"])["label"] if s.get("format") else "默认"
        print(f"- {s['title']} | 格式: {fmt} | 系列: {s['series'] or '-'} | 热度 {s['heat']} 契合 {s['fit']} | {s['reason']}")
        print(f"    角度: {s['angle']}")
    if args.add:
        print(f"added {len(suggestions)} topics (status=suggested); review with topic list")


def cmd_experiment_add(args) -> None:
    episode_id = None
    if args.episode:
        with db() as conn:
            episode_id = _episode(conn, args.episode)["id"]
    with db() as conn:
        cur = conn.execute(
            """
            INSERT INTO experiments (episode_id, hypothesis, variable, variant, metric, status)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (episode_id, args.hypothesis, args.variable or "", args.variant or "", args.metric or "", args.status),
        )
    print(f"experiment #{cur.lastrowid} added")


def cmd_experiment_list(args) -> None:
    with db() as conn:
        rows = conn.execute("SELECT * FROM experiments ORDER BY id DESC").fetchall()
    if not rows:
        print("no experiments")
        return
    for row in rows:
        print(f"#{row['id']} [{row['status']}] {row['hypothesis']} | {row['variable']}={row['variant']} | 指标: {row['metric']}")


def cmd_playbook_add(args) -> None:
    with db() as conn:
        cur = conn.execute(
            "INSERT INTO playbook (category, insight, evidence, confidence) VALUES (?, ?, ?, ?)",
            (args.category or "", args.insight, args.evidence or "", args.confidence),
        )
    print(f"playbook #{cur.lastrowid} added")


def cmd_playbook_list(args) -> None:
    with db() as conn:
        rows = conn.execute("SELECT * FROM playbook ORDER BY confidence DESC, id DESC").fetchall()
    if not rows:
        print("playbook is empty")
        return
    for row in rows:
        print(f"#{row['id']} [{row['category'] or '-'}] 置信度 {row['confidence']} | {row['insight']}")
        if row["evidence"]:
            print(f"    证据: {row['evidence']}")


def cmd_status(args) -> None:
    with db() as conn:
        queries = {
            "episodes": "SELECT COUNT(*) FROM episodes",
            "topics": "SELECT COUNT(*) FROM topics",
            "shots": "SELECT COUNT(*) FROM shots",
            "posts": "SELECT COUNT(*) FROM posts",
            "snapshots": "SELECT COUNT(*) FROM metric_snapshots",
            "experiments": "SELECT COUNT(*) FROM experiments",
            "playbook": "SELECT COUNT(*) FROM playbook",
        }
        for label, sql in queries.items():
            count = conn.execute(sql).fetchone()[0]
            print(f"{label:<12}{count}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="copilot",
        description="抖音/B站 AI 内容运营系统，支持的内容格式："
        + "、".join(f"{key}={spec['label']}" for key, spec in FORMATS.items()),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("init", help="初始化数据库和目录")
    p.set_defaults(func=cmd_init)

    p = sub.add_parser("account", help="查看账号定位配置")
    p.set_defaults(func=cmd_account)

    p = sub.add_parser("status", help="查看数据概览")
    p.set_defaults(func=cmd_status)

    # topic
    topic = sub.add_parser("topic", help="选题库")
    topic_sub = topic.add_subparsers(dest="topic_command", required=True)
    p = topic_sub.add_parser("add", help="新增选题")
    p.add_argument("--title", required=True)
    p.add_argument("--format", default="", help="内容格式，留空表示转为剧集时用账号默认格式")
    p.add_argument("--series", default="")
    p.add_argument("--angle", default="")
    p.add_argument("--source", default="")
    p.add_argument("--heat", type=int, default=0)
    p.add_argument("--fit", type=int, default=0)
    p.set_defaults(func=cmd_topic_add)
    p = topic_sub.add_parser("list", help="列出选题")
    p.set_defaults(func=cmd_topic_list)

    # episode
    episode = sub.add_parser("episode", help="剧集管理")
    episode_sub = episode.add_subparsers(dest="episode_command", required=True)
    p = episode_sub.add_parser("new", help="新建剧集")
    p.add_argument("--title", required=True)
    p.add_argument("--format", default=None, choices=list(FORMATS), help="内容格式，默认取 account.json 的 default_format")
    p.add_argument("--series", default="")
    p.add_argument("--hook", default="")
    p.add_argument("--duration", type=int, default=None, help="目标时长（秒），默认按格式")
    p.add_argument("--slug", default="")
    p.set_defaults(func=cmd_episode_new)
    p = episode_sub.add_parser("list", help="列出剧集")
    p.set_defaults(func=cmd_episode_list)
    p = episode_sub.add_parser("show", help="查看剧集")
    p.add_argument("slug")
    p.set_defaults(func=cmd_episode_show)

    # brief
    brief = sub.add_parser("brief", help="制作 brief")
    brief_sub = brief.add_subparsers(dest="brief_command", required=True)
    p = brief_sub.add_parser("show", help="查看 brief 和校验结果")
    p.add_argument("slug")
    p.set_defaults(func=cmd_brief_show)
    p = brief_sub.add_parser("validate", help="校验 brief")
    p.add_argument("slug")
    p.set_defaults(func=cmd_brief_validate)

    # storyboard
    storyboard = sub.add_parser("storyboard", help="分镜")
    storyboard_sub = storyboard.add_subparsers(dest="storyboard_command", required=True)
    p = storyboard_sub.add_parser("build", help="生成分镜骨架")
    p.add_argument("slug")
    p.add_argument("--duration", type=float, default=None)
    p.add_argument("--shot-sec", type=float, default=None, help="单镜头秒数，默认按格式")
    p.set_defaults(func=cmd_storyboard_build)

    # shots
    shots = sub.add_parser("shots", help="分镜列表")
    shots_sub = shots.add_subparsers(dest="shots_command", required=True)
    p = shots_sub.add_parser("list", help="列出分镜")
    p.add_argument("slug")
    p.set_defaults(func=cmd_shots_list)

    # generate
    p = sub.add_parser("generate", help="按分镜批量生成视频并落盘")
    p.add_argument("slug")
    p.add_argument("--model", default="", help="模型 key（config/pricing.json），默认取 generate.default_model")
    p.add_argument("--resolution", default="", help="480p/720p/1080p/4k 等，默认取 generate.default_resolution")
    p.add_argument("--shots", default="", help="只生成这些镜头，如 1-5,8")
    p.add_argument("--force", action="store_true", help="重做已生成的镜头")
    p.add_argument("--dry-run", action="store_true", help="只打印计划与成本，不调用 API")
    p.add_argument("--with-audio", action="store_true", help="让模型同时生成音频（默认静音，后期自己配）")
    p.add_argument("--max-cost", type=float, default=None, help="本次运行的生成成本上限（元）")
    p.add_argument("--retries", type=int, default=None)
    p.add_argument("--poll-interval", type=float, default=None)
    p.add_argument("--timeout", type=float, default=None)
    p.add_argument("--provider", default="auto", choices=["auto", "mock"], help="mock 用于离线演练")
    p.set_defaults(func=cmd_generate)

    p = sub.add_parser("assets", help="查看资产清单（assets.json）")
    p.add_argument("slug")
    p.set_defaults(func=cmd_assets)

    p = sub.add_parser(
        "draft",
        help="把已生成的镜头按分镜时长排好，写成剪映草稿（每个镜头截取分镜要求的秒数）",
        description="生成一个剪映草稿，时间线上是已生成的镜头，每个镜头截取分镜要求的秒数。"
        "它只写新草稿，不读取已有草稿。已在剪映 11.9（Windows）上验证：草稿会出现在「本地草稿」里并正常打开。"
        "已知限制：素材不会进剪映的素材库，镜头只在时间线上。",
    )
    p.add_argument("slug")
    p.add_argument("--out", default="", help="草稿文件夹的位置；留空则写入剪映的草稿目录")
    p.add_argument("--link", action="store_true", help="不复制素材，草稿直接引用工作区里的文件（工作区移动后草稿会失效）")
    p.add_argument("--force", action="store_true", help="目标文件夹已有草稿时：把旧草稿改名留作备份（名字加 .prev-时间戳），再写新的；不会直接覆盖")
    p.set_defaults(func=cmd_draft)

    p = sub.add_parser("providers", help="查看生成适配器、密钥配置与模型")
    p.set_defaults(func=cmd_providers)

    p = sub.add_parser("serve", help="启动可视化工作台（Web UI）")
    p.add_argument("--host", default="127.0.0.1", help="默认只监听本机；要经网关/局域网访问用 0.0.0.0 并配合 --token")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument("--base-path", default="/", help="挂在反向代理子路径时填写，如 /copilot/")
    p.add_argument("--token", default="", help="访问令牌；也可用环境变量 COPILOT_WEB_TOKEN")
    p.add_argument("--workspace", default="", help="指定 COPILOT_HOME（另一个账号/项目目录，需含 config/account.json）")
    p.add_argument("--log-level", default="info")
    p.set_defaults(func=cmd_serve)

    # cost
    p = sub.add_parser("cost", help="生成成本估算")
    p.add_argument("--episode", default="")
    p.add_argument("--duration", type=float, default=None)
    p.add_argument("--profile", default="standard", choices=["trial", "standard", "premium"])
    p.add_argument("--overhead", type=float, default=0.05)
    p.set_defaults(func=cmd_cost)

    # metadata
    p = sub.add_parser("metadata", help="生成抖音/B站元数据")
    p.add_argument("slug")
    p.set_defaults(func=cmd_metadata)

    # publish
    publish = sub.add_parser("publish", help="发布检查")
    publish_sub = publish.add_subparsers(dest="publish_command", required=True)
    p = publish_sub.add_parser("checklist", help="生成发布检查清单")
    p.add_argument("slug")
    p.set_defaults(func=cmd_publish_checklist)

    # metrics
    metrics = sub.add_parser("metrics", help="数据导入")
    metrics_sub = metrics.add_subparsers(dest="metrics_command", required=True)
    p = metrics_sub.add_parser("map", help="识别平台 CSV 的列映射并预览（不导入）")
    p.add_argument("--file", required=True)
    p.add_argument("--platform", default="")
    p.add_argument("--encoding", default=None)
    p.add_argument("--mapping", default="", help='JSON 覆盖列映射，如 {"播放量":"views"}')
    p.set_defaults(func=cmd_metrics_map)
    p = metrics_sub.add_parser("import", help="导入 CSV（标准模板或平台导出，自动映射列名）")
    p.add_argument("--file", required=True)
    p.add_argument("--platform", default="", help="留空自动识别（抖音 / bilibili）")
    p.add_argument("--encoding", default=None)
    p.add_argument("--mapping", default="", help='JSON 覆盖列映射，如 {"播放量":"views"}')
    p.set_defaults(func=cmd_metrics_import)

    # comments
    comments = sub.add_parser("comments", help="评论导入与聚类")
    comments_sub = comments.add_subparsers(dest="comments_command", required=True)
    p = comments_sub.add_parser("import", help="导入评论 CSV 并打情绪/需求标签")
    p.add_argument("--file", required=True)
    p.add_argument("--platform", default="douyin")
    p.add_argument("--encoding", default=None)
    p.set_defaults(func=cmd_comments_import)
    p = comments_sub.add_parser("clusters", help="关键词聚类与需求分布")
    p.add_argument("--days", type=int, default=None)
    p.add_argument("--slug", default="")
    p.add_argument("--top", type=int, default=25)
    p.set_defaults(func=cmd_comments_clusters)

    # stats
    stats = sub.add_parser("stats", help="实验统计")
    stats_sub = stats.add_subparsers(dest="stats_command", required=True)
    p = stats_sub.add_parser("compare", help="按单变量对比各组指标（同一发布后时点取数，Welch t 检验，样本不足时明确警告）")
    p.add_argument("--variable", required=True)
    p.add_argument("--metric", default="views")
    p.add_argument("--platform", default="", help="留空则各平台分别对比，不合并")
    p.add_argument("--at-hours", type=float, default=24, help="用发布后多少小时的数据对比（默认 24，容差 ±50%%）；0 表示用最新快照")
    p.set_defaults(func=cmd_stats_compare)
    p = stats_sub.add_parser("experiments", help="列出实验及其当前指标值")
    p.add_argument("--metric", default="views")
    p.add_argument("--platform", default="")
    p.add_argument("--at-hours", type=float, default=None, help="给定则取该时点的数据，而不是最新快照")
    p.set_defaults(func=cmd_stats_experiments)

    # report
    report = sub.add_parser("report", help="周报")
    report_sub = report.add_subparsers(dest="report_command", required=True)
    p = report_sub.add_parser("weekly", help="生成周报")
    p.add_argument("--days", type=int, default=7)
    p.set_defaults(func=cmd_report_weekly)
    p = report_sub.add_parser("suggest", help="根据周报和评论生成下期选题建议")
    p.add_argument("--days", type=int, default=7)
    p.add_argument("--add", action="store_true", help="直接写入选题库（status=suggested）")
    p.set_defaults(func=cmd_report_suggest)

    # experiment
    experiment = sub.add_parser("experiment", help="实验台账")
    experiment_sub = experiment.add_subparsers(dest="experiment_command", required=True)
    p = experiment_sub.add_parser("add", help="新增实验")
    p.add_argument("--hypothesis", required=True)
    p.add_argument("--variable", default="")
    p.add_argument("--variant", default="")
    p.add_argument("--metric", default="")
    p.add_argument("--episode", default="")
    p.add_argument("--status", default="running")
    p.set_defaults(func=cmd_experiment_add)
    p = experiment_sub.add_parser("list", help="列出实验")
    p.set_defaults(func=cmd_experiment_list)

    # playbook
    playbook = sub.add_parser("playbook", help="打法手册")
    playbook_sub = playbook.add_subparsers(dest="playbook_command", required=True)
    p = playbook_sub.add_parser("add", help="新增打法")
    p.add_argument("--category", default="")
    p.add_argument("--insight", required=True)
    p.add_argument("--evidence", default="")
    p.add_argument("--confidence", type=int, default=50)
    p.set_defaults(func=cmd_playbook_add)
    p = playbook_sub.add_parser("list", help="列出打法")
    p.set_defaults(func=cmd_playbook_list)

    return parser


def main(argv=None) -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")
    config.load_env()
    parser = build_parser()
    args = parser.parse_args(argv)
    func = getattr(args, "func", None)
    if not func:
        parser.print_help()
        return
    try:
        func(args)
    except (ValueError, FileNotFoundError, json.JSONDecodeError) as exc:
        print(f"错误: {exc}", file=sys.stderr)
        raise SystemExit(1)
    except ProviderError as exc:
        print(f"生成服务错误: {exc}", file=sys.stderr)
        raise SystemExit(1)
    except GenerationBusy as exc:
        # Another run holds this episode. What this run submitted, if anything, is on the disk.
        print(f"错误: {exc}", file=sys.stderr)
        raise SystemExit(2)
    except ManifestError as exc:
        print(f"错误: {exc}", file=sys.stderr)
        raise SystemExit(2)
