import csv
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from copilot import analytics, comments, config, db as dbmod, metrics_map, stats
from copilot.formats import brief_template


EXAMPLES = Path(__file__).resolve().parent.parent / "examples"


class TempDbCase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        data = root / "data"
        self.patches = [
            patch.object(config, "DATA_DIR", data),
            patch.object(config, "EPISODES_DIR", data / "episodes"),
            patch.object(config, "REPORTS_DIR", data / "reports"),
            patch.object(dbmod, "DB_PATH", data / "copilot.db"),
        ]
        for p in self.patches:
            p.start()
        dbmod.init_db()
        with dbmod.db() as conn:
            for slug, title, fmt in (("mv-a", "讨厌红楼梦 像素重制版", "pixel_mv"), ("mv-b", "周杰伦《以父之名》像素重制版", "pixel_mv")):
                conn.execute(
                    "INSERT INTO episodes (slug, title, series, format, target_duration_sec) VALUES (?, ?, '像素重制', ?, 120)",
                    (slug, title, fmt),
                )
                folder = config.episode_dir(slug)
                folder.mkdir(parents=True, exist_ok=True)
                config.write_json(folder / "brief.json", brief_template({"title": title, "format": fmt, "series": "像素重制"}, config.account()))

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()


class TestMetricsMap(unittest.TestCase):
    def test_parse_number_formats(self):
        self.assertEqual(metrics_map.parse_number("1,200"), 1200)
        self.assertEqual(metrics_map.parse_number("1.2万"), 12000)
        self.assertEqual(metrics_map.parse_number("2亿"), 2e8)
        self.assertEqual(metrics_map.parse_number("22.5%"), 0.225)
        self.assertEqual(metrics_map.parse_number("0:42"), 42)
        self.assertEqual(metrics_map.parse_number("1:02:03"), 3723)
        self.assertIsNone(metrics_map.parse_number(""))
        self.assertIsNone(metrics_map.parse_number("--"))
        self.assertEqual(metrics_map.clean("22.5%", "completion_rate"), 0.225)
        self.assertEqual(metrics_map.clean("22.5", "completion_rate"), 0.225)
        self.assertEqual(metrics_map.clean("0:35", "avg_watch_sec"), 35.0)
        self.assertEqual(metrics_map.clean("12,345", "views"), 12345)

    def test_detect_and_map(self):
        self.assertEqual(metrics_map.detect_platform("抖音创作者中心导出.csv", ["作品标题"]), "douyin")
        self.assertEqual(metrics_map.detect_platform("data.csv", ["稿件标题", "播放量"]), "bilibili")
        self.assertEqual(metrics_map.detect_platform("x.csv", ["a"]), "douyin")
        mapping = metrics_map.map_columns(["作品标题", "播放量", "点赞数", "完播率", "备注"], "douyin")
        self.assertEqual(mapping, {"作品标题": "title", "播放量": "views", "点赞数": "likes", "完播率": "completion_rate"})
        overridden = metrics_map.map_columns(["播放数", "点赞"], "douyin", overrides={"点赞": "", "播放数": "views"})
        self.assertEqual(overridden, {"播放数": "views"})

    def test_read_csv_semicolon_and_gbk(self):
        text = "标题;播放量\r\nA;10\r\n"
        header, rows = metrics_map.read_csv(text)
        self.assertEqual(header, ["标题", "播放量"])
        self.assertEqual(rows[0]["播放量"], "10")
        gbk = "作品标题,播放量\n测试,5\n".encode("gb18030")
        header, rows = metrics_map.read_csv(gbk)
        self.assertEqual(rows[0]["作品标题"], "测试")

    def test_read_csv_rejects_a_row_with_the_wrong_width(self):
        # One cell short: lining it up by position would shift every later value one column left.
        short = "作品标题,播放量,完播率\nA,100,22%\nB,50\n"
        with self.assertRaises(ValueError) as ctx:
            metrics_map.read_csv(short, filename="x.csv")
        self.assertIn("x.csv", str(ctx.exception))
        self.assertIn("第 3 行", str(ctx.exception))
        self.assertIn("2 列", str(ctx.exception))
        self.assertIn("3 列", str(ctx.exception))
        # One cell too many is just as wrong.
        with self.assertRaises(ValueError):
            metrics_map.read_csv("作品标题,播放量\nA,100,extra\n")

    def test_read_csv_tolerates_trailing_empty_cells_and_blank_lines(self):
        header, rows = metrics_map.read_csv("作品标题,播放量,\r\n\r\nA,100,\r\nB,50,,\r\n")
        self.assertEqual(header, ["作品标题", "播放量", ""])
        self.assertEqual([r["播放量"] for r in rows], ["100", "50"])
        # A cell left empty in place is data the platform did not supply, not a width error.
        header, rows = metrics_map.read_csv("作品标题,播放量,点赞数\nA,100,\n")
        self.assertEqual(rows, [{"作品标题": "A", "播放量": "100", "点赞数": ""}])

    def test_bundled_creator_center_example_has_no_shifted_columns(self):
        """The example used to be one cell short on its second row, which put a watch time in the completion column."""
        header, rows = metrics_map.read_csv(str(EXAMPLES / "creator_center.example.csv"))
        self.assertEqual(len(rows), 2)
        mapped = metrics_map.normalize_rows(rows, metrics_map.map_columns(header, "douyin"), "douyin")
        self.assertEqual([r["completion_rate"] for r in mapped], [0.225, 0.31])
        self.assertEqual([r["avg_watch_sec"] for r in mapped], [35.5, 31.0])
        self.assertEqual([r["traffic_recommend"] for r in mapped], [9000, 6800])


class TestMappedImport(TempDbCase):
    def test_preview_and_import_by_title(self):
        path = str(EXAMPLES / "creator_center.example.csv")
        info = metrics_map.preview(path)
        self.assertEqual(info["platform"], "douyin")
        self.assertIn("播放量", info["mapping"])
        self.assertTrue(info["can_import"], info["warnings"])
        self.assertEqual(info["rows"], 2)
        result = metrics_map.import_mapped(path)
        self.assertEqual(result["imported"], 2)
        self.assertEqual(result["skipped"], 0)
        with dbmod.db() as conn:
            snap = conn.execute(
                """
                SELECT s.* FROM metric_snapshots s JOIN posts p ON p.id = s.post_id
                JOIN episodes e ON e.id = p.episode_id WHERE e.slug = 'mv-a'
                """
            ).fetchone()
        self.assertEqual(snap["views"], 12345)
        self.assertEqual(snap["completion_rate"], 0.225)
        self.assertAlmostEqual(snap["hours_since_publish"], 24.0)
        report = analytics.weekly_report(days=3650)
        self.assertEqual(len(report["items"]), 2)
        self.assertEqual(report["platforms"]["douyin"]["median_views"], 10272.5)

    def test_unmatched_title_rows_are_skipped(self):
        text = "作品标题,播放量\n不存在的剧集,10\n讨厌红楼梦 像素重制版,20\n"
        result = metrics_map.import_mapped(text, filename="x.csv")
        self.assertEqual(result, {"imported": 1, "skipped": 1, "platform": "douyin"})


class TestComments(TempDbCase):
    def test_import_tag_and_cluster(self):
        result = comments.import_comments(str(EXAMPLES / "comments.example.csv"))
        self.assertEqual(result["imported"], 9)
        self.assertEqual(result["skipped"], 1)
        self.assertEqual(result["duplicates"], 0)
        summary = comments.summary()
        self.assertEqual(summary["total"], 9)
        self.assertIn("positive", summary["sentiment"])
        self.assertIn("催更/续集", summary["topics"])
        self.assertIn("提问", summary["topics"])
        clusters = comments.clusters(days=None, top=10)
        terms = [c["term"] for c in clusters]
        # A phrase said the same way in several comments is reported whole.
        self.assertIn("什么时候更新下一集", terms, terms)
        # Not as the overlapping slices of itself.
        self.assertNotIn("候更新下一集", terms, terms)
        self.assertNotIn("更新下", terms, terms)
        self.assertTrue(all(c["count"] >= 2 for c in clusters))

    def test_reimporting_the_same_csv_adds_nothing(self):
        first = comments.import_comments(str(EXAMPLES / "comments.example.csv"))
        second = comments.import_comments(str(EXAMPLES / "comments.example.csv"))
        self.assertEqual(first["duplicates"], 0)
        self.assertEqual(second["imported"], 0)
        self.assertEqual(second["duplicates"], first["imported"])
        with dbmod.db() as conn:
            total = conn.execute("SELECT COUNT(*) FROM comments").fetchone()[0]
            keyed = conn.execute("SELECT COUNT(*) FROM comments WHERE dedupe_key IS NOT NULL").fetchone()[0]
        self.assertEqual(total, first["imported"])
        self.assertEqual(keyed, total)

    def test_dedupe_key_ignores_timestamp_format(self):
        key = dbmod.comment_dedupe_key
        same = key("douyin", "u", "好看", "2026-11-26 08:12:00")
        self.assertEqual(key("Douyin", " u ", " 好看 ", "2026-11-26T08:12:00"), same)
        self.assertEqual(key("douyin", "u", "好看", "2026/11/26 08:12"), same)
        self.assertNotEqual(key("bilibili", "u", "好看", "2026-11-26 08:12:00"), same)
        self.assertNotEqual(key("douyin", "u", "不好看", "2026-11-26 08:12:00"), same)
        # Unix seconds and milliseconds name the same instant.
        self.assertEqual(dbmod.normalise_timestamp("1764423120"), dbmod.normalise_timestamp("1764423120000"))
        self.assertEqual(dbmod.normalise_timestamp(""), "")

    def test_migration_dedupes_an_old_database(self):
        """A database from before dedupe_key existed can hold duplicate comments."""
        # Replace the current table with the pre-dedupe layout, and forget that this database was
        # already upgraded in this process so the next connection migrates it again.
        dbmod._migrated.discard(str(dbmod.DB_PATH))
        legacy = sqlite3.connect(dbmod.DB_PATH)
        legacy.executescript(
            """
            DROP TABLE IF EXISTS comments;
            CREATE TABLE comments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id INTEGER,
                platform TEXT,
                author TEXT,
                text TEXT,
                likes INTEGER DEFAULT 0,
                created_at TEXT,
                sentiment TEXT,
                topic TEXT,
                FOREIGN KEY (post_id) REFERENCES posts(id) ON DELETE SET NULL
            );
            INSERT INTO comments (platform, author, text, created_at) VALUES ('douyin', 'u', '好看', '2026-11-26 08:12:00');
            INSERT INTO comments (platform, author, text, created_at) VALUES ('douyin', 'u', '好看', '2026-11-26 08:12:00');
            INSERT INTO comments (platform, author, text, created_at) VALUES ('douyin', 'u', '好看', '2026-11-26T08:12:00');
            INSERT INTO comments (platform, author, text, created_at) VALUES ('douyin', 'u', '再来一期', '2026-11-26 08:12:00');
            INSERT INTO comments (platform, author, text, created_at) VALUES ('bilibili', 'u', '好看', '2026-11-26 08:12:00');
            """
        )
        legacy.close()

        # Any connection through db() upgrades the schema, no init_db() needed.
        with dbmod.db() as conn:
            rows = conn.execute("SELECT platform, text FROM comments ORDER BY id").fetchall()
        self.assertEqual([(r["platform"], r["text"]) for r in rows], [("douyin", "好看"), ("douyin", "再来一期"), ("bilibili", "好看")])
        with dbmod.db() as conn:
            unkeyed = conn.execute("SELECT COUNT(*) FROM comments WHERE dedupe_key IS NULL").fetchone()[0]
            indexes = {r["name"] for r in conn.execute("PRAGMA index_list(comments)")}
        self.assertEqual(unkeyed, 0)
        self.assertIn("idx_comments_dedupe", indexes)

    def test_tokenize_and_analyze(self):
        lex = comments.lexicon()
        stop = set(lex["stopwords"])
        tokens = comments.tokenize("太绝了 #像素风 像素风 AI生成", stop)
        self.assertIn("#像素风", tokens)
        self.assertIn("像素风", tokens)
        self.assertIn("ai", tokens)
        sentiment, tags = comments.analyze("什么时候更新下一集", lex)
        self.assertEqual(sentiment, "neutral")
        self.assertIn("催更/续集", tags)
        sentiment, _ = comments.analyze("这个太敷衍了，取关", lex)
        self.assertEqual(sentiment, "negative")


class TestStats(TempDbCase):
    def test_welch_and_p_value(self):
        self.assertAlmostEqual(stats.t_two_sided_p(0.0, 10), 1.0)
        self.assertLess(stats.t_two_sided_p(4.0, 10), 0.01)
        r = stats.welch([10, 12, 11, 13, 12], [1, 2, 1, 2, 1])
        self.assertGreater(r["t"], 10)
        self.assertLess(r["p"], 0.001)
        self.assertIsNone(stats.welch([1], [1, 2])["p"])

    def test_compare_warns_on_small_samples(self):
        self._seed_experiments(n_per_group=2)
        result = stats.compare("钩子", "views")
        self.assertEqual(len(result["pairs"]), 1)
        self.assertIn("样本不足", result["pairs"][0]["verdict"])
        self.assertIn("样本不足", result["conclusion"])

    def test_compare_detects_significant_difference(self):
        self._seed_experiments(n_per_group=6)
        result = stats.compare("钩子", "engagement")
        pair = result["pairs"][0]
        self.assertIn("显著更好", pair["verdict"])
        self.assertEqual(stats.compare("不存在的变量")["pairs"], [])

    def test_compare_reads_the_same_age_on_every_video(self):
        """A comparison must not put a day-old reading next to a week-old one."""
        self._seed_experiments(n_per_group=2, late_growth={"悬念": 50, "第一人称": 1})
        # "悬念" is the better hook: 1000 vs 200 views at every age.
        # By day 7 "悬念" has grown 50x (50000) while "第一人称" has barely moved (200): the
        # latest snapshots would make the gap look far larger than the hook explains.
        by_variant = {}
        for row in stats.experiment_rows("views", at_hours=None):
            by_variant.setdefault(row["variant"], []).append(row["value"])
        self.assertEqual(by_variant["悬念"], [50000, 50050])
        self.assertEqual(by_variant["第一人称"], [200, 201])

        compared = stats.compare("钩子", "views")
        self.assertEqual(compared["at_hours"], 24)
        self.assertEqual(compared["groups"]["悬念"]["values"], [1000.0, 1001.0])
        self.assertEqual(compared["groups"]["第一人称"]["values"], [200.0, 201.0])
        # (1000.5 - 200.5) / 200.5
        self.assertEqual(compared["pairs"][0]["diff_pct"], 399.0)

        day7 = stats.compare("钩子", "views", at_hours=168)
        self.assertEqual(day7["groups"]["悬念"]["values"], [50000.0, 50050.0])
        # (50025 - 200.5) / 200.5
        self.assertEqual(day7["pairs"][0]["diff_pct"], 24850.1)

    def test_compare_excludes_videos_without_data_at_that_age(self):
        """A video with no snapshot near the requested age is left out and counted, not compared at another age."""
        self._seed_experiments(n_per_group=3)
        with dbmod.db() as conn:
            # One "悬念" video was only ever measured at 7d, never at 24h.
            conn.execute(
                """
                DELETE FROM metric_snapshots WHERE hours_since_publish = 24 AND post_id = (
                    SELECT p.id FROM posts p JOIN experiments x ON x.episode_id = p.episode_id
                    WHERE x.variant = '悬念' ORDER BY p.id LIMIT 1
                )
                """
            )
        result = stats.compare("钩子", "views")
        self.assertEqual(result["groups"]["悬念"]["n"], 2)
        self.assertEqual(result["groups"]["第一人称"]["n"], 3)
        self.assertEqual(result["skipped"]["off_target"], 1)

    def test_compare_says_so_when_nothing_has_data_at_that_age(self):
        self._seed_experiments(n_per_group=2)
        result = stats.compare("钩子", "views", at_hours=100000)
        self.assertEqual(result["pairs"], [])
        self.assertEqual(result["skipped"]["off_target"], 4)
        self.assertIn("100000", result["conclusion"])

    def test_platforms_are_compared_separately_not_pooled(self):
        self._seed_experiments(n_per_group=3)
        with dbmod.db() as conn:
            # The same episodes also went out on bilibili, where the ranking is reversed and the
            # audience is a tenth of the size.
            rows = conn.execute("SELECT e.id, x.variant FROM experiments x JOIN episodes e ON e.id = x.episode_id").fetchall()
            for episode_id, variant in rows:
                post = conn.execute(
                    "INSERT INTO posts (episode_id, platform, title) VALUES (?, 'bilibili', 'b')", (episode_id,)
                ).lastrowid
                views = 10 if variant == "悬念" else 1000
                conn.execute(
                    "INSERT INTO metric_snapshots (post_id, captured_at, hours_since_publish, views) VALUES (?, '2026-11-02T19:00:00', 24, ?)",
                    (post, views),
                )
        pooled = stats.compare("钩子", "views")
        self.assertEqual([p["platform"] for p in pooled["pairs"]], ["bilibili", "douyin"])
        winners = {p["platform"]: p["a"] if p["diff_pct"] > 0 else p["b"] for p in pooled["pairs"]}
        self.assertEqual(winners, {"douyin": "悬念", "bilibili": "第一人称"})
        # Pooled, the small bilibili numbers would have been swallowed by the douyin ones.
        only_douyin = stats.compare("钩子", "views", platform="douyin")
        self.assertEqual(only_douyin["groups"]["悬念"]["values"], [1000.0, 1001.0, 1002.0])
        self.assertEqual(only_douyin["groups"]["第一人称"]["values"], [200.0, 201.0, 202.0])
        self.assertEqual([p["platform"] for p in only_douyin["pairs"]], ["douyin"])
        self.assertEqual(set(only_douyin["groups"]), {"悬念", "第一人称"})
        # Group names carry the platform only when more than one is being compared.
        self.assertEqual(set(pooled["groups"]), {"douyin:悬念", "douyin:第一人称", "bilibili:悬念", "bilibili:第一人称"})

    def test_count_metric_is_an_integer_in_the_table(self):
        self._seed_experiments(n_per_group=1)
        row = stats.experiment_rows("views")[0]
        self.assertEqual(row["value"], 1000)
        self.assertIsInstance(row["value"], int)

    def _seed_experiments(self, n_per_group, late_growth=None):
        """Experiments on one variable, measured at 1h, 24h and 7d like the checklists ask."""
        growth = {"悬念": 1, "第一人称": 1}
        growth.update(late_growth or {})
        with dbmod.db() as conn:
            for group, base in (("悬念", 1000), ("第一人称", 200)):
                for i in range(n_per_group):
                    slug = f"exp-{group}-{i}"
                    cur = conn.execute(
                        "INSERT INTO episodes (slug, title, series, format, target_duration_sec) VALUES (?, ?, '像素重制', 'pixel_mv', 60)",
                        (slug, f"实验 {group} {i}"),
                    )
                    episode_id = cur.lastrowid
                    conn.execute(
                        "INSERT INTO experiments (episode_id, hypothesis, variable, variant, metric, status) VALUES (?, 'h', '钩子', ?, 'views', 'done')",
                        (episode_id, group),
                    )
                    post = conn.execute(
                        "INSERT INTO posts (episode_id, platform, title, published_at) VALUES (?, 'douyin', ?, '2026-11-01T19:00:00')",
                        (episode_id, slug),
                    ).lastrowid
                    for hours, factor in ((1, 0.1), (24, 1), (168, growth[group])):
                        conn.execute(
                            """
                            INSERT INTO metric_snapshots (post_id, captured_at, hours_since_publish, views, likes, comments, shares, favorites, followers_delta)
                            VALUES (?, ?, ?, ?, ?, 5, 3, 2, 1)
                            """,
                            (post, f"2026-11-{1 + hours // 24:02d}T19:00:00", hours, int((base + i) * factor), base // 10),
                        )


class TestWorkspaceSwitch(unittest.TestCase):
    """serve --workspace changes the workspace at runtime. Everything must follow it.

    The paths used to be bound when a module was imported, so a test (or a second workspace)
    still had reports written into the first workspace and kept reading its config files.
    """

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.saved = (config.ROOT, config.CONFIG_DIR, config.DATA_DIR, config.EPISODES_DIR, config.REPORTS_DIR, config.DB_PATH, dbmod.DB_PATH)
        self.saved_migrated = set(dbmod._migrated)

    def tearDown(self):
        config.ROOT, config.CONFIG_DIR, config.DATA_DIR, config.EPISODES_DIR, config.REPORTS_DIR, config.DB_PATH, dbmod.DB_PATH = self.saved
        dbmod._migrated = self.saved_migrated
        self.tmp.cleanup()

    def _workspace(self, name: str) -> Path:
        """A second workspace holding its own config folder."""
        root = self.root / name
        config.write_json(root / "config" / "account.json", config.account())
        config.write_json(root / "config" / "pricing.json", config.pricing())
        config.write_json(root / "config" / "sentiment.json", comments.lexicon())
        config.write_json(root / "config" / "metrics_fields.json", metrics_map.field_map())
        return root

    def test_report_is_written_into_the_workspace_in_use(self):
        first = self._workspace("first")
        second = self._workspace("second")
        config.switch_root(str(first))
        dbmod.init_db()
        config.switch_root(str(second))
        dbmod.init_db()
        # A report is only written once there is a snapshot to report on, so give the second
        # workspace an episode and import a row of figures for it.
        with dbmod.db() as conn:
            conn.execute("INSERT INTO episodes (slug, title, series, format, target_duration_sec) VALUES ('mv-a', '讨厌红楼梦 像素重制版', '像素重制', 'pixel_mv', 120)")
        text = "作品标题,播放量,点赞数\n讨厌红楼梦 像素重制版,1000,10\n"
        self.assertEqual(metrics_map.import_mapped(text, filename="x.csv")["imported"], 1)
        report = analytics.weekly_report(days=3650)
        self.assertEqual(Path(report["path"]).parent, (second / "data" / "reports").resolve())
        self.assertTrue(Path(report["path"]).is_file())
        written = Path(report["path"]).name
        self.assertFalse((first / "data" / "reports" / written).exists(), "the report of the second workspace landed in the first one")

    def test_config_files_are_read_from_the_workspace_in_use(self):
        first = self._workspace("first")
        second = self._workspace("second")
        lexicon = json.loads((second / "config" / "sentiment.json").read_text(encoding="utf-8"))
        lexicon["positive"].append("只在第二个工作区里有的词")
        config.write_json(second / "config" / "sentiment.json", lexicon)
        columns = json.loads((second / "config" / "metrics_fields.json").read_text(encoding="utf-8"))
        columns["platforms"]["douyin"]["aliases"]["views"].append("只有第二个工作区认识的播放量")
        config.write_json(second / "config" / "metrics_fields.json", columns)

        config.switch_root(str(first))
        config.switch_root(str(second))
        self.assertIn("只在第二个工作区里有的词", comments.lexicon()["positive"])
        self.assertEqual(comments.analyze("只在第二个工作区里有的词", comments.lexicon())[0], "positive")
        self.assertIn("只有第二个工作区认识的播放量", metrics_map.aliases_for("douyin")["views"])
        config.switch_root(str(first))
        self.assertNotIn("只在第二个工作区里有的词", comments.lexicon()["positive"])
        self.assertNotIn("只有第二个工作区认识的播放量", metrics_map.aliases_for("douyin")["views"])

    def test_switch_root_moves_every_derived_path(self):
        target = self._workspace("elsewhere")
        config.switch_root(str(target))
        self.assertEqual(config.ROOT, target.resolve())
        self.assertEqual(config.CONFIG_DIR, target.resolve() / "config")
        self.assertEqual(config.DB_PATH, target.resolve() / "data" / "copilot.db")
        self.assertEqual(config.REPORTS_DIR, target.resolve() / "data" / "reports")
        self.assertEqual(dbmod.DB_PATH, config.DB_PATH, "db() opens the database of the workspace in use")


class TestSuggest(TempDbCase):
    def _import_hits(self):
        # Completion 0.40 / 0.05 gives a median of 0.225, under the 25% line that raises the hook suggestion.
        text = "作品标题,播放量,点赞数,完播率\n讨厌红楼梦 像素重制版,100000,5000,0.40\n周杰伦《以父之名》像素重制版,1000,10,0.05\n"
        metrics_map.import_mapped(text, filename="x.csv")
        comments.import_comments(str(EXAMPLES / "comments.example.csv"))

    def _kinds(self, suggestions):
        """Map a stable marker of each suggestion kind to the suggestion."""
        out = {}
        for s in suggestions:
            for marker in ("同题材第二期", "钩子 A/B", "搜索型选题", "续集："):
                if marker in s["title"]:
                    out[marker] = s
        return out

    def test_suggestions_from_report(self):
        self._import_hits()
        report = analytics.weekly_report(days=3650)
        suggestions = analytics.suggest_topics(report, add=True)
        found = self._kinds(suggestions)
        self.assertIn("同题材第二期", found, [s["title"] for s in suggestions])
        self.assertIn("续集：", found, [s["title"] for s in suggestions])
        # A follow-up to a hit and a sequel viewers asked for belong to the episode's format.
        self.assertEqual(found["同题材第二期"]["format"], "pixel_mv")
        self.assertEqual(found["续集："]["format"], "pixel_mv")
        self.assertEqual(found["同题材第二期"]["series"], "像素重制")
        # The hook test is not about one episode, so it must not inherit one's format.
        self.assertIn("钩子 A/B", found, [s["title"] for s in suggestions])
        self.assertEqual(found["钩子 A/B"]["format"], "")
        with dbmod.db() as conn:
            rows = conn.execute("SELECT * FROM topics WHERE status = 'suggested'").fetchall()
        stored = self._kinds([dict(r) for r in rows])
        self.assertEqual(len(rows), len(suggestions))
        self.assertEqual(stored["同题材第二期"]["format"], "pixel_mv")
        self.assertIsNone(stored["钩子 A/B"]["format"], "a generic suggestion is stored without a format")
        self.assertEqual(stored["同题材第二期"]["source"], "周报建议")

    def test_hit_is_measured_against_its_own_platform(self):
        """The bar for a hit is the median of the platform the video is on, not of whichever platform the report lists first."""
        text = (
            "platform,episode_slug,published_at,captured_at,views,likes\n"
            "bilibili,mv-a,2026-11-01T19:00:00,2026-11-02T19:00:00,10,1\n"
            "bilibili,mv-b,2026-11-01T19:00:00,2026-11-02T19:00:00,10,1\n"
            "douyin,mv-a,2026-11-01T19:00:00,2026-11-02T19:00:00,8000,80\n"
            "douyin,mv-b,2026-11-01T19:00:00,2026-11-02T19:00:00,7000,70\n"
        )
        with dbmod.db() as conn:
            analytics.insert_rows(conn, list(csv.DictReader(io.StringIO(text))))
        report = analytics.weekly_report(days=3650)
        self.assertEqual(list(report["platforms"]), ["bilibili", "douyin"])
        self.assertEqual(report["platforms"]["bilibili"]["median_views"], 10)
        self.assertEqual(report["platforms"]["douyin"]["median_views"], 7500)
        top = max(report["items"], key=lambda r: r["views"] or 0)
        self.assertEqual((top["platform"], top["views"]), ("douyin", 8000))
        # 8000 is 800x the bilibili median but only 1.07x the douyin median. Judged against the
        # platform it is on, it is an ordinary video.
        titles = [s["title"] for s in analytics.suggest_topics(report)]
        self.assertFalse(any("同题材第二期" in t for t in titles), titles)

    def test_hit_suggested_when_it_beats_its_own_platform_median(self):
        text = (
            "platform,episode_slug,published_at,captured_at,views,likes\n"
            "bilibili,mv-a,2026-11-01T19:00:00,2026-11-02T19:00:00,9000,90\n"
            "bilibili,mv-b,2026-11-01T19:00:00,2026-11-02T19:00:00,1000,10\n"
            "douyin,mv-a,2026-11-01T19:00:00,2026-11-02T19:00:00,100000,5000\n"
            "douyin,mv-b,2026-11-01T19:00:00,2026-11-02T19:00:00,1000,10\n"
        )
        with dbmod.db() as conn:
            analytics.insert_rows(conn, list(csv.DictReader(io.StringIO(text))))
        report = analytics.weekly_report(days=3650)
        # bilibili is listed first (median 5000); the hit is on douyin (median 50500), which it still beats 2x.
        found = self._kinds(analytics.suggest_topics(report))
        self.assertIn("同题材第二期", found)
        self.assertIn("douyin中位数", found["同题材第二期"]["reason"])
        self.assertEqual(found["同题材第二期"]["heat"], 99, "heat is capped at 99")

    def test_no_hit_suggestion_without_a_median(self):
        self._import_hits()
        report = analytics.weekly_report(days=3650)
        report["items"] = report["items"][:1]
        report["platforms"] = {"douyin": {"median_views": 0}}
        titles = [s["title"] for s in analytics.suggest_topics(report)]
        self.assertFalse(any("同题材第二期" in t for t in titles), titles)

    def test_comment_failure_is_reported_not_swallowed(self):
        self._import_hits()
        report = analytics.weekly_report(days=3650)
        warnings: list[str] = []

        def boom(*args, **kwargs):
            raise RuntimeError("db locked")

        with patch("copilot.comments.clusters", boom):
            suggestions = analytics.suggest_topics(report, warn=warnings.append)
        self.assertEqual(len(warnings), 1)
        self.assertIn("db locked", warnings[0])
        # The rest of the suggestions survive a failed comment lookup.
        self.assertTrue(any("同题材第二期" in s["title"] for s in suggestions))
        self.assertFalse(any(s["title"].startswith("续集") for s in suggestions))


if __name__ == "__main__":
    unittest.main()
