"""Run with desktop/runtime/bin/python3 tests/test_compress.py.

The planning tests are arithmetic. The encoding tests make real clips and measure
the real results, because "FFmpeg exited zero" says nothing about the size.
"""
import asyncio
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

WORKSPACE = tempfile.mkdtemp(prefix="convertor-compress-")
os.environ["CONVERTOR_WORKSPACE"] = WORKSPACE
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))

from app import capabilities, compress, config, db, jobs, machine, main  # noqa: E402
from app.errors import ConversionError  # noqa: E402

FFMPEG = shutil.which("ffmpeg")


def source(**changes):
    values = dict(name="clip.mp4", size=157_000_000, duration=187.0, width=1080,
                  height=1920, fps=30.0, video_index=0, video_codec="h264",
                  video_kbps=6500, audio_index=1, audio_codec="aac", audio_kbps=195,
                  audio_channels=2, sample_rate=48000)
    return compress.Source(**{**values, **changes})


def plan(src=None, megabytes=16, **changes):
    return compress.build_plan(
        src or source(), compress.Request("size", megabytes, **changes))


class Planning(unittest.TestCase):
    def test_auto_picks_the_largest_picture_that_looks_decent(self):
        h265 = plan(codec="h265")
        self.assertEqual(h265["autoResolution"], "720")
        self.assertEqual((h265["selected"]["width"], h265["selected"]["height"]), (720, 1280))
        self.assertEqual(plan(codec="h264")["autoResolution"], "480")

    def test_the_estimate_is_under_the_limit(self):
        for megabytes in (10, 16, 18, 100):
            result = plan(megabytes=megabytes)
            self.assertLess(result["estimatedBytes"], result["limitBytes"])

    def test_never_enlarges_and_keeps_even_sides(self):
        for width, height in ((640, 360), (1081, 1921), (3840, 1608), (200, 150)):
            result = plan(source(width=width, height=height))
            for rung in result["resolutions"]:
                self.assertLessEqual(rung["width"], width + 1)
                self.assertEqual((rung["width"] % 2, rung["height"] % 2), (0, 0))
        small = plan(source(width=640, height=360), resolution="720")["selected"]
        self.assertEqual((small["width"], small["height"]), (640, 360))

    def test_every_smaller_size_is_honoured(self):
        for rung in ("720", "480", "360", "240"):
            self.assertEqual(plan(resolution=rung)["selected"]["width"], int(rung))

    def test_short_of_bits_a_high_frame_rate_goes_first(self):
        by_id = {r["id"]: r for r in plan(source(fps=60.0))["resolutions"]}
        self.assertEqual(by_id["source"]["fps"], 30)
        self.assertEqual(plan(source(fps=60.0), megabytes=100)["selected"]["fps"], 60)

    def test_sound_shrinks_with_the_budget_and_never_grows(self):
        self.assertEqual(plan()["selected"]["audioKbps"], 96)
        self.assertEqual(plan(source(audio_kbps=40))["selected"]["audioKbps"], 40)
        self.assertIsNone(plan(keep_audio=False)["selected"]["audioKbps"])
        self.assertIsNone(plan(source(audio_index=None))["selected"]["audioKbps"])

    def test_already_small_enough(self):
        self.assertEqual(plan(source(size=16_000_000))["status"], "already_fits")
        self.assertEqual(plan(source(size=16_000_001))["status"], "ready")

    def test_impossible_names_a_size_that_works(self):
        long = source(duration=3 * 3600.0, size=4_000_000_000)
        result = plan(long)
        self.assertEqual(result["status"], "impossible")
        smallest = result["smallestMegabytes"]
        self.assertEqual(plan(long, megabytes=smallest)["status"], "ready")
        self.assertEqual(plan(long, megabytes=smallest - 1)["status"], "impossible")

    def test_bad_requests_are_explained(self):
        good = {"target": {"kind": "size", "megabytes": 16}}
        compress.parse_request(good)
        for bad in ({}, {"target": 5}, {"target": {"kind": "size"}},
                    *({"target": {"kind": "size", "megabytes": v}}
                      for v in (0, -1, "x", None, True, float("nan"), float("inf"), 1e9)),
                    {"target": {"kind": "bitrate", "videoKbps": 10}},
                    {**good, "codec": "vp9"}, {**good, "codec": []},
                    {**good, "resolution": "999"}):
            with self.subTest(bad=bad), self.assertRaises(ConversionError):
                compress.parse_request(bad)

    def test_options_survive_a_round_trip(self):
        request = compress.Request("bitrate", 800, "720", "h265", False)
        self.assertEqual(compress.parse_request(request.to_options()), request)

    def test_probe_reads_the_picture_as_displayed(self):
        video = {"index": 1, "codec_type": "video", "width": 1920, "height": 1080,
                 "avg_frame_rate": "30000/1001", "codec_name": "hevc",
                 "side_data_list": [{"rotation": -90}], "color_transfer": "arib-std-b67"}
        cover = {"index": 0, "codec_type": "video", "width": 500, "height": 500,
                 "disposition": {"attached_pic": 1}}
        found = compress.source_from_probe(
            "a.mov", 1, {"streams": [cover, video], "format": {"duration": "5"}})
        self.assertEqual((found.width, found.height, found.video_index), (1080, 1920, 1))
        self.assertTrue(found.hdr)
        for data in ({}, {"streams": [cover], "format": {"duration": "5"}},
                     {"streams": [video]}):
            with self.assertRaises(ConversionError):
                compress.source_from_probe("a.mov", 1, data)


def probe(path):
    return json.loads(subprocess.check_output([
        "ffprobe", "-v", "quiet", "-print_format", "json", "-show_streams",
        "-show_format", str(path)]))


@unittest.skipUnless(FFMPEG and shutil.which("ffprobe"), "needs FFmpeg")
class Encoding(unittest.IsolatedAsyncioTestCase):
    @classmethod
    def setUpClass(cls):
        cls.clip = Path(WORKSPACE) / "holiday clip.mp4"
        # Noise is the worst case for rate control, which is the point.
        subprocess.check_call([
            FFMPEG, "-v", "error", "-y",
            "-f", "lavfi", "-i", "testsrc2=s=1280x720:r=30:d=8,noise=alls=25:allf=t",
            "-f", "lavfi", "-i", "sine=f=440:d=8",
            "-c:v", "libx264", "-preset", "ultrafast", "-crf", "20", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(cls.clip)])

    async def asyncSetUp(self):
        config.ensure_dirs()
        db.init()
        await capabilities.discover()

    async def add(self, path=None):
        path = path or self.clip
        folder = config.INBOX_DIR / os.urandom(6).hex()
        folder.mkdir(parents=True)
        shutil.copy(path, folder / path.name)
        return (await main._register_file(path.name, folder / path.name))["id"]

    async def compress(self, file_id, megabytes=1, **extra):
        started = await main.compress_start(
            {"fileIds": file_id if isinstance(file_id, list) else [file_id],
             "target": {"kind": "size", "megabytes": megabytes}, **extra})
        job = jobs.get(started["id"])
        await job._task
        return job

    async def test_both_codecs_land_under_the_limit(self):
        file_id = await self.add()
        for codec, name in (("h264", "h264"), ("h265", "hevc")):
            with self.subTest(codec=codec):
                job = await self.compress(file_id, codec=codec, resolution="480")
                self.assertEqual(job.status, "completed", job.to_dict()["items"])
                out = job.items[0].outputs[0]
                self.assertEqual(out.name, "holiday clip-compressed.mp4")
                self.assertLessEqual(out.path.stat().st_size, 1_000_000)
                self.assertGreater(out.path.stat().st_size, 600_000)
                video = probe(out.path)["streams"][0]
                self.assertEqual((video["codec_name"], video["width"], video["height"]),
                                 (name, 854, 480))
                self.assertEqual(video["codec_tag_string"],
                                 "hvc1" if codec == "h265" else "avc1")
                self.assertAlmostEqual(float(probe(out.path)["format"]["duration"]), 8, delta=0.2)
                self.assertEqual(list(job.workdir.rglob("pass-*")), [])

    async def test_an_overshoot_is_measured_and_corrected(self):
        file_id = await self.add()
        real, asked = compress.pass_args, []

        def generous(*args, **kwargs):
            if kwargs["number"] == 2:
                asked.append(kwargs["video_kbps"])
                if len(asked) == 1:
                    kwargs["video_kbps"] = int(kwargs["video_kbps"] * 1.6)
            return real(*args, **kwargs)

        compress.pass_args = generous
        try:
            job = await self.compress(file_id, resolution="480")
        finally:
            compress.pass_args = real
        self.assertGreaterEqual(len(asked), 2)
        self.assertLess(asked[1], asked[0])
        self.assertLessEqual(job.items[0].outputs[0].size, 1_000_000)

    async def test_a_result_still_over_the_limit_says_so(self):
        file_id = await self.add()
        real = compress.pass_args
        compress.pass_args = lambda *a, **k: real(*a, **{**k, "video_kbps": 4000})
        try:
            job = await self.compress(file_id, resolution="480")
        finally:
            compress.pass_args = real
        self.assertEqual(job.status, "completed_with_warnings")
        self.assertIn("Still over the limit", [w["title"] for w in job.items[0].warnings])

    async def test_sideways_phone_video_comes_out_upright(self):
        turned = Path(WORKSPACE) / "phone.mp4"
        subprocess.check_call([FFMPEG, "-v", "error", "-y", "-display_rotation", "90",
                               "-i", str(self.clip), "-c", "copy", str(turned)])
        job = await self.compress(await self.add(turned), resolution="360", keepAudio=False)
        data = probe(job.items[0].outputs[0].path)
        self.assertEqual(len(data["streams"]), 1)
        video = data["streams"][0]
        self.assertEqual((video["width"], video["height"]), (360, 640))
        self.assertFalse([s for s in video.get("side_data_list", []) if s.get("rotation")])

    async def test_cancelling_stops_ffmpeg_at_once(self):
        long = Path(WORKSPACE) / "long.mp4"
        subprocess.check_call([FFMPEG, "-v", "error", "-y", "-stream_loop", "30",
                               "-i", str(self.clip), "-c", "copy", str(long)])
        started = await main.compress_start({
            "fileIds": [await self.add(long)], "codec": "h265", "resolution": "source",
            "target": {"kind": "size", "megabytes": 40}})
        job = jobs.get(started["id"])
        while job.items[0].progress <= 0:
            await asyncio.sleep(0.1)
        began = time.monotonic()
        await jobs.cancel(job)
        await asyncio.wait_for(job._task, 10)
        self.assertLess(time.monotonic() - began, 5)
        self.assertEqual(job.status, "cancelled")
        self.assertEqual(list(job.output_dir.iterdir()), [])
        running = subprocess.run(["pgrep", "-f", str(config.INBOX_DIR.resolve())],
                                 capture_output=True, text=True).stdout
        self.assertEqual(running, "")

    async def test_running_again_from_history_compresses_again(self):
        job = await self.compress(await self.add(), resolution="360")
        again = jobs.get((await main.rerun(job.id, {}))["id"])
        await again._task
        self.assertTrue(again.pinned)
        self.assertLessEqual(again.items[0].outputs[0].size, 1_000_000)

    async def test_a_batch_runs_in_parallel_within_the_limits(self):
        ids = [await self.add() for _ in range(4)]  # all four share one name
        tiny = Path(WORKSPACE) / "tiny.mp4"
        subprocess.check_call([FFMPEG, "-v", "error", "-y", "-t", "1", "-i",
                               str(self.clip), "-vf", "scale=160:90", str(tiny)])
        ids.append(await self.add(tiny))
        started = await main.compress_start({
            "fileIds": ids, "target": {"kind": "size", "megabytes": 1}, "resolution": "360"})
        job = jobs.get(started["id"])
        self.assertEqual(len(job.items), 4)  # the tiny one already fits
        most = 0
        while not job._task.done():
            most = max(most, sum(i.status == "running" for i in job.items))
            await asyncio.sleep(0.02)
        self.assertEqual(most, min(4, machine.video_slots()))
        outputs = [i.outputs[0] for i in job.items]
        self.assertEqual(len({o.path for o in outputs}), 4)
        for out in outputs:
            self.assertLessEqual(out.size, 1_000_000)
            self.assertAlmostEqual(float(probe(out.path)["format"]["duration"]), 8, delta=0.2)
        self.assertEqual(compress._memory_claimed, 0)

    async def test_memory_budget_holds_encodes_back_but_never_all_of_them(self):
        ids = [await self.add() for _ in range(3)]
        real_slots, real_budget = machine.video_slots, machine.video_memory_budget
        machine.video_slots, machine.video_memory_budget = lambda: 3, lambda: 1
        try:
            started = await main.compress_start({
                "fileIds": ids, "target": {"kind": "size", "megabytes": 1},
                "resolution": "360"})
            job = jobs.get(started["id"])
            most = 0
            while not job._task.done():
                most = max(most, compress._memory_claimed)
                await asyncio.sleep(0.02)
        finally:
            machine.video_slots, machine.video_memory_budget = real_slots, real_budget
        self.assertEqual(most, compress._SMALL_ENCODE)
        self.assertEqual(job.status, "completed")

    async def test_refused_before_a_job_exists(self):
        file_id = await self.add()
        before = len(jobs._JOBS)
        for megabytes in (900, 0):
            with self.assertRaises(ConversionError):
                await self.compress(file_id, megabytes=megabytes)
        self.assertEqual(len(jobs._JOBS), before)


def tearDownModule():
    shutil.rmtree(WORKSPACE, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
