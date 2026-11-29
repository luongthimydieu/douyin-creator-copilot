import sqlite3
import unittest

from copilot.config import account, pricing
from copilot.cost import estimate
from copilot.db import migrate
from copilot.formats import FORMATS, brief_template, default_format, format_account, validate_brief
from copilot.metadata import build as build_metadata
from copilot.storyboard import build_shots, fill_prompts


class TestCost(unittest.TestCase):
    def test_standard_profile(self):
        result = estimate(180, "standard", pricing(), overhead_pct=0.0)
        # 180 * 1.8 * 0.8 * 0.99 + 180 * 1.8 * 0.2 * 2.48
        self.assertAlmostEqual(result["subtotal_cny"], 417.31, places=1)
        self.assertAlmostEqual(result["total_cny"], 417.31, places=1)
        self.assertAlmostEqual(result["monthly_4_videos_cny"], 1669.25, places=1)

    def test_unknown_profile(self):
        with self.assertRaises(ValueError):
            estimate(180, "nope", pricing())


class TestMetadata(unittest.TestCase):
    def setUp(self):
        self.episode = {
            "title": "敦煌壁画里的供养人",
            "series": "人间旧档",
            "hook": "她被画进壁画，却没有留下名字",
            "format": "history",
        }
        self.brief = {
            "format": "history",
            "hook": self.episode["hook"],
            "summary": "一个普通女子在敦煌留下的一笔供养，牵出一整个时代。",
            "sources": ["《敦煌石窟全集》", "敦煌研究院公开资料"],
            "tags": ["敦煌", "壁画"],
        }

    def test_platform_constraints(self):
        meta = build_metadata(account(), self.episode, self.brief)
        self.assertLessEqual(len(meta["douyin"]["title"]), 30)
        self.assertLessEqual(len(meta["douyin"]["tags"]), 5)
        self.assertTrue(all(tag.startswith("#") for tag in meta["douyin"]["tags"]))
        self.assertLessEqual(len(meta["bilibili"]["title"]), 80)
        self.assertEqual(meta["bilibili"]["partition"], "人文历史")
        self.assertIn("AI", meta["douyin"]["description"])
        self.assertIn("敦煌石窟全集", meta["douyin"]["description"])

    def test_missing_format_defaults_to_history(self):
        episode = {k: v for k, v in self.episode.items() if k != "format"}
        brief = {k: v for k, v in self.brief.items() if k != "format"}
        meta = build_metadata(account(), episode, brief)
        self.assertEqual(meta["format"], "history")
        self.assertEqual(meta["bilibili"]["partition"], "人文历史")


class TestStoryboard(unittest.TestCase):
    def test_build_shots_covers_duration(self):
        episode = {"title": "测试", "series": "人间旧档", "hook": "钩子", "format": "history"}
        brief = brief_template(episode, account())
        shots = build_shots(180, brief)
        self.assertGreaterEqual(len(shots), 15)
        total = sum(shot["duration_sec"] for shot in shots)
        self.assertAlmostEqual(total, 180, delta=1.0)
        self.assertEqual(shots[0]["start_sec"], 0)
        self.assertEqual(shots[1]["start_sec"], shots[0]["duration_sec"])

    def test_validation_catches_missing_hook(self):
        episode = {"title": "测试", "series": "人间旧档", "format": "history"}
        brief = brief_template(episode, account())
        brief["hook"] = ""
        issues = validate_brief(brief)
        self.assertTrue(any("hook" in issue for issue in issues))


class TestPixelMv(unittest.TestCase):
    def setUp(self):
        self.episode = {
            "title": "讨厌红楼梦 像素重制版",
            "series": "",
            "hook": "把 2005 年的 MV 塞进一台 16-bit 游戏机",
            "format": "pixel_mv",
            "target_duration_sec": 120,
        }
        self.brief = brief_template(self.episode, account())

    def test_template_shape(self):
        self.assertEqual(self.brief["format"], "pixel_mv")
        self.assertEqual(self.brief["series"], "像素重制")
        self.assertNotIn("key_facts", self.brief)
        for field in ("song", "original_mv", "music_source", "rights_note", "pixel_style", "characters"):
            self.assertIn(field, self.brief)
        ratios = sum(beat["ratio"] for beat in self.brief["beats"])
        self.assertAlmostEqual(ratios, 1.0, places=6)

    def test_validation_requires_song_and_music_source(self):
        issues = validate_brief(self.brief)
        self.assertTrue(any("song.title" in issue for issue in issues))
        self.assertTrue(any("music_source" in issue for issue in issues))
        self.assertFalse(any("key_facts" in issue for issue in issues))

        self.brief["hook"] = "x"
        self.brief["thesis"] = "x"
        self.brief["song"] = {"title": "讨厌红楼梦", "artist": "陶喆"}
        self.brief["music_source"] = "抖音站内曲库"
        self.brief["characters"] = [{"name": "主角", "look": "短发皮衣的原创像素青年", "role": "叙事者"}]
        self.brief["original_mv"] = {"url": "https://example.com/mv"}
        issues = validate_brief(self.brief)
        self.assertFalse(any("song" in issue or "music_source" in issue for issue in issues))

    def test_validation_warns_on_real_person_name(self):
        self.brief["song"] = {"title": "讨厌红楼梦", "artist": "陶喆"}
        self.brief["characters"] = [{"name": "主唱", "look": "陶喆本人戴墨镜", "role": "主唱"}]
        issues = validate_brief(self.brief)
        self.assertTrue(any("真人肖像" in issue for issue in issues))

    def test_shots_are_short_and_sum_to_duration(self):
        shots = build_shots(120, self.brief)
        self.assertAlmostEqual(sum(shot["duration_sec"] for shot in shots), 120, delta=1.0)
        self.assertTrue(all(shot["duration_sec"] <= 4 for shot in shots))
        self.assertEqual(shots[-1]["beat"], "尾声")

    def test_prompts_enforce_pixel_look(self):
        shots = build_shots(120, self.brief)
        shots[0]["description"] = "雨夜霓虹街头，主角撑伞走过便利店"
        fill_prompts(shots, self.brief)
        prompt = shots[0]["prompt"]
        self.assertIn("pixel", prompt.lower())
        self.assertIn("no anti-aliasing", prompt)
        self.assertNotIn("cinematic lighting", prompt)
        self.assertIn("9:16", prompt)

    def test_metadata_targets_music_not_history(self):
        self.brief["song"] = {"title": "讨厌红楼梦", "artist": "陶喆", "year": "2005"}
        self.brief["music_source"] = "抖音站内曲库"
        self.brief["original_mv"] = {"name": "讨厌红楼梦 MV", "year": "2005"}
        self.brief["summary"] = "用 16-bit 像素重画 2005 年的那支 MV。"
        meta = build_metadata(account(), self.episode, self.brief)

        self.assertEqual(meta["bilibili"]["partition"], "音乐")
        self.assertLessEqual(len(meta["douyin"]["title"]), 30)
        self.assertTrue(meta["douyin"]["title"].startswith("讨厌红楼梦像素版"))
        self.assertIn("#讨厌红楼梦", meta["douyin"]["tags"])
        self.assertIn("#陶喆", meta["douyin"]["tags"])
        self.assertIn("#像素风", meta["douyin"]["tags"])
        self.assertFalse(any("历史" in tag for tag in meta["douyin"]["tags"] + meta["bilibili"]["tags"]))
        self.assertIn("像素重制版", meta["bilibili"]["title"])
        self.assertIn("陶喆", meta["bilibili"]["title"])
        for needle in ("二创", "原曲：讨厌红楼梦 - 陶喆", "原 MV：讨厌红楼梦 MV（2005）", "抖音站内曲库"):
            self.assertIn(needle, meta["douyin"]["description"])

    def test_titles_do_not_repeat_the_pixel_suffix(self):
        """A new pixel_mv episode has no song title yet and is named after the episode title, which already ends in 像素重制版."""
        for song, expected in (
            ({"title": "", "artist": ""}, "讨厌红楼梦 像素重制版"),
            ({"title": "讨厌红楼梦 像素重制版", "artist": ""}, "讨厌红楼梦 像素重制版"),
            ({"title": "讨厌红楼梦 像素版", "artist": ""}, "讨厌红楼梦 像素版"),
        ):
            with self.subTest(song=song):
                self.brief["song"] = song
                meta = build_metadata(account(), self.episode, self.brief)
                self.assertEqual(meta["bilibili"]["title"], f"【像素重制】{expected}｜{self.episode['hook']}")
                self.assertTrue(meta["douyin"]["title"].startswith(expected), meta["douyin"]["title"])
                self.assertNotIn("像素重制版 像素重制版", meta["douyin"]["title"])
                self.assertNotIn("像素重制版像素版", meta["douyin"]["title"])


class TestMigration(unittest.TestCase):
    def test_adds_format_column_to_legacy_db(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.execute(
            "CREATE TABLE episodes (id INTEGER PRIMARY KEY, slug TEXT UNIQUE, title TEXT, series TEXT)"
        )
        conn.execute("INSERT INTO episodes (slug, title) VALUES ('old', '旧剧集')")
        migrate(conn)
        migrate(conn)
        columns = {row["name"] for row in conn.execute("PRAGMA table_info(episodes)")}
        self.assertIn("format", columns)
        self.assertEqual(conn.execute("SELECT format FROM episodes").fetchone()["format"], "history")


class TestFormatExtensibility(unittest.TestCase):
    """A new format is one registry entry: template, validation, metadata and checklist all follow."""

    def setUp(self):
        self.saved = FORMATS.get("test_format")
        FORMATS["test_format"] = {
            "label": "测试格式",
            "description": "用于测试",
            "doc": "",
            "default_series": "测试系列",
            "default_duration_sec": 90,
            "shot_sec": 4.0,
            "prompt_tail": "{duration:g}s, {aspect}, test look, no text",
            "brief": lambda episode, account: {
                "format": "test_format",
                "title": episode.get("title", ""),
                "series": episode.get("series") or format_account(account, "test_format").get("series") or "测试系列",
                "hook": episode.get("hook") or "",
                "thesis": "",
                "audience": format_account(account, "test_format").get("audience", ""),
                "beats": [{"name": "全片", "ratio": 1.0, "goal": ""}],
                "style": "test style",
                "aspect_ratio": "9:16",
                "tags": [],
                "summary": "",
                "sources": ["来源A"],
            },
            "validate": lambda brief: [] if brief.get("hook") else ["hook 为空"],
            "aigc_note": "测试声明。",
            "sources_label": "来源",
            "titles": FORMATS["history"]["titles"],
            "extra_tags": lambda brief: ["测试标签"],
            "description_lines": FORMATS["history"]["description_lines"],
            "bilibili_partition": "测试分区",
            "douyin_tags": ["测试"],
            "bilibili_tags": ["测试"],
            "checklist": {"douyin": ["测试检查项"], "bilibili": []},
            "reminders": ["测试提醒"],
        }

    def tearDown(self):
        if self.saved is None:
            FORMATS.pop("test_format", None)
        else:
            FORMATS["test_format"] = self.saved

    def test_new_format_flows_through(self):
        episode = {"title": "新格式剧集", "format": "test_format", "hook": "钩子"}
        brief = brief_template(episode, {"formats": {"test_format": {"series": "自定义系列", "audience": "测试受众"}}})
        self.assertEqual(brief["series"], "自定义系列")
        self.assertEqual(brief["audience"], "测试受众")
        self.assertEqual(brief["format"], "test_format")

        shots = build_shots(90, brief)
        self.assertAlmostEqual(sum(shot["duration_sec"] for shot in shots), 90, delta=1.0)
        self.assertTrue(all(shot["duration_sec"] <= 4.5 for shot in shots))
        fill_prompts(shots, brief)
        shots[0]["description"] = "x"
        fill_prompts(shots, brief)
        self.assertIn("test look", shots[0]["prompt"])

        meta = build_metadata(account(), episode, brief)
        self.assertEqual(meta["format"], "test_format")
        self.assertEqual(meta["bilibili"]["partition"], "测试分区")
        self.assertIn("#测试标签", meta["douyin"]["tags"])
        self.assertIn("测试声明", meta["douyin"]["description"])
        self.assertIn("来源：来源A", meta["douyin"]["description"])

    def test_account_sections_and_default_format(self):
        acct = account()
        self.assertEqual(default_format(acct), acct["default_format"])
        self.assertEqual(format_account(acct, "history")["series"][0], "人间旧档")
        self.assertEqual(format_account(acct, "pixel_mv")["series"], ["像素重制"])
        legacy = {"audience": "旧字段", "formats": {"history": {"audience": "新字段"}}}
        self.assertEqual(format_account(legacy, "history")["audience"], "新字段")
        self.assertEqual(format_account(legacy, "pixel_mv")["audience"], "旧字段")
        self.assertEqual(default_format({"default_format": "nope"}), "history")


if __name__ == "__main__":
    unittest.main()
