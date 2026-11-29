import json
import struct
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from copilot import config, db as dbmod, jianying, workflow
from copilot.providers.mock import PLACEHOLDER

US = 1_000_000
FPS = 30
FRAME = US // FPS


def box(kind: bytes, payload: bytes) -> bytes:
    return struct.pack(">I", 8 + len(payload)) + kind + payload


def full_box(kind: bytes, version: int, payload: bytes) -> bytes:
    return box(kind, bytes([version]) + b"\x00" * 3 + payload)


def fake_mp4(path: Path, seconds: float, width: int = 720, height: int = 1280, version: int = 0) -> None:
    """An MP4 header with an ``mvhd`` and a ``tkhd``. It will not play, but it can be probed."""
    if version == 0:
        # creation, modification, timescale, duration: 4 bytes each
        mvhd = full_box(b"mvhd", 0, struct.pack(">IIIII", 0, 0, 1000, int(seconds * 1000), 0x00010000))
    else:
        # version 1: creation, modification and duration are 8 bytes
        mvhd = full_box(b"mvhd", 1, struct.pack(">QQIQ", 0, 0, 1000, int(seconds * 1000)))
    # tkhd: 84 bytes of fields then width and height as 16.16 fixed point
    tkhd = full_box(b"tkhd", 0, b"\x00" * 84 + struct.pack(">II", width << 16, height << 16))
    path.write_bytes(box(b"ftyp", b"isom" + b"\x00" * 12) + box(b"moov", mvhd + tkhd) + box(b"mdat", b"\x00" * 32))


class TestProbe(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reads_size_and_duration_from_mp4_and_mov_headers(self):
        for version in (0, 1):
            with self.subTest(mvhd_version=version):
                path = self.root / f"v{version}.mp4"
                fake_mp4(path, 5.5, 1080, 1920, version)
                self.assertEqual(jianying.probe(path), {"width": 1080, "height": 1920, "duration_us": 5_500_000, "kind": "video"})
        mov = self.root / "clip.mov"
        fake_mp4(mov, 4.0, 540, 960)
        self.assertEqual(jianying.probe(mov)["duration_us"], 4_000_000)

    def test_landscape_file_keeps_its_own_dimensions(self):
        path = self.root / "land.mp4"
        fake_mp4(path, 2.0, 1920, 1080)
        self.assertEqual((jianying.probe(path)["width"], jianying.probe(path)["height"]), (1920, 1080))

    def test_a_file_without_readable_header_reports_unknown_not_zero_length(self):
        blank = self.root / "blank.mp4"
        blank.write_bytes(PLACEHOLDER)
        self.assertEqual(jianying.probe(blank), {"width": 0, "height": 0, "duration_us": 0, "kind": "video"})
        webm = self.root / "clip.webm"
        webm.write_bytes(b"\x1a\x45\xdf\xa3" + b"\x00" * 16)
        self.assertEqual(jianying.probe(webm)["duration_us"], 0)

    def test_photos_have_no_length_of_their_own(self):
        photo = self.root / "cover.png"
        photo.write_bytes(b"\x89PNG\r\n\x1a\n")
        self.assertEqual(jianying.probe(photo), {"width": 0, "height": 0, "duration_us": 0, "kind": "photo"})

    def test_unreadable_or_unsupported_files_are_refused_with_the_file_named(self):
        with self.assertRaises(ValueError) as ctx:
            jianying.probe(self.root / "clip.txt")
        self.assertIn("clip.txt", str(ctx.exception))
        with self.assertRaises(ValueError):
            jianying.probe(self.root / "missing.mp4")


class TestBuildDraft(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.four = self.root / "four.mp4"
        fake_mp4(self.four, 4.0)
        self.six = self.root / "six.mp4"
        fake_mp4(self.six, 6.0)
        self.two = self.root / "two.mp4"
        fake_mp4(self.two, 2.0)

    def tearDown(self):
        self.tmp.cleanup()

    def test_every_clip_gets_the_length_asked_for_and_the_timeline_is_contiguous(self):
        # Storyboard lengths of 1.1, 4.0, 3.2 seconds against files of 4, 6 and 4 seconds.
        draft = jianying.build_draft(
            [{"path": self.four, "seconds": 1.1}, {"path": self.six, "seconds": 4.0}, {"path": self.four, "seconds": 3.2}],
            name="t",
        )
        content = draft["content"]
        segments = content["tracks"][0]["segments"]
        self.assertEqual(len(segments), 3)
        self.assertEqual([s["target_timerange"] for s in segments], [
            {"start": 0, "duration": 1_100_000},
            {"start": 1_100_000, "duration": 4_000_000},
            {"start": 5_100_000, "duration": 3_200_000},
        ])
        self.assertEqual(content["duration"], 8_300_000)
        self.assertEqual(draft["duration_us"], 8_300_000)
        self.assertFalse(any(c["shortened"] or c["duration_unknown"] for c in draft["clips"]))

    def test_a_clip_is_cut_from_the_start_of_the_file(self):
        draft = jianying.build_draft([{"path": self.six, "seconds": 3.0}], name="t")
        segment = draft["content"]["tracks"][0]["segments"][0]
        self.assertEqual(segment["source_timerange"], {"start": 0, "duration": 3_000_000})
        # The material keeps the file's real length, so the rest of the clip is still in reach.
        self.assertEqual(draft["content"]["materials"]["videos"][0]["duration"], 6_000_000)

    def test_a_file_exactly_as_long_as_the_shot_is_read_one_frame_short(self):
        # A source range that reaches the file's last frame can end on a black frame.
        draft = jianying.build_draft([{"path": self.four, "seconds": 4.0}], name="t")
        segment = draft["content"]["tracks"][0]["segments"][0]
        self.assertEqual(segment["target_timerange"]["duration"], 4_000_000)
        self.assertEqual(segment["source_timerange"]["duration"], 4_000_000 - FRAME)
        self.assertFalse(draft["clips"][0]["shortened"])

    def test_a_file_shorter_than_the_shot_still_gets_the_full_shot_on_the_timeline(self):
        """The timeline follows the storyboard. Pulling later shots forward would desync them from the narration."""
        draft = jianying.build_draft(
            [{"path": self.four, "seconds": 3.0}, {"path": self.two, "seconds": 3.6}, {"path": self.four, "seconds": 3.0}], name="t"
        )
        segments = draft["content"]["tracks"][0]["segments"]
        self.assertEqual([s["target_timerange"]["start"] for s in segments], [0, 3_000_000, 6_600_000])
        self.assertEqual(segments[1]["target_timerange"]["duration"], 3_600_000)
        self.assertEqual(segments[1]["source_timerange"]["duration"], 2_000_000 - FRAME)
        self.assertEqual([c["shortened"] for c in draft["clips"]], [False, True, False])
        self.assertEqual(draft["content"]["duration"], 9_600_000)

    def test_a_file_whose_length_cannot_be_read_is_trusted_and_flagged(self):
        blank = self.root / "blank.mp4"
        blank.write_bytes(PLACEHOLDER)
        draft = jianying.build_draft([{"path": blank, "seconds": 3.0}], name="t")
        clip = draft["clips"][0]
        self.assertTrue(clip["duration_unknown"])
        self.assertFalse(clip["shortened"])
        self.assertEqual(draft["content"]["tracks"][0]["segments"][0]["source_timerange"], {"start": 0, "duration": 3_000_000})

    def test_photos_hold_the_shot_for_as_long_as_asked(self):
        photo = self.root / "still.png"
        photo.write_bytes(b"\x89PNG\r\n\x1a\n")
        draft = jianying.build_draft([{"path": photo, "seconds": 2.5}], name="t")
        self.assertEqual(draft["content"]["tracks"][0]["segments"][0]["target_timerange"]["duration"], 2_500_000)
        self.assertEqual(draft["content"]["materials"]["videos"][0]["duration"], jianying.PHOTO_DURATION_US)

    def test_every_reference_resolves(self):
        draft = jianying.build_draft([{"path": self.four, "seconds": 1.0}, {"path": self.six, "seconds": 2.0}], name="t")
        content = draft["content"]
        materials = content["materials"]
        video_ids = {m["id"] for m in materials["videos"]}
        speed_ids = {s["id"] for s in materials["speeds"]}
        self.assertEqual(len(video_ids), 2)
        self.assertEqual(len(speed_ids), 2)
        for segment in content["tracks"][0]["segments"]:
            self.assertIn(segment["material_id"], video_ids)
            self.assertEqual(segment["extra_material_refs"], [segment["extra_material_refs"][0]])
            self.assertIn(segment["extra_material_refs"][0], speed_ids)
            self.assertEqual(segment["speed"], 1.0)
        for material in materials["videos"]:
            self.assertEqual(material["material_id"], material["id"])

    def test_segments_carry_the_fields_jianying_reads(self):
        segment = jianying.build_draft([{"path": self.four, "seconds": 2.0}], name="t")["content"]["tracks"][0]["segments"][0]
        self.assertEqual(segment["clip"]["transform"], {"x": 0.0, "y": 0.0}, "an untouched clip sits at the canvas origin")
        self.assertEqual(segment["clip"]["scale"], {"x": 1.0, "y": 1.0})
        self.assertEqual(segment["visible"], True)
        self.assertEqual(segment["volume"], 1.0)

    def test_shape_follows_the_public_template(self):
        content = jianying.build_draft([{"path": self.four, "seconds": 2.0}], name="我的草稿", width=1080, height=1920, fps=30)["content"]
        self.assertEqual(content["canvas_config"], {"width": 1080, "height": 1920, "ratio": "original"})
        self.assertEqual(content["fps"], 30.0)
        self.assertEqual(content["name"], "我的草稿")
        self.assertEqual(content["version"], 360000)
        self.assertEqual(len(content["tracks"]), 1)
        track = content["tracks"][0]
        self.assertEqual(track["type"], "video")
        self.assertEqual(track["attribute"], 0)
        self.assertEqual(track["is_default_name"], True)
        # the track only points at its own segment type: JianYing has no "speed" track
        self.assertEqual([s["material_id"] for s in track["segments"]], [m["id"] for m in content["materials"]["videos"]])
        for category in ("videos", "speeds", "audios", "texts", "transitions", "sound_channel_mappings"):
            self.assertIn(category, content["materials"])
        # A speed material of 1.0 is written for each segment, as the template expects.
        self.assertEqual(len(content["materials"]["speeds"]), 1)
        self.assertEqual(
            content["materials"]["speeds"][0],
            {"curve_speed": None, "id": content["materials"]["speeds"][0]["id"], "mode": 0, "speed": 1.0, "type": "speed"},
        )

    def test_rejects_empty_input_and_bad_canvas_settings(self):
        with self.assertRaises(ValueError):
            jianying.build_draft([], name="t")
        with self.assertRaises(ValueError):
            jianying.build_draft([{"path": self.four, "seconds": 1.0}], name="t", width=0)
        with self.assertRaises(ValueError):
            jianying.build_draft([{"path": self.four, "seconds": 1.0}], name="t", fps=0)
        with self.assertRaises(ValueError):
            jianying.build_draft([{"path": self.root / "missing.mp4", "seconds": 1.0}], name="t")


class TestWriteDraft(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.clip = self.root / "shot-01.mp4"
        fake_mp4(self.clip, 4.0)
        self.target = self.root / "drafts" / "copilot-x"

    def tearDown(self):
        self.tmp.cleanup()

    def test_writes_both_files_of_a_draft(self):
        info = jianying.write_draft([{"path": self.clip, "seconds": 3.0}], name="x", target_dir=self.target)
        content = json.loads((self.target / "draft_content.json").read_text(encoding="utf-8"))
        meta = json.loads((self.target / "draft_meta_info.json").read_text(encoding="utf-8"))
        self.assertEqual(json.loads(json.dumps(content)), content, "must survive the JSON round trip JianYing does")
        self.assertEqual(content["duration"], 3_000_000)
        self.assertEqual(meta["draft_name"], "x")
        self.assertEqual(meta["tm_duration"], content["duration"])
        self.assertTrue(meta["draft_id"])
        self.assertEqual(info["duration_sec"], 3.0)
        self.assertEqual(Path(info["dir"]), self.target.resolve())

    def test_meta_is_the_public_template_with_name_id_and_duration_filled_in(self):
        meta = jianying.default_meta("x", 3_000_000)
        self.assertEqual([m["type"] for m in meta["draft_materials"]], [0, 1, 2, 3, 6, 7, 8])
        self.assertTrue(all(m["value"] == [] for m in meta["draft_materials"]))
        self.assertEqual(meta["draft_fold_path"], "")
        self.assertEqual(meta["draft_root_path"], "")
        self.assertFalse(meta["draft_is_invisible"])
        self.assertEqual(meta["tm_draft_removed"], 0)

    def test_media_is_copied_into_the_draft_and_paths_follow(self):
        info = jianying.write_draft([{"path": self.clip, "seconds": 3.0}], name="x", target_dir=self.target, copy_media=True)
        content = json.loads((self.target / "draft_content.json").read_text(encoding="utf-8"))
        copied = self.target / "assets" / "video" / "001-shot-01.mp4"
        self.assertTrue(copied.is_file())
        self.assertTrue(info["copied"])
        self.assertEqual(Path(content["materials"]["videos"][0]["path"]), copied.resolve())
        self.assertEqual(content["materials"]["videos"][0]["material_name"], "001-shot-01.mp4")
        self.assertEqual(jianying.probe(copied)["duration_us"], 4_000_000, "the copy is a whole file")

    def test_without_copying_the_draft_points_at_the_original(self):
        jianying.write_draft([{"path": self.clip, "seconds": 3.0}], name="x", target_dir=self.target, copy_media=False)
        content = json.loads((self.target / "draft_content.json").read_text(encoding="utf-8"))
        self.assertEqual(Path(content["materials"]["videos"][0]["path"]), self.clip.resolve())
        self.assertFalse((self.target / "assets").exists())

    def test_an_existing_draft_is_never_overwritten_in_place(self):
        """A draft that was opened in the editor holds the edit. It is renamed aside, not replaced."""
        jianying.write_draft([{"path": self.clip, "seconds": 3.0}], name="x", target_dir=self.target, copy_media=True)
        # What JianYing leaves behind once someone has worked on the draft.
        (self.target / "draft_content.json").write_text('{"edited": "a whole afternoon of cuts"}', encoding="utf-8")
        (self.target / "draft_content.json.bak").write_text("the file the tool first wrote", encoding="utf-8")
        (self.target / "Timelines").mkdir()
        (self.target / "Timelines" / "notes.txt").write_text("keep", encoding="utf-8")
        (self.target / "assets" / "video" / "001-shot-01.mp4").write_bytes(b"the take that was in the old timeline")
        before = sorted(p.relative_to(self.target).as_posix() for p in self.target.rglob("*") if p.is_file())

        info = jianying.write_draft([{"path": self.clip, "seconds": 2.0}], name="x", target_dir=self.target, overwrite=True, copy_media=True)
        archived = Path(info["archived"])
        self.assertEqual(archived.parent, self.target.parent)
        self.assertTrue(archived.name.startswith("copilot-x.prev-"), archived.name)
        # The old folder is whole, down to the edit and the editor's own files.
        self.assertEqual(sorted(p.relative_to(archived).as_posix() for p in archived.rglob("*") if p.is_file()), before)
        self.assertEqual((archived / "draft_content.json").read_text(encoding="utf-8"), '{"edited": "a whole afternoon of cuts"}')
        # The take the old timeline points at is still the one it was cut against.
        self.assertEqual((archived / "assets" / "video" / "001-shot-01.mp4").read_bytes(), b"the take that was in the old timeline")
        # The new draft is the new one, with its own clip.
        self.assertEqual(json.loads((self.target / "draft_content.json").read_text(encoding="utf-8"))["duration"], 2_000_000)
        self.assertFalse((self.target / "Timelines").exists())
        self.assertEqual(jianying.probe(self.target / "assets" / "video" / "001-shot-01.mp4")["duration_us"], 4_000_000)

    def test_archiving_twice_in_the_same_second_keeps_both_older_drafts(self):
        jianying.write_draft([{"path": self.clip, "seconds": 3.0}], name="x", target_dir=self.target)
        first = Path(jianying.write_draft([{"path": self.clip, "seconds": 2.0}], name="x", target_dir=self.target, overwrite=True)["archived"])
        second = Path(jianying.write_draft([{"path": self.clip, "seconds": 1.0}], name="x", target_dir=self.target, overwrite=True)["archived"])
        self.assertNotEqual(first, second)
        self.assertTrue(first.is_dir() and second.is_dir())

    def test_a_failure_while_building_the_new_draft_leaves_the_old_one_in_place(self):
        jianying.write_draft([{"path": self.clip, "seconds": 3.0}], name="x", target_dir=self.target)
        before = (self.target / "draft_content.json").read_text(encoding="utf-8")
        with self.assertRaises(ValueError):
            # The second clip does not exist, which is caught before anything is moved.
            jianying.write_draft([{"path": self.clip, "seconds": 3.0}, {"path": self.root / "missing.mp4", "seconds": 1.0}], name="x", target_dir=self.target, overwrite=True)
        self.assertEqual((self.target / "draft_content.json").read_text(encoding="utf-8"), before)
        self.assertEqual([p.name for p in self.target.parent.iterdir()], ["copilot-x"], "no staging folder and no archived copy are left behind")

    def test_a_failure_after_copying_has_begun_leaves_no_half_built_draft_behind(self):
        """A missing file is caught up front; a copy that fails part way is not, and the half-built folder must go."""
        second = self.root / "shot-02.mp4"
        fake_mp4(second, 2.0)
        real_copy = jianying.shutil.copy2
        calls = []

        def copy_then_fail(src, dst, *args, **kwargs):
            calls.append(Path(dst).name)
            if len(calls) == 2:
                raise OSError(28, "No space left on device")
            return real_copy(src, dst, *args, **kwargs)

        with patch.object(jianying.shutil, "copy2", copy_then_fail):
            with self.assertRaises(OSError):
                jianying.write_draft(
                    [{"path": self.clip, "seconds": 3.0}, {"path": second, "seconds": 2.0}], name="x", target_dir=self.target, copy_media=True
                )
        self.assertEqual(calls, ["001-shot-01.mp4", "002-shot-02.mp4"], "the first clip was copied before the second one failed")
        self.assertEqual(list(self.target.parent.iterdir()), [], "the staging folder with the first clip in it was removed")

    def test_nothing_is_written_when_the_target_has_a_draft_and_overwrite_is_not_set(self):
        jianying.write_draft([{"path": self.clip, "seconds": 3.0}], name="x", target_dir=self.target)
        with self.assertRaises(ValueError) as ctx:
            jianying.write_draft([{"path": self.clip, "seconds": 2.0}], name="x", target_dir=self.target)
        self.assertIn("--force", str(ctx.exception))
        self.assertEqual([p.name for p in self.target.parent.iterdir()], ["copilot-x"])
        self.assertEqual(json.loads((self.target / "draft_content.json").read_text(encoding="utf-8"))["duration"], 3_000_000)

    def test_a_first_draft_leaves_no_archived_copy_and_no_staging_folder(self):
        info = jianying.write_draft([{"path": self.clip, "seconds": 3.0}], name="x", target_dir=self.target)
        self.assertIsNone(info["archived"])
        self.assertEqual([p.name for p in self.target.parent.iterdir()], ["copilot-x"])

    def test_one_missing_clip_stops_everything_before_any_file_is_written(self):
        with self.assertRaises(ValueError) as ctx:
            jianying.write_draft(
                [{"path": self.clip, "seconds": 3.0}, {"path": self.root / "missing.mp4", "seconds": 3.0}], name="x", target_dir=self.target, copy_media=True
            )
        self.assertIn("missing.mp4", str(ctx.exception))
        self.assertFalse(self.target.exists(), "no half-built draft folder is left behind")


class TestTimelineClips(unittest.TestCase):
    """The episode side: reading the storyboard and the manifest as clips for the editor."""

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
        self.slug = "mv-clip"
        workflow.create_episode("测试", "pixel_mv", slug=self.slug, duration=9)
        with dbmod.db() as conn:
            episode_id = conn.execute("SELECT id FROM episodes WHERE slug = ?", (self.slug,)).fetchone()["id"]
            for seq, seconds, prompt in ((1, 1.1, "a"), (2, 4.0, "b"), (3, 3.6, "c")):
                conn.execute(
                    "INSERT INTO shots (episode_id, seq, duration_sec, prompt, status) VALUES (?, ?, ?, ?, 'todo')",
                    (episode_id, seq, seconds, prompt),
                )
        self.folder = config.episode_dir(self.slug)
        self.assets = self.folder / "assets"
        self.assets.mkdir(parents=True, exist_ok=True)
        self.manifest = self.folder / "assets.json"

    def tearDown(self):
        for p in self.patches:
            p.stop()
        self.tmp.cleanup()

    def _generated(self, seq: int, seconds: float, file: Path) -> None:
        """Record one shot as generated, the way generate.run() would."""
        fake_mp4(file, seconds)
        manifest = jianying.json.loads(self.manifest.read_text(encoding="utf-8")) if self.manifest.exists() else {"shots": {}}
        manifest["shots"][str(seq)] = {
            "seq": seq,
            "status": "generated",
            "file": f"{self.slug}/assets/{file.name}",  # relative to the episodes folder, as generate stores it
            "generated_sec": int(seconds),
            "cost_cny": 3.2,
        }
        self.manifest.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    def _generate_all(self, file_seconds: float = 4.0) -> None:
        for seq in (1, 2, 3):
            self._generated(seq, file_seconds, self.assets / f"shot-{seq:02d}.mp4")

    def test_clips_come_in_shot_order_cut_to_the_storyboard_length(self):
        for seq, seconds, file_seconds in ((1, 1.1, 4.0), (2, 4.0, 4.0), (3, 3.6, 4.0)):
            self._generated(seq, file_seconds, self.assets / f"shot-{seq:02d}.mp4")
        placed = workflow.timeline_clips(self.slug)
        self.assertIsNone(placed["missing_from"])
        self.assertEqual(placed["total_shots"], 3)
        self.assertEqual([(c["seq"], c["seconds"], c["generated_sec"]) for c in placed["clips"]], [(1, 1.1, 4.0), (2, 4.0, 4.0), (3, 3.6, 4.0)])
        for clip in placed["clips"]:
            self.assertTrue(clip["path"].is_file(), clip["path"])

    def test_an_ungenerated_shot_stops_the_list_and_says_where(self):
        self._generated(1, 4.0, self.assets / "shot-01.mp4")
        placed = workflow.timeline_clips(self.slug)
        self.assertEqual([c["seq"] for c in placed["clips"]], [1])
        self.assertEqual(placed["missing_from"], 2)

    def test_a_generated_shot_whose_file_is_gone_counts_as_missing(self):
        self._generated(1, 4.0, self.assets / "shot-01.mp4")
        (self.assets / "shot-01.mp4").unlink()
        self.assertEqual(workflow.timeline_clips(self.slug)["missing_from"], 1)

    def test_with_nothing_generated_the_draft_is_refused(self):
        with self.assertRaises(ValueError) as ctx:
            workflow.write_jianying_draft(self.slug, target_dir=Path(self.tmp.name) / "draft")
        self.assertIn("先生成", str(ctx.exception))

    def test_with_a_shot_missing_the_draft_is_refused_and_names_the_shot(self):
        self._generated(1, 4.0, self.assets / "shot-01.mp4")
        with self.assertRaises(ValueError) as ctx:
            workflow.write_jianying_draft(self.slug, target_dir=Path(self.tmp.name) / "draft")
        self.assertIn("第 2 号镜头", str(ctx.exception))
        self.assertFalse((Path(self.tmp.name) / "draft").exists())

    def test_draft_for_an_episode_is_contiguous_at_the_storyboard_lengths(self):
        self._generate_all()
        out = Path(self.tmp.name) / "drafts" / "x"
        info = workflow.write_jianying_draft(self.slug, target_dir=out)
        content = json.loads((out / "draft_content.json").read_text(encoding="utf-8"))
        self.assertEqual([s["target_timerange"] for s in content["tracks"][0]["segments"]], [
            {"start": 0, "duration": 1_100_000},
            {"start": 1_100_000, "duration": 4_000_000},
            {"start": 5_100_000, "duration": 3_600_000},
        ])
        self.assertEqual(content["duration"], 8_700_000)
        self.assertEqual(info["duration_sec"], 8.7)
        self.assertEqual(content["canvas_config"]["width"], 1080)
        self.assertEqual(content["canvas_config"]["height"], 1920)
        self.assertEqual([Path(c["path"]).name for c in info["clips"]], ["001-shot-01.mp4", "002-shot-02.mp4", "003-shot-03.mp4"])

    def test_draft_defaults_to_the_jianying_draft_folder_with_a_copilot_prefix(self):
        self._generate_all()
        fake_root = Path(self.tmp.name) / "jianying-drafts"
        with patch.object(jianying, "default_draft_root", return_value=fake_root):
            info = workflow.write_jianying_draft(self.slug)
        self.assertEqual(Path(info["dir"]), (fake_root / f"copilot-{self.slug}").resolve())
        self.assertTrue((fake_root / f"copilot-{self.slug}" / "draft_content.json").is_file())
        self.assertTrue(info["copied"], "media is copied by default so the draft does not depend on this workspace")

    def test_link_leaves_the_media_in_place(self):
        self._generate_all()
        out = Path(self.tmp.name) / "draft"
        info = workflow.write_jianying_draft(self.slug, target_dir=out, copy_media=False)
        self.assertFalse(info["copied"])
        content = json.loads((out / "draft_content.json").read_text(encoding="utf-8"))
        self.assertEqual(Path(content["materials"]["videos"][0]["path"]), (self.assets / "shot-01.mp4").resolve())


if __name__ == "__main__":
    unittest.main()
