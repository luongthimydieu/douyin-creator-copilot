import base64
import hashlib
import hmac
import json
import tempfile
import unittest
from pathlib import Path

from copilot import config
from copilot.generate import ModelSpec, load_manifest, parse_shots, plan, run
from copilot.providers import create
from copilot.providers import http as provider_http
from copilot.providers import seedance as seedance_mod
from copilot.providers.kling import sign_jwt
from copilot.providers.mock import MockProvider


PRICING = {
    "generate": {"default_model": "seedance_2_0_fast", "default_resolution": "720p", "max_retries": 1, "poll_interval_sec": 0},
    "models": {
        "seedance_2_0_fast": {
            "label": "Seedance 2.0 fast",
            "provider": "seedance",
            "model_id": "doubao-seedance-2-0-fast-260128",
            "durations": [4, 15],
            "resolutions": ["480p", "720p"],
            "prices_cny_per_sec": {"480p": 0.37, "720p": 0.80},
        },
        "kling_4_0_flash": {
            "label": "可灵 4.0 Flash",
            "provider": "kling",
            "model_id": "kling-v4-flash",
            "durations": [3, 30],
            "resolutions": ["720p"],
            "prices_cny_per_sec": {"720p": 0.68},
        },
        "hailuo_h3": {
            "label": "海螺 H3",
            "provider": "hailuo",
            "model_id": "MiniMax-H3",
            "durations": [4, 15],
            "resolutions": ["768p", "2k"],
            "api_resolution": {"768p": "768P", "2k": "2K"},
            "prices_cny_per_sec": {"768p": 0.58, "2k": 0.93},
        },
        "vidu_q4": {
            "label": "Vidu Q4",
            "provider": "vidu",
            "model_id": "viduq4-preview",
            "durations": [3, 16],
            "resolutions": ["720p"],
            "requires_image": True,
            "prices_cny_per_sec": {"720p": 0.59},
        },
        "jimeng_3_0": {
            "label": "即梦 3.0",
            "provider": "manual",
            "model_id": "",
            "durations": [4, 15],
            "resolutions": ["720p"],
            "prices_cny_per_sec": {"720p": 0.28},
        },
    },
}


def make_shots(count=3, duration=3.0):
    return [
        {"seq": i + 1, "beat": "主歌A", "duration_sec": duration, "prompt": f"pixel shot {i + 1}", "model": ""}
        for i in range(count)
    ]


class TestModelSpec(unittest.TestCase):
    def test_duration_fit(self):
        spec = ModelSpec.from_pricing("seedance_2_0_fast", PRICING)
        self.assertEqual(spec.fit_duration(3)[0], 4)
        self.assertIn("下限", spec.fit_duration(3)[1])
        self.assertEqual(spec.fit_duration(6)[0], 6)
        self.assertEqual(spec.fit_duration(6)[1], "")
        self.assertEqual(spec.fit_duration(20)[0], 15)
        self.assertIn("上限", spec.fit_duration(20)[1])

    def test_resolution_mapping(self):
        hailuo = ModelSpec.from_pricing("hailuo_h3", PRICING)
        self.assertEqual(hailuo.fit_resolution("768p"), "768P")
        self.assertEqual(hailuo.fit_resolution("2k"), "2K")
        with self.assertRaises(ValueError):
            ModelSpec.from_pricing("seedance_2_0_fast", PRICING).fit_resolution("1080p")

    def test_unknown_model(self):
        with self.assertRaises(ValueError):
            ModelSpec.from_pricing("nope", PRICING)


class TestPlan(unittest.TestCase):
    def test_skip_rules(self):
        shots = make_shots(4)
        shots[0]["prompt"] = ""
        shots[1]["model"] = "jimeng_3_0"
        shots[2]["model"] = "vidu_q4"
        shots[3]["model"] = "does_not_exist"
        manifest = {"shots": {}}
        planned = plan(shots, PRICING, manifest=manifest)
        self.assertEqual([p.action for p in planned[:3]], ["skip_no_prompt", "skip_manual", "skip_requires_image"])
        self.assertEqual(planned[3].action, "generate")
        self.assertEqual(planned[3].model.key, "seedance_2_0_fast")
        self.assertTrue(any("回退" in n for n in planned[3].notes))

    def test_generated_skipped_unless_force(self):
        shots = make_shots(2)
        manifest = {"shots": {"1": {"status": "generated"}}}
        self.assertEqual(plan(shots, PRICING, manifest=manifest)[0].action, "skip_generated")
        self.assertEqual(plan(shots, PRICING, manifest=manifest, force=True)[0].action, "generate")

    def test_selected_and_model_override(self):
        shots = make_shots(3)
        shots[0]["model"] = "kling_4_0_flash"
        planned = plan(shots, PRICING, selected={1, 3}, model_key="hailuo_h3", resolution="768p")
        self.assertEqual([p.seq for p in planned], [1, 3])
        self.assertEqual(planned[0].model.key, "hailuo_h3")
        self.assertAlmostEqual(planned[0].cost_cny, 4 * 0.58, places=2)

    def test_resolution_falls_back_per_model(self):
        shots = make_shots(2)
        shots[1]["model"] = "hailuo_h3"
        planned = plan(shots, PRICING, resolution="720p")
        self.assertEqual(planned[0].resolution, "720p")
        self.assertEqual(planned[1].resolution, "768p")
        self.assertAlmostEqual(planned[1].cost_cny, 4 * 0.58, places=2)
        self.assertTrue(any("不支持 720p" in n for n in planned[1].notes))


class TestRun(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.folder = Path(self.tmp.name) / "ep-test"
        self.folder.mkdir()
        self.episode = {"slug": "ep-test", "aspect_ratio": "9:16"}
        self.logs = []

    def tearDown(self):
        self.tmp.cleanup()

    def log(self, msg):
        self.logs.append(msg)

    def run_generate(self, shots, provider=None, **kwargs):
        provider = provider or MockProvider()
        return run(
            self.episode,
            shots,
            pricing=PRICING,
            episode_dir=self.folder,
            provider_factory=lambda _key: provider,
            log=self.log,
            sleep=lambda _s: None,
            **kwargs,
        )

    def test_end_to_end_writes_files_manifest_and_versions(self):
        summary = self.run_generate(make_shots(3))
        self.assertEqual(summary["generated"], 3)
        self.assertEqual(summary["submitted"], 3)
        self.assertAlmostEqual(summary["cost_cny"], 3 * 4 * 0.80, places=2)
        for seq in (1, 2, 3):
            path = self.folder / "assets" / f"shot-{seq:02d}.mp4"
            self.assertTrue(path.exists())
        manifest = load_manifest(self.folder / "assets.json", "ep-test")
        entry = manifest["shots"]["1"]
        self.assertEqual(entry["status"], "generated")
        self.assertEqual(entry["generated_sec"], 4)
        self.assertEqual(entry["prompt_version"], 1)
        self.assertEqual(len(entry["prompt_history"]), 1)
        self.assertEqual(len(entry["sha256"]), 64)
        self.assertEqual(entry["file"], "ep-test/assets/shot-01.mp4")

        again = self.run_generate(make_shots(3))
        self.assertEqual(again["submitted"], 0)
        self.assertEqual(again["skipped"], {"skip_generated": 3})

    def test_force_regenerate_tracks_prompt_versions(self):
        self.run_generate(make_shots(1))
        same = self.run_generate(make_shots(1), force=True)
        self.assertEqual(same["generated"], 1)
        manifest = load_manifest(self.folder / "assets.json", "ep-test")
        self.assertEqual(manifest["shots"]["1"]["prompt_version"], 1)
        self.assertTrue((self.folder / "assets" / "shot-01.v1.mp4").exists())

        shots = make_shots(1)
        shots[0]["prompt"] = "a different prompt"
        self.run_generate(shots, force=True)
        manifest = load_manifest(self.folder / "assets.json", "ep-test")
        self.assertEqual(manifest["shots"]["1"]["prompt_version"], 2)
        self.assertEqual(len(manifest["shots"]["1"]["prompt_history"]), 2)

    def test_retry_after_failure(self):
        provider = MockProvider({"fail_times": 1})
        summary = self.run_generate(make_shots(2), provider)
        self.assertEqual(summary["generated"], 2)
        self.assertEqual(summary["failed"], 0)
        manifest = load_manifest(self.folder / "assets.json", "ep-test")
        self.assertEqual(manifest["shots"]["1"]["attempts"], 2)
        self.assertEqual(manifest["shots"]["2"]["attempts"], 1)
        self.assertTrue(any("第 2 次提交" in line for line in self.logs))

    def test_retry_exhausted(self):
        provider = MockProvider({"fail_times": 5})
        summary = self.run_generate(make_shots(1), provider, retries=0)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(summary["generated"], 0)
        manifest = load_manifest(self.folder / "assets.json", "ep-test")
        self.assertEqual(manifest["shots"]["1"]["status"], "failed")
        self.assertIn("mock failure", manifest["shots"]["1"]["error"])

    def test_budget_cap_stops_submission(self):
        summary = self.run_generate(make_shots(3), max_cost=7.0)
        self.assertEqual(summary["submitted"], 2)
        self.assertEqual(summary["generated"], 2)
        self.assertEqual(summary["skipped"].get("skip_budget"), 1)
        manifest = load_manifest(self.folder / "assets.json", "ep-test")
        self.assertEqual(manifest["shots"]["3"]["status"], "skipped")
        self.assertIn("预算", manifest["shots"]["3"]["error"])

    def test_resume_pending_task(self):
        manifest = load_manifest(self.folder / "assets.json", "ep-test")
        manifest["shots"]["1"] = {"seq": 1, "status": "submitted", "task_id": "mock-old", "attempts": 1}
        (self.folder / "assets.json").write_text(json.dumps(manifest), encoding="utf-8")
        provider = MockProvider()
        summary = self.run_generate(make_shots(1), provider)
        self.assertEqual(summary["resumed"], 1)
        self.assertEqual(summary["submitted"], 0)
        self.assertEqual(summary["generated"], 1)
        self.assertEqual(provider.submits, 0)

    def test_missing_credentials_raise(self):
        with self.assertRaises(Exception) as ctx:
            run(
                self.episode,
                make_shots(1),
                pricing=PRICING,
                episode_dir=self.folder,
                provider_factory=lambda key: create(key, env={}),
                log=self.log,
                sleep=lambda _s: None,
            )
        self.assertIn("ARK_API_KEY", str(ctx.exception))


class TestProviders(unittest.TestCase):
    def test_parse_shots(self):
        self.assertIsNone(parse_shots(""))
        self.assertEqual(parse_shots("1-3,7"), {1, 2, 3, 7})

    def test_create_reads_env(self):
        provider = create("kling", env={"KLING_ACCESS_KEY": "ak", "KLING_SECRET_KEY": "sk", "KLING_BASE_URL": "https://x/v1/"})
        self.assertTrue(provider.is_configured())
        self.assertEqual(provider.base_url, "https://x/v1")
        self.assertEqual(create("seedance", env={}).missing_credentials(), ["ARK_API_KEY"])
        with self.assertRaises(ValueError):
            create("nope", env={})

    def test_kling_jwt_signature(self):
        token = sign_jwt("ak", "sk", ttl_sec=60)
        header, payload, signature = token.split(".")
        pad = lambda s: s + "=" * (-len(s) % 4)  # noqa: E731
        self.assertEqual(json.loads(base64.urlsafe_b64decode(pad(header))), {"alg": "HS256", "typ": "JWT"})
        claims = json.loads(base64.urlsafe_b64decode(pad(payload)))
        self.assertEqual(claims["iss"], "ak")
        expected = base64.urlsafe_b64encode(hmac.new(b"sk", f"{header}.{payload}".encode(), hashlib.sha256).digest()).rstrip(b"=").decode()
        self.assertEqual(signature, expected)

    def test_seedance_request_and_poll_parsing(self):
        captured = {}

        def fake_request(method, url, headers=None, body=None, timeout=60, retries=3, creates=False):
            captured["method"], captured["url"], captured["body"], captured["creates"] = method, url, body, creates
            if method == "POST":
                return {"id": "cgt-1"}
            return captured["poll_response"]

        original = seedance_mod.request
        seedance_mod.request = fake_request
        try:
            provider = create("seedance", env={"ARK_API_KEY": "k"})
            from copilot.providers.base import GenRequest, GenTask

            task = provider.submit("doubao-seedance-2-0-260128", GenRequest("p", 5, "720p", "9:16", first_frame_url="https://img"))
            self.assertEqual(task.task_id, "cgt-1")
            self.assertEqual(captured["url"], "https://ark.cn-beijing.volces.com/api/v3/contents/generations/tasks")
            # Submitting creates a billed task, so the request is marked as creating and is never sent twice.
            self.assertTrue(captured["creates"])
            body = captured["body"]
            self.assertEqual(body["model"], "doubao-seedance-2-0-260128")
            self.assertEqual(body["duration"], 5)
            self.assertEqual(body["ratio"], "9:16")
            self.assertFalse(body["generate_audio"])
            self.assertFalse(body["watermark"])
            self.assertEqual(body["content"][1]["role"], "first_frame")

            captured["poll_response"] = {"status": "running"}
            self.assertEqual(provider.poll(task).state, "running")
            captured["poll_response"] = {"status": "succeeded", "content": [{"type": "video_url", "video_url": {"url": "https://v"}}]}
            self.assertEqual(provider.poll(task).video_url, "https://v")
            captured["poll_response"] = {"status": "failed", "error": {"message": "bad"}}
            self.assertEqual(provider.poll(task).state, "failed")
        finally:
            seedance_mod.request = original

    def test_error_message_extraction(self):
        self.assertEqual(provider_http._error_message({"base_resp": {"status_msg": "invalid"}}), "invalid")
        self.assertEqual(provider_http._error_message({"error": {"message": "x"}}), "x")
        self.assertEqual(provider_http._error_message({"message": "y"}), "y")


class TestLoadEnv(unittest.TestCase):
    def test_load_env_does_not_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / ".env"
            path.write_text("# c\nARK_API_KEY=fromfile\nEMPTY=\nQUOTED='q'\n", encoding="utf-8")
            import os

            os.environ.pop("ARK_API_KEY", None)
            os.environ["QUOTED"] = "preset"
            try:
                self.assertEqual(config.load_env(path), 2)
                self.assertEqual(os.environ["ARK_API_KEY"], "fromfile")
                self.assertEqual(os.environ["QUOTED"], "preset")
                self.assertEqual(os.environ["EMPTY"], "")
            finally:
                for key in ("ARK_API_KEY", "QUOTED", "EMPTY"):
                    os.environ.pop(key, None)


if __name__ == "__main__":
    unittest.main()
