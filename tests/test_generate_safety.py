"""The paths where generating video can cost money that was not meant to be spent.

Every test here is about a failure or an edge case in the generation flow: an interrupted run,
a reversed range, a lost answer, a second run on the same episode. None of them were covered
before, which is how the defects they guard against lasted as long as they did.
"""

import io
import json
import os
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch

from copilot import config
from copilot import generate as generate_module
from copilot.generate import (
    GenerationBusy,
    ManifestError,
    episode_lock,
    load_manifest,
    manifest_cost,
    parse_shots,
    plan,
    run,
    save_manifest,
)
from copilot.providers import AuthError, GenRequest, GenStatus, GenTask, Provider, ProviderError, create
from copilot.providers import http as provider_http
from copilot.providers import kling as kling_module
from copilot.providers.http import OutcomeUnknown, sha256_text


MODEL = "seedance_2_0_fast"
PRICING = {
    "generate": {"default_model": MODEL, "default_resolution": "720p", "max_retries": 1, "poll_interval_sec": 0, "timeout_sec": 1800},
    "models": {
        MODEL: {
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
    },
}
PRICE = 4 * 0.80  # a 3s shot is generated as 4s at 0.80 per second


def make_shots(count=3, duration=3.0, prompt="pixel shot"):
    return [{"seq": i + 1, "beat": "主歌A", "duration_sec": duration, "prompt": f"{prompt} {i + 1}", "model": ""} for i in range(count)]


class ScriptedProvider(Provider):
    """A provider whose answers are decided by the test, one call at a time.

    ``submit_results`` and ``poll_results`` hold what each call returns or raises; when a list
    runs out the last behaviour is: submit makes a task, poll succeeds. Every call is counted,
    so a test can prove that something was not submitted twice. ``fail_downloads`` makes the
    first N downloads raise, so a made video that cannot be fetched can be acted out.
    """

    key = "seedance"
    label = "Scripted"
    env_vars = ()
    default_base_url = "scripted://"

    def __init__(self, submit_results=None, poll_results=None, fail_downloads=0, never_finish=False, **credentials):
        super().__init__(credentials)
        self.submit_results = list(submit_results or [])
        self.poll_results = list(poll_results or [])
        self.fail_downloads = fail_downloads
        self.never_finish = never_finish
        self.submits: list[GenRequest] = []
        self.polls: list[GenTask] = []
        self.downloads: list[str] = []
        self.after_submit = None  # called right after each submit, before the run sees the answer
        self.on_disk_check = None  # called after the run has dealt with each shot

    def submit(self, model_id, req):
        self.submits.append(req)
        if self.after_submit:
            self.after_submit(len(self.submits))
        # None in the script means "nothing special": make a task as usual.
        while self.submit_results and self.submit_results[0] is None:
            self.submit_results.pop(0)
        if self.submit_results:
            result = self.submit_results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return GenTask(task_id=f"t{len(self.submits)}", provider=self.key, model_id=model_id)

    def poll(self, task):
        self.polls.append(task)
        if self.never_finish:
            return GenStatus("running")
        while self.poll_results and self.poll_results[0] is None:
            self.poll_results.pop(0)
        if self.poll_results:
            result = self.poll_results.pop(0)
            if isinstance(result, BaseException):
                raise result
            return result
        return GenStatus("succeeded", video_url=f"mock://{task.task_id}.mp4")

    def download(self, url, dest, timeout=600):
        self.downloads.append(url)
        if self.fail_downloads > 0:
            self.fail_downloads -= 1
            raise ProviderError(f"download {url} -> network error: reset", retryable=True)
        dest = Path(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"x" * 2048 + url.encode())
        return dest.stat().st_size


BODY = b"\x00\x00\x00\x18ftypmp42" + b"x" * 2048


class RunCase(unittest.TestCase):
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

    def generate(self, shots, provider=None, **kwargs):
        provider = provider or ScriptedProvider()
        summary = run(
            self.episode,
            shots,
            pricing=PRICING,
            episode_dir=self.folder,
            provider_factory=lambda _key: provider,
            log=self.log,
            sleep=kwargs.pop("sleep", lambda _s: None),
            **kwargs,
        )
        return summary, provider

    def manifest(self):
        return json.loads((self.folder / "assets.json").read_text(encoding="utf-8"))


# ------------------------------------------------------------------ the shot range


class TestShotRange(unittest.TestCase):
    def test_a_reversed_range_is_an_error_not_every_shot(self):
        """`--shots 5-2` used to parse as an empty set, and empty meant every shot."""
        with self.assertRaises(ValueError) as ctx:
            parse_shots("5-2")
        self.assertIn("5-2", str(ctx.exception))

    def test_a_reversed_range_among_good_ones_is_still_an_error(self):
        """It used to be dropped in silence, leaving only the good part."""
        with self.assertRaises(ValueError):
            parse_shots("1-3,9-7")

    def test_the_normal_forms(self):
        self.assertIsNone(parse_shots(""))
        self.assertIsNone(parse_shots(None))
        self.assertEqual(parse_shots("1-3,7"), {1, 2, 3, 7})
        self.assertEqual(parse_shots(" 2 , 4 "), {2, 4})
        self.assertEqual(parse_shots("3-3"), {3})

    def test_an_empty_or_non_numeric_range_is_an_error(self):
        for spec in ("-", "a", "1-", "-3", "1--3"):
            with self.subTest(spec=spec), self.assertRaises(ValueError):
                parse_shots(spec)

    def test_zero_is_refused_and_a_number_no_shot_has_selects_nothing(self):
        """0 can never name a shot, so it is an error. 99 may simply not exist yet, so the plan is empty and says so."""
        with self.assertRaises(ValueError):
            parse_shots("0")
        with self.assertRaises(ValueError):
            parse_shots("0-2")
        self.assertEqual(parse_shots("99"), {99})
        shots = make_shots(3)
        self.assertEqual(plan(shots, PRICING, selected=parse_shots("99")), [])


# ------------------------------------------------------------------ http: the requests that create tasks


def fake_urlopen(responses):
    """A stand-in for urllib.request.urlopen that answers from ``responses`` in order.

    Each item is an integer (an HTTP status; 200 answers with a JSON body) or an exception to
    raise. Sleep between attempts is skipped, so a test does not wait.
    """
    calls = []

    def opener(req, timeout=60):
        calls.append(req)
        item = responses.pop(0) if responses else 200
        if isinstance(item, Exception):
            raise item
        if item == 200:
            return io.BytesIO(json.dumps({"id": "task-1"}).encode("utf-8"))
        raise urllib.error.HTTPError(req.full_url, item, "err", {}, io.BytesIO(json.dumps({"message": f"HTTP {item}"}).encode("utf-8")))

    return opener, calls


class TestCreatingRequests(unittest.TestCase):
    """A request that creates a task must not be repeated: the server may have accepted it."""

    def send(self, responses, **kwargs):
        opener, calls = fake_urlopen(responses)
        with patch.object(provider_http.urllib.request, "urlopen", opener), patch.object(provider_http.time, "sleep", lambda _s: None):
            try:
                result = provider_http.request("POST", "https://x/tasks", body={"a": 1}, **kwargs)
                return "ok", result, len(calls)
            except ProviderError as exc:
                return type(exc).__name__, exc, len(calls)

    def test_a_creating_request_is_sent_once_when_the_server_fails(self):
        """A 504 from a gateway usually means the task was accepted and only the reply was lost."""
        for status in (500, 502, 503, 504):
            with self.subTest(status=status):
                kind, exc, sent = self.send([status], creates=True)
                self.assertEqual(sent, 1, "sent again, which would create and bill a second task")
                self.assertEqual(kind, "OutcomeUnknown")
                self.assertFalse(exc.retryable)

    def test_a_creating_request_is_sent_once_when_no_answer_comes(self):
        for error in (urllib.error.URLError("conn reset"), TimeoutError(), socket.timeout()):
            with self.subTest(error=type(error).__name__):
                kind, exc, sent = self.send([error], creates=True)
                self.assertEqual(sent, 1)
                self.assertEqual(kind, "OutcomeUnknown")

    def test_a_creating_request_still_retries_a_rate_limit(self):
        """A 429 is the server refusing the request, so nothing was made and asking again is safe."""
        kind, result, sent = self.send([429, 429, 200], creates=True)
        self.assertEqual((kind, sent), ("ok", 3))
        self.assertEqual(result, {"id": "task-1"})

    def test_a_creating_request_that_is_refused_is_final(self):
        for status in (400, 404, 422):
            with self.subTest(status=status):
                kind, exc, sent = self.send([status], creates=True)
                self.assertEqual((kind, sent), ("ProviderError", 1))
                self.assertFalse(exc.retryable)

    def test_a_creating_request_that_is_denied_is_an_auth_error(self):
        kind, exc, sent = self.send([401], creates=True)
        self.assertEqual((kind, sent), ("AuthError", 1))

    def test_a_read_request_is_retried_as_before(self):
        """Reading has no side effect, so a failed read can simply be asked for again."""
        kind, exc, sent = self.send([503, 500], retries=1)
        self.assertEqual((kind, sent), ("ProviderError", 2))
        self.assertTrue(exc.retryable)
        kind, result, sent = self.send([503, 200], retries=1)
        self.assertEqual((kind, sent), ("ok", 2))

    def test_the_default_has_not_changed_for_callers_that_do_not_say(self):
        kind, exc, sent = self.send([504], retries=0)
        self.assertEqual((kind, sent), ("ProviderError", 1))
        self.assertTrue(exc.retryable)

    def test_every_adapter_creates_with_its_submit_request(self):
        """Each adapter's submit must mark its request as creating, or it loses this protection.

        The adapter's own request function is replaced, so nothing is sent anywhere.
        """
        seen = {}

        def fake_request(method, url, headers=None, body=None, timeout=60, retries=3, creates=False):
            seen[(url.rsplit("/", 1)[-1], creates)] = True
            return {"id": "a", "task_id": "a", "code": 0, "data": {"task_id": "a"}}

        from copilot.providers import create, hailuo as hailuo_mod, kling as kling_mod, seedance as seedance_mod, vidu as vidu_mod

        with patch.object(seedance_mod, "request", fake_request), patch.object(kling_mod, "request", fake_request), patch.object(hailuo_mod, "request", fake_request), patch.object(vidu_mod, "request", fake_request):
            create("seedance", env={"ARK_API_KEY": "k"}).submit("m", GenRequest("p", 5, "720p", "9:16"))
            create("kling", env={"KLING_ACCESS_KEY": "ak", "KLING_SECRET_KEY": "sk"}).submit("m", GenRequest("p", 5, "720p", "9:16"))
            create("hailuo", env={"MINIMAX_API_KEY": "k"}).submit("m", GenRequest("p", 5, "720p", "9:16"))
            create("vidu", env={"VIDU_API_KEY": "k"}).submit("m", GenRequest("p", 5, "720p", "9:16"))
        # every submit request was marked as creating
        self.assertEqual(sorted(seen), [("tasks", True), ("text2video", True), ("video_generation", True)])
        self.assertTrue(all(marked for (_endpoint, marked) in seen), f"a submit request was not marked as creating: {seen}")


class TestDownload(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dest = Path(self.tmp.name) / "assets" / "shot-01.mp4"
        self.existing = b"the take that is already paid for" + b"\x00" * 2048
        self.dest.parent.mkdir()
        self.dest.write_bytes(self.existing)

    def tearDown(self):
        self.tmp.cleanup()

    def download(self, reader):
        """``reader`` is either a bytes-like body or a callable that opens the response."""
        opener = reader if callable(reader) else (lambda req, timeout=600: io.BytesIO(reader))
        with patch.object(provider_http.urllib.request, "urlopen", opener):
            return provider_http.download("https://v/1.mp4", self.dest)

    def test_a_whole_download_replaces_the_file(self):
        body = b"\x00\x00\x00\x18ftypmp42" + b"y" * 4096
        size = self.download(body)
        self.assertEqual(size, len(body))
        self.assertEqual(self.dest.read_bytes(), body)

    def test_a_download_that_breaks_off_leaves_the_old_file_and_no_partial(self):
        class BreaksOff(io.BytesIO):
            """A body that delivers some bytes and then the connection dies."""

            def read(self, n=-1):
                if self.tell() >= 500:
                    raise ProviderError("connection lost", retryable=True)
                return super().read(min(n, 500))

        with self.assertRaises(ProviderError):
            self.download(lambda req, timeout=600: BreaksOff(b"z" * 5000))
        self.assertEqual(self.dest.read_bytes(), self.existing, "the old take was replaced by a broken download")
        self.assertEqual(sorted(p.name for p in self.dest.parent.iterdir()), ["shot-01.mp4"], "a partial file was left behind")

    def test_a_too_small_download_is_refused_and_the_old_file_stays(self):
        with self.assertRaises(ProviderError) as ctx:
            self.download(b"tiny")
        self.assertIn("too small", str(ctx.exception))
        self.assertEqual(self.dest.read_bytes(), self.existing)
        self.assertEqual([p.name for p in self.dest.parent.iterdir()], ["shot-01.mp4"])

    def test_an_http_error_cleans_up(self):
        def reader(req, timeout=600):
            raise urllib.error.HTTPError(req.full_url, 403, "expired", {}, io.BytesIO(b""))

        with self.assertRaises(ProviderError):
            self.download(reader)
        self.assertEqual(self.dest.read_bytes(), self.existing)
        self.assertEqual([p.name for p in self.dest.parent.iterdir()], ["shot-01.mp4"])

    def test_a_network_error_cleans_up(self):
        def opener(req, timeout=600):
            raise urllib.error.URLError("connection reset")

        with self.assertRaises(ProviderError):
            self.download(opener)
        self.assertEqual(self.dest.read_bytes(), self.existing)
        self.assertEqual([p.name for p in self.dest.parent.iterdir()], ["shot-01.mp4"])


# ------------------------------------------------------------------ the run


class TestInterruptedRun(RunCase):
    """A1: task ids used to be written only when the whole run ended."""

    def test_the_task_id_is_on_disk_before_the_next_shot_is_submitted(self):
        """A1: task ids used to be written only when the whole run ended.

        Observed from inside each submit, before its own answer exists: what the next process
        would read if this one died at that moment. Each submit must find every earlier task id
        already on the disk.
        """
        seen_on_disk = []

        def look(_count):
            path = self.folder / "assets.json"
            if not path.exists():
                seen_on_disk.append([])  # nothing has been submitted yet
                return
            manifest = json.loads(path.read_text(encoding="utf-8"))
            seen_on_disk.append(sorted(e.get("task_id") for e in manifest["shots"].values()))

        provider = ScriptedProvider()
        provider.after_submit = look
        self.generate(make_shots(3), provider)
        self.assertEqual(seen_on_disk, [[], ["t1"], ["t1", "t2"]])
        self.assertEqual(sorted(e["task_id"] for e in self.manifest()["shots"].values()), ["t1", "t2", "t3"])

    def test_a_crash_while_submitting_keeps_the_tasks_already_submitted(self):
        """The audit: an adapter raising mid-loop lost every task id of that run."""
        provider = ScriptedProvider(submit_results=[GenTask("t1", "seedance", "m"), GenTask("t2", "seedance", "m"), RuntimeError("platform: balance exhausted")])
        with self.assertRaises(RuntimeError):
            self.generate(make_shots(3), provider)
        manifest = self.manifest()
        self.assertEqual([manifest["shots"][str(n)]["task_id"] for n in (1, 2)], ["t1", "t2"])
        self.assertNotIn("3", manifest["shots"], "the third was never submitted")
        # and the next run picks those two up instead of paying for them again
        summary, again = self.generate(make_shots(3), ScriptedProvider())
        self.assertEqual((summary["resumed"], summary["submitted"], summary["generated"]), (2, 1, 3))

    def test_a_crash_while_submitting_leaves_no_lock_behind_for_the_next_run(self):
        provider = ScriptedProvider(submit_results=[RuntimeError("platform: balance exhausted")])
        with self.assertRaises(RuntimeError):
            self.generate(make_shots(1), provider)
        self.assertFalse((self.folder / "assets.lock").exists())
        # so the next run can go ahead
        summary, _ = self.generate(make_shots(1), ScriptedProvider())
        self.assertEqual(summary["generated"], 1)

    def test_the_task_id_is_written_before_anything_else_happens_after_it_returns(self):
        """The narrowest window: the platform has just answered, and the process dies.

        The run is stopped right after the submission is recorded, before the loop goes on to
        its own save. If the save came only at the end of the loop, this task id would be lost
        and the shot paid for twice.
        """
        for shot in (2, 3):
            with self.subTest(stopped_at=f"shot {shot}"):
                folder = Path(self.tmp.name) / f"ep-{shot}"
                folder.mkdir()

                def die_on(message, shot=shot):
                    if f"[{shot:>2}] 已提交" in message:
                        raise KeyboardInterrupt()

                with self.assertRaises(KeyboardInterrupt):
                    run({"slug": "ep-test"}, make_shots(3), pricing=PRICING, episode_dir=folder, provider_factory=lambda _k: ScriptedProvider(), log=die_on, sleep=lambda _s: None)
                manifest = json.loads((folder / "assets.json").read_text(encoding="utf-8"))
                # the task ids of this shot and of the ones before it are on the disk
                self.assertEqual([manifest["shots"][str(n)]["task_id"] for n in range(1, shot + 1)], [f"t{n}" for n in range(1, shot + 1)])
                # and the run is picked up from there, without paying for them again
                provider = ScriptedProvider()
                summary = run({"slug": "ep-test"}, make_shots(3), pricing=PRICING, episode_dir=folder, provider_factory=lambda _k: provider, log=self.log, sleep=lambda _s: None)
                self.assertEqual((summary["resumed"], summary["submitted"], summary["generated"]), (shot, 3 - shot, 3))

    def test_cancelling_while_waiting_keeps_every_task_and_the_next_run_continues_them(self):
        """The audit: cancel on the workbench lost the ids, and the shots were paid for twice."""
        provider = ScriptedProvider(never_finish=True)
        with self.assertRaises(KeyboardInterrupt):
            self.generate(make_shots(2), provider, sleep=raise_cancel)
        manifest = self.manifest()
        self.assertEqual([manifest["shots"][str(n)]["task_id"] for n in (1, 2)], ["t1", "t2"])
        self.assertEqual([manifest["shots"][str(n)]["status"] for n in (1, 2)], ["pending", "pending"])

        # The next run finishes them without submitting anything again.
        provider.never_finish = False
        summary, again = self.generate(make_shots(2), provider)
        self.assertEqual((summary["submitted"], summary["resumed"], summary["generated"]), (0, 2, 2))
        self.assertEqual(len(provider.submits), 2, "the two shots were generated once each")
        # and it asked about the tasks it already had, by their ids
        self.assertEqual(sorted(task.task_id for task in provider.polls[2:]), ["t1", "t2"])

    def test_a_cancel_is_not_a_busy_loop(self):
        """A14: the wait returned at once after a cancel and the loop spun 200,000 times in 0.28 s."""
        provider = ScriptedProvider(never_finish=True)
        with self.assertRaises(KeyboardInterrupt):
            self.generate(make_shots(1), provider, sleep=raise_cancel)
        self.assertEqual(len(provider.polls), 1, "the task was polled once, not until the deadline")

    def test_a_timeout_keeps_the_task_ids(self):
        ticks = iter([0, 0, 10_000])
        provider = ScriptedProvider(never_finish=True)
        summary, _ = self.generate(make_shots(1), provider, timeout=100, clock=lambda: next(ticks, 10_000))
        self.assertEqual(summary["pending"], 1)
        self.assertEqual(self.manifest()["shots"]["1"], {**self.manifest()["shots"]["1"], "status": "pending", "task_id": "t1"})

    def test_an_unexpected_error_in_the_wait_is_saved_and_raised(self):
        provider = ScriptedProvider(poll_results=[ValueError("a bug")])
        with self.assertRaises(ValueError):
            self.generate(make_shots(2), provider)
        manifest = self.manifest()
        self.assertEqual([manifest["shots"][str(n)]["task_id"] for n in (1, 2)], ["t1", "t2"])


def raise_cancel(_seconds):
    raise KeyboardInterrupt()


class TestForceWithARunningTask(RunCase):
    """A2: --force over a task that is still running submitted a second task next to it."""

    def test_force_picks_the_running_task_up_instead_of_submitting_a_second_one(self):
        manifest = {"episode": "ep-test", "shots": {"1": {"seq": 1, "status": "submitted", "task_id": "old-1", "attempts": 1, "cost_cny": PRICE}}}
        (self.folder / "assets.json").write_text(json.dumps(manifest), encoding="utf-8")
        provider = ScriptedProvider(poll_results=[GenStatus("running"), GenStatus("running"), GenStatus("succeeded", video_url="mock://old-1.mp4")])
        summary, _ = self.generate(make_shots(1), provider, force=True)
        self.assertEqual(len(provider.submits), 0, "a second task was submitted while the first was still running")
        self.assertEqual((summary["resumed"], summary["submitted"], summary["generated"]), (1, 0, 1))
        self.assertEqual(self.manifest()["shots"]["1"]["task_id"], "old-1")


class TestBudget(RunCase):
    """A3: retries and tasks left by an earlier run were not counted against --max-cost."""

    def test_the_first_submission_stops_at_the_cap(self):
        summary, _ = self.generate(make_shots(3), max_cost=PRICE * 2)
        self.assertEqual((summary["submitted"], summary["generated"]), (2, 2))
        self.assertEqual(summary["skipped"].get("skip_budget"), 1)

    def test_a_retry_counts_against_the_cap(self):
        """The audit: a run capped at 8 CNY spent 12, because retries were free."""
        cap = PRICE * 2
        provider = ScriptedProvider(poll_results=[GenStatus("failed", error="blurry"), GenStatus("failed", error="blurry")])
        summary, _ = self.generate(make_shots(2), provider, max_cost=cap, retries=3)
        self.assertLessEqual(len(provider.submits), 2, f"submissions must stay within the cap of {cap}: {len(provider.submits)}")
        self.assertEqual(summary["submitted_cost_cny"], round(PRICE * len(provider.submits), 2))

    def test_a_retry_is_refused_when_it_would_go_over_the_cap(self):
        provider = ScriptedProvider(poll_results=[GenStatus("failed", error="blurry"), GenStatus("succeeded", video_url="mock://t2.mp4")])
        # Cap for exactly two submissions: one shot's first attempt and the other shot's.
        summary, _ = self.generate(make_shots(2), provider, max_cost=PRICE * 2, retries=2)
        self.assertEqual(len(provider.submits), 2)
        self.assertEqual(summary["submitted_cost_cny"], round(PRICE * 2, 2))
        self.assertEqual(summary["failed"], 1, "the shot whose retry did not fit failed with the reason")
        self.assertIn("预算", self.manifest()["shots"]["1"]["error"])

    def test_what_an_earlier_run_spent_counts_against_the_cap(self):
        """The audit: tasks left by an earlier run were invisible to the budget."""
        manifest = {"episode": "ep-test", "shots": {"1": {"seq": 1, "status": "pending", "task_id": "old-1", "attempts": 1, "cost_cny": PRICE, "submissions": [{"task_id": "old-1", "cost_cny": PRICE, "result": "submitted"}]}}}
        (self.folder / "assets.json").write_text(json.dumps(manifest), encoding="utf-8")
        provider = ScriptedProvider(poll_results=[GenStatus("succeeded", video_url="mock://old-1.mp4")])
        summary, _ = self.generate(make_shots(2), provider, max_cost=PRICE * 2)
        # One already spent, one resumed and free to finish: room for exactly one new submission.
        self.assertEqual(len(provider.submits), 1)

    def test_a_manifest_from_before_the_ledger_still_counts(self):
        """An episode generated before submissions were recorded has no ledger, only its entries."""
        manifest = {"episode": "ep-test", "shots": {str(n): {"seq": n, "status": "generated", "cost_cny": PRICE, "file": f"ep-test/assets/shot-0{n}.mp4"} for n in (1, 2)}}
        (self.folder / "assets.json").write_text(json.dumps(manifest), encoding="utf-8")
        # Two shots are already made (2 x PRICE). With room for three submissions in all, exactly
        # one more fits: shot 3 is sent and shot 4 is not.
        summary, provider = self.generate(make_shots(4), max_cost=PRICE * 3)
        self.assertEqual([req.prompt for req in provider.submits], ["pixel shot 3"])
        self.assertEqual(summary["skipped"].get("skip_budget"), 1)
        self.assertEqual(summary["submitted_cost_cny"], round(PRICE * 3, 2))


class TestCost(RunCase):
    """A4: the recorded cost only counted the clips that were downloaded."""

    def test_every_submission_is_recorded_with_what_it_cost(self):
        provider = ScriptedProvider(poll_results=[GenStatus("failed", error="blurry"), None, None, None])
        self.generate(make_shots(2), provider, retries=1)
        manifest = self.manifest()
        self.assertEqual([s["result"] for s in manifest["shots"]["1"]["submissions"]], ["failed", "generated"])
        self.assertEqual([s["result"] for s in manifest["shots"]["2"]["submissions"]], ["generated"])
        self.assertEqual(len(manifest["submissions"]), 3, "the episode's ledger lists all three tasks")

    def test_failed_attempts_are_part_of_the_cost(self):
        provider = ScriptedProvider(poll_results=[GenStatus("failed", error="blurry"), GenStatus("failed", error="blurry"), GenStatus("failed", error="blurry")])
        summary, _ = self.generate(make_shots(1), provider, retries=1)
        # Two attempts were made, one clip was got: both are reported, separately.
        self.assertEqual(summary["submitted_cost_cny"], round(PRICE * 2, 2))
        self.assertEqual(summary["cost_cny"], 0.0)
        self.assertEqual(manifest_cost(self.manifest())["submitted_cny"], round(PRICE * 2, 2))


class TestLostAnswer(RunCase):
    """A5: a creating request was retried on a 5xx or a timeout, and billed for each retry."""

    def test_a_submit_that_gets_no_answer_is_not_sent_again_and_is_marked_uncertain(self):
        provider = ScriptedProvider(submit_results=[OutcomeUnknown("POST -> no answer: timeout")])
        summary, _ = self.generate(make_shots(1), provider)
        self.assertEqual(len(provider.submits), 1)
        self.assertEqual(summary["uncertain"], 1)
        entry = self.manifest()["shots"]["1"]
        self.assertEqual(entry["status"], "uncertain")
        self.assertEqual(entry["task_id"], "")

    def test_an_uncertain_shot_is_not_submitted_again_on_the_next_run(self):
        provider = ScriptedProvider(submit_results=[OutcomeUnknown("POST -> no answer: timeout")])
        self.generate(make_shots(1), provider)
        summary, _ = self.generate(make_shots(1), provider)
        self.assertEqual(len(provider.submits), 1, "the same shot was sent again although the first may have been accepted")
        self.assertEqual(summary["uncertain"], 1)

    def test_force_submits_an_uncertain_shot_once_the_user_has_checked(self):
        """After looking at the platform's console, --force means: I checked, send it."""
        provider = ScriptedProvider(submit_results=[OutcomeUnknown("POST -> no answer: timeout")])
        self.generate(make_shots(1), provider)
        summary, _ = self.generate(make_shots(1), provider, force=True)
        self.assertEqual((len(provider.submits), summary["submitted"], summary["generated"]), (2, 1, 1))

    def test_a_retry_that_gets_no_answer_is_also_marked_uncertain(self):
        # The first attempt is accepted and then fails; the retry gets no answer.
        provider = ScriptedProvider(submit_results=[GenTask("t1", "seedance", "m"), OutcomeUnknown("POST -> 504: gateway timeout")], poll_results=[GenStatus("failed", error="blurry")])
        summary, _ = self.generate(make_shots(1), provider, retries=2)
        self.assertEqual(len(provider.submits), 2)
        self.assertEqual(summary["uncertain"], 1)
        entry = self.manifest()["shots"]["1"]
        self.assertEqual((entry["status"], entry["task_id"]), ("uncertain", ""))
        self.assertEqual([s["result"] for s in entry["submissions"]], ["failed", "uncertain"])

    def test_a_plain_submit_error_is_a_failure_and_the_other_shots_go_on(self):
        provider = ScriptedProvider(submit_results=[ProviderError("400: bad prompt"), None, None])
        summary, _ = self.generate(make_shots(3), provider)
        self.assertEqual((summary["failed"], summary["generated"]), (1, 2))
        self.assertEqual(self.manifest()["shots"]["1"]["status"], "failed")
        self.assertEqual(self.manifest()["shots"]["2"]["status"], "generated")

    def test_an_uncertain_submit_is_on_disk_before_the_run_goes_on(self):
        """It must be on the disk at once: a run that dies right after must not send it again."""
        # Stopped right after the submission without an answer is recorded, before the loop's own
        # save: the narrowest window.
        def die_on(message):
            if "没有收到答复" in message:
                raise KeyboardInterrupt()

        with self.assertRaises(KeyboardInterrupt):
            run({"slug": "ep-test"}, make_shots(2), pricing=PRICING, episode_dir=self.folder, provider_factory=lambda _k: ScriptedProvider(submit_results=[OutcomeUnknown("POST -> no answer: timeout")]), log=die_on, sleep=lambda _s: None)
        manifest = self.manifest()
        self.assertEqual(manifest["shots"]["1"]["status"], "uncertain")
        self.assertEqual([s["result"] for s in manifest["shots"]["1"]["submissions"]], ["uncertain"])
        self.assertNotIn("2", manifest["shots"], "the run stopped before the second shot")
        # and the next run still does not send it
        summary, provider = self.generate(make_shots(1), ScriptedProvider())
        self.assertEqual((len(provider.submits), summary["uncertain"]), (0, 1))

    def test_an_adapter_raising_something_else_is_saved_and_raised(self):
        """A15: the adapters used to raise RuntimeError, which the run did not catch at all."""
        provider = ScriptedProvider(submit_results=[GenTask("t1", "seedance", "m"), RuntimeError("hailuo: no task id: 2013 invalid params")])
        with self.assertRaises(RuntimeError):
            self.generate(make_shots(3), provider)
        manifest = self.manifest()
        self.assertEqual(manifest["shots"]["1"]["task_id"], "t1", "the first task id is on disk although the run crashed")
        self.assertFalse((self.folder / "assets.lock").exists())


class TestDownload(RunCase):
    """A7 and A8: a failed re-download lost the paid-for file, and a failed download counted as a failed shot."""

    def test_a_made_video_that_cannot_be_fetched_is_kept_as_such_and_only_fetched_next_run(self):
        provider = ScriptedProvider(fail_downloads=1)
        summary, _ = self.generate(make_shots(1), provider)
        self.assertEqual(summary["failed"], 0, "the video was made; only the download failed")
        self.assertEqual(summary["download_failed"], 1)
        entry = self.manifest()["shots"]["1"]
        self.assertEqual((entry["status"], entry["task_id"], entry["url"]), ("download_failed", "t1", "mock://t1.mp4"))

        summary, _ = self.generate(make_shots(1), provider)
        self.assertEqual(len(provider.submits), 1, "the video was generated a second time although it was already made")
        self.assertEqual(len(provider.downloads), 2)
        self.assertEqual((summary["generated"], summary["resumed"]), (1, 1))
        self.assertEqual(self.manifest()["shots"]["1"]["status"], "generated")

    def test_a_failed_redo_leaves_the_previous_take_in_place(self):
        """The audit: the old file was moved aside before the new one arrived."""
        self.generate(make_shots(1))
        first = (self.folder / "assets" / "shot-01.mp4").read_bytes()
        shots = make_shots(1, prompt="a changed prompt")
        provider = ScriptedProvider(fail_downloads=1)
        self.generate(shots, provider, force=True)
        self.assertEqual((self.folder / "assets" / "shot-01.mp4").read_bytes(), first, "the paid-for take was lost on a failed redo")
        self.assertEqual(sorted(p.name for p in (self.folder / "assets").iterdir()), ["shot-01.mp4"], "no partial file and nothing archived")

    def test_no_video_address_in_the_answer(self):
        summary, _ = self.generate(make_shots(1), ScriptedProvider(poll_results=[GenStatus("succeeded", video_url="")]))
        self.assertEqual(summary["failed"], 1)
        self.assertIn("下载地址", self.manifest()["shots"]["1"]["error"])


class TestOneRunPerEpisode(RunCase):
    """A9: two runs on one episode each overwrote the other's entries."""

    def test_a_second_run_is_refused_while_one_is_running(self):
        with episode_lock(self.folder):
            with self.assertRaises(GenerationBusy):
                self.generate(make_shots(1))
        # and the lock is gone once the first run ends
        self.generate(make_shots(1))
        self.assertFalse((self.folder / "assets.lock").exists())

    def test_the_lock_is_released_when_the_run_fails(self):
        provider = ScriptedProvider(poll_results=[ValueError("a bug")])
        with self.assertRaises(ValueError):
            self.generate(make_shots(1), provider)
        self.assertFalse((self.folder / "assets.lock").exists())

    def test_a_stale_lock_says_how_old_it_is(self):
        with episode_lock(self.folder):
            pass
        self.assertFalse((self.folder / "assets.lock").exists())
        (self.folder / "assets.lock").write_text("{}", encoding="utf-8")
        os.utime(self.folder / "assets.lock", (time.time() - 7200, time.time() - 7200))
        with self.assertRaises(GenerationBusy) as ctx:
            self.generate(make_shots(1))
        self.assertIn("120 分钟", str(ctx.exception))


class TestManifestFile(RunCase):
    """A10: a damaged manifest made every command fail, and a write could cut it in half."""

    def test_a_damaged_manifest_is_reported_by_name(self):
        (self.folder / "assets.json").write_text('{"shots": {"1": {"status": "gen', encoding="utf-8")
        with self.assertRaises(ManifestError) as ctx:
            load_manifest(self.folder / "assets.json", "ep-test")
        self.assertIn("assets.json", str(ctx.exception))

    def test_a_dry_run_still_works_with_a_damaged_manifest(self):
        """The audit: --dry-run, the one command meant for looking before spending, crashed too."""
        (self.folder / "assets.json").write_text("not json", encoding="utf-8")
        with self.assertRaises(ManifestError) as ctx:
            self.generate(make_shots(1), dry_run=True)
        self.assertIn("资产清单读不了", str(ctx.exception))

    def test_a_manifest_that_is_not_an_object_is_reported(self):
        (self.folder / "assets.json").write_text("[]", encoding="utf-8")
        with self.assertRaises(ManifestError):
            load_manifest(self.folder / "assets.json", "ep-test")

    def test_a_write_leaves_the_old_file_whole_when_it_is_cut_short(self):
        self.generate(make_shots(1))
        before = (self.folder / "assets.json").read_text(encoding="utf-8")
        with patch.object(generate_module, "json") as fake_json:
            fake_json.dumps.side_effect = OSError("disk full")
            with self.assertRaises(OSError):
                save_manifest(self.folder / "assets.json", {"shots": {"1": {"status": "new"}}})
        self.assertEqual((self.folder / "assets.json").read_text(encoding="utf-8"), before)
        self.assertEqual([p.name for p in self.folder.iterdir() if p.name.startswith(".")], [], "no temporary file left behind")

    def test_a_write_puts_the_new_file_in_one_step(self):
        save_manifest(self.folder / "assets.json", {"shots": {"1": {"status": "new"}}})
        self.assertEqual(json.loads((self.folder / "assets.json").read_text(encoding="utf-8"))["shots"]["1"]["status"], "new")
        self.assertEqual([p.name for p in self.folder.iterdir()], ["assets.json"])

    def test_a_write_that_dies_half_way_leaves_the_old_file_whole(self):
        """A10: the manifest used to be written straight onto itself, so a cut-short write
        left half a file that could not be parsed, and every command on the episode failed."""
        self.generate(make_shots(2))
        before = (self.folder / "assets.json").read_text(encoding="utf-8")
        written_to = []

        real_write_text = Path.write_text

        def dies_half_way(self, data, *args, **kwargs):
            written_to.append(self)
            if self.name.startswith(".assets.json"):
                # Opened, and some of the content written, and then the process is gone.
                with open(self, "w", encoding="utf-8") as fh:
                    fh.write(data[: len(data) // 3])
                raise KeyboardInterrupt()
            return real_write_text(self, data, *args, **kwargs)

        with patch.object(Path, "write_text", dies_half_way):
            with self.assertRaises(KeyboardInterrupt):
                save_manifest(self.folder / "assets.json", {"shots": {"1": {"status": "changed"}}})
        self.assertEqual((self.folder / "assets.json").read_text(encoding="utf-8"), before, "the manifest was written over itself and cut short")
        self.assertEqual([p.name for p in self.folder.iterdir() if p.name.startswith(".")], [".assets.json.part"], "the half-written file is the temporary one, not the manifest")
        self.assertTrue(written_to and all("assets.json" in str(p) for p in written_to))
        # what is at the manifest's path is still a manifest
        self.assertEqual(sorted(load_manifest(self.folder / "assets.json", "ep-test")["shots"]), ["1", "2"])

    def test_an_older_manifest_without_a_ledger_reads_as_before(self):
        (self.folder / "assets.json").write_text(json.dumps({"episode": "ep-test", "shots": {"1": {"status": "generated", "cost_cny": 3.2}}}), encoding="utf-8")
        manifest = load_manifest(self.folder / "assets.json", "ep-test")
        self.assertEqual(manifest["shots"]["1"]["status"], "generated")
        self.assertEqual(manifest["submissions"], [])


class TestResume(RunCase):
    """A11, A12 and A13."""

    def test_a_task_submitted_with_an_earlier_prompt_is_recorded_under_that_prompt(self):
        """The audit: the entry credited the clip to the newer prompt although the task was made from the old one."""
        self.generate(make_shots(1, prompt="the first prompt"), dry_run=True)  # makes the folder and an empty manifest
        old_sha = sha256_text("the first prompt 1")
        manifest = {"episode": "ep-test", "shots": {"1": {"seq": 1, "status": "submitted", "task_id": "old-1", "prompt": "the first prompt 1", "prompt_sha": old_sha, "prompt_version": 1}}}
        (self.folder / "assets.json").write_text(json.dumps(manifest), encoding="utf-8")
        summary, _ = self.generate(make_shots(1, prompt="a changed prompt"))
        self.assertEqual(summary["resumed"], 1)
        entry = self.manifest()["shots"]["1"]
        self.assertEqual(entry["prompt_sha"], old_sha, "the entry now describes the prompt the task was made from, not the newer one")
        self.assertIn("旧提示词", entry["error"])

    def test_a_poll_that_is_refused_ends_the_shot_instead_of_waiting_for_the_timeout(self):
        """The audit: a 404 or an auth failure was retried until the 30 minute timeout, every run."""
        provider = ScriptedProvider(poll_results=[AuthError("GET -> 404: no such task")])
        summary, _ = self.generate(make_shots(1), provider)
        self.assertEqual(len(provider.polls), 1)
        self.assertEqual(summary["failed"], 1)
        self.assertEqual(self.manifest()["shots"]["1"]["status"], "failed")

    def test_a_poll_that_fails_for_the_moment_is_asked_again(self):
        provider = ScriptedProvider(poll_results=[ProviderError("GET -> network error", retryable=True), None])
        summary, _ = self.generate(make_shots(1), provider)
        self.assertEqual((len(provider.polls), summary["generated"]), (2, 1))

    def test_a_task_that_never_reaches_an_end_is_stopped_by_the_timeout(self):
        ticks = iter([0, 0, 10_000])
        summary, _ = self.generate(make_shots(1), ScriptedProvider(never_finish=True), timeout=100, clock=lambda: next(ticks, 10_000))
        self.assertEqual(summary["pending"], 1)

    def test_a_kling_image_task_is_asked_about_where_it_was_created(self):
        """A13: the audit: an image-to-video task was asked about at the text-to-video endpoint after a resume."""
        asked = []
        manifest = {"episode": "ep-test", "shots": {"1": {"seq": 1, "status": "pending", "task_id": "k-1", "provider": "kling", "model_id": "kling-v4-flash", "task_kind": "image2video"}}}
        (self.folder / "assets.json").write_text(json.dumps(manifest), encoding="utf-8")

        # Only the asking is the real adapter's; the fetching is done by the stand-in, which
        # writes a file instead of going to the network.
        def fake_request(method, url, headers=None, body=None, timeout=60, retries=3, creates=False):
            asked.append(url)
            return {"code": 0, "data": {"task_status": "succeed", "task_result": {"videos": [{"url": "mock://k-1.mp4"}]}}}

        kling = create("kling", env={"KLING_ACCESS_KEY": "ak", "KLING_SECRET_KEY": "sk"})
        kling.download = ScriptedProvider().download
        with patch.object(kling_module, "request", fake_request):
            summary, _ = self.generate(make_shots(1), kling, selected={1})
            self.assertEqual([url.rsplit("/", 2)[-2:] for url in asked], [["image2video", "k-1"]], "asked at the wrong place")
            self.assertEqual(summary["generated"], 1)
            # With nothing recorded, a task is asked about where text tasks live.
            asked.clear()
            manifest["shots"]["1"].update({"task_kind": "", "status": "pending"})
            (self.folder / "assets.json").write_text(json.dumps(manifest), encoding="utf-8")
            summary, _ = self.generate(make_shots(1), kling, selected={1}, force=True)
        self.assertEqual([url.rsplit("/", 2)[-2:] for url in asked], [["text2video", "k-1"]])


class TestAdaptersRaiseWhatTheRunCanHandle(RunCase):
    """A15: the adapters raised RuntimeError on a platform's business error (a bad parameter,
    an exhausted balance). The run caught only ProviderError, so the whole run stopped there."""

    def test_a_platform_business_error_ends_that_shot_and_the_others_go_on(self):
        asked = []

        def fake_request(method, url, headers=None, body=None, timeout=60, retries=3, creates=False):
            asked.append(body["prompt"] if body else None)
            if "pixel shot 1" in (body or {}).get("prompt", ""):
                return {"code": 1201, "message": "insufficient balance"}  # Kling's shape for a refused request
            return {"code": 0, "data": {"task_id": f"k-{len(asked)}"}}

        def fake_poll(self, task):
            return GenStatus("succeeded", video_url=f"mock://{task.task_id}.mp4")

        kling_class = create("kling", env={}).__class__
        with patch.object(kling_module, "request", fake_request), patch.object(kling_class, "poll", fake_poll), patch.object(kling_class, "download", ScriptedProvider().download):
            kling = create("kling", env={"KLING_ACCESS_KEY": "ak", "KLING_SECRET_KEY": "sk"})
            shots = make_shots(3)
            for shot in shots:
                shot["model"] = "kling_4_0_flash"
            summary, _ = self.generate(shots, kling)
        self.assertEqual((summary["failed"], summary["generated"]), (1, 2), "a refused shot must not stop the ones after it")
        entry = self.manifest()["shots"]["1"]
        self.assertEqual(entry["status"], "failed")
        self.assertIn("insufficient balance", entry["error"])

    def test_every_adapter_raises_the_run_own_error_class(self):
        """No adapter may let a RuntimeError out of submit: nothing in the run catches that one."""
        from copilot.providers import hailuo as hailuo_module, seedance as seedance_module, vidu as vidu_module

        def nothing_comes_back(method, url, headers=None, body=None, timeout=60, retries=3, creates=False):
            return {"code": 2, "message": "refused", "base_resp": {"status_code": 1002, "status_msg": "refused"}}

        keys = {
            "seedance": (seedance_module, {"ARK_API_KEY": "k"}),
            "kling": (kling_module, {"KLING_ACCESS_KEY": "ak", "KLING_SECRET_KEY": "sk"}),
            "hailuo": (hailuo_module, {"MINIMAX_API_KEY": "k"}),
            "vidu": (vidu_module, {"VIDU_API_KEY": "k"}),
        }
        for key, (module, env) in keys.items():
            with self.subTest(adapter=key), patch.object(module, "request", nothing_comes_back):
                # A platform's refusal comes back as the run's own error class, never as a bare
                # RuntimeError, which nothing in the run treats as "this shot failed".
                with self.assertRaises(ProviderError) as ctx:
                    create(key, env=env).submit("some-model", GenRequest("p", 5, "720p", "9:16"))
                self.assertIn("refused", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()
