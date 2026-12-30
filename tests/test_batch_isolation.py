"""Run with desktop/runtime/bin/python3 tests/test_batch_isolation.py.

Files in a batch are converted at the same time. Each must come out as its own
file with its own contents. Every case here once "completed" with files missing,
or holding another file's contents.
"""
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import zipfile
from io import BytesIO
from pathlib import Path

WORKSPACE = tempfile.mkdtemp(prefix="convertor-batch-")
os.environ["CONVERTOR_WORKSPACE"] = WORKSPACE
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "engine"))

from PIL import Image  # noqa: E402

from app import capabilities, config, converters, db, engines, jobs, main  # noqa: E402

COLOURS = [(255, 0, 0), (0, 255, 0), (0, 0, 255), (255, 255, 0), (0, 255, 255)]
FFMPEG = shutil.which("ffmpeg")


def nearest(path):
    with Image.open(path) as image:
        pixel = image.convert("RGB").getpixel((image.width // 2, image.height // 2))
    return min(COLOURS, key=lambda c: sum(abs(a - b) for a, b in zip(c, pixel)))


class BatchIsolation(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        config.ensure_dirs()
        db.init()
        await capabilities.discover()
        converters.load()

    async def add(self, name, content):
        folder = config.INBOX_DIR / os.urandom(6).hex()
        folder.mkdir(parents=True)
        path = folder / name
        content(path) if callable(content) else path.write_bytes(content)
        return (await main._register_file(name, path))["id"]

    def picture(self, colour, size=(64, 64)):
        return lambda path: Image.new("RGB", size, colour).save(path)

    async def convert(self, ids, target, **options):
        started = await main.create_job(
            {"fileIds": ids, "target": target, "mode": "each", "options": options})
        job = jobs.get(started["id"])
        await job._task
        self.assertEqual([i.error for i in job.items], [None] * len(ids))
        return job

    def assert_own_contents(self, job):
        outputs = [i.outputs[0].path for i in job.items]
        self.assertEqual(len(set(outputs)), len(outputs), "two files share one output")
        self.assertEqual([nearest(p) for p in outputs], COLOURS[:len(outputs)])

    async def test_same_name(self):
        ids = [await self.add("IMG_0001.png", self.picture(c)) for c in COLOURS]
        job = await self.convert(ids, "webp")
        self.assert_own_contents(job)
        self.assertEqual([i.outputs[0].name for i in job.items][:3],
                         ["IMG_0001.webp", "IMG_0001 (2).webp", "IMG_0001 (3).webp"])

    async def test_names_that_differ_only_by_extension_or_case(self):
        names = ["a.png", "a.bmp", "A.png", "a (2).png", "a.tiff"]
        ids = [await self.add(n, self.picture(c)) for n, c in zip(names, COLOURS)]
        self.assert_own_contents(await self.convert(ids, "webp"))

    async def test_a_naming_pattern_without_the_name(self):
        ids = [await self.add(f"{i}.png", self.picture(c)) for i, c in enumerate(COLOURS)]
        for policy in ("number", "overwrite"):
            with self.subTest(policy=policy):
                self.assert_own_contents(await self.convert(
                    ids, "webp", naming="holiday.{ext}", on_conflict=policy))

    @unittest.skipUnless(shutil.which("rsvg-convert"), "needs librsvg")
    async def test_different_names_do_not_share_working_files(self):
        def drawing(colour):
            return (f'<svg xmlns="http://www.w3.org/2000/svg" width="900" height="900">'
                    f'<rect width="900" height="900" fill="rgb{colour}"/></svg>').encode()
        ids = [await self.add(f"logo-{i}.svg", drawing(c)) for i, c in enumerate(COLOURS)]
        self.assert_own_contents(await self.convert(ids, "webp"))

    @unittest.skipUnless(FFMPEG, "needs FFmpeg")
    async def test_same_name_clips_to_gif(self):
        def clip(colour):
            return lambda path: subprocess.check_call([
                FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i",
                "color=c=0x%02x%02x%02x:s=160x120:d=1:r=10" % colour, "-pix_fmt", "yuv420p",
                str(path)])
        ids = [await self.add("clip.mp4", clip(c)) for c in COLOURS[:3]]
        self.assert_own_contents(await self.convert(ids, "gif"))

    @unittest.skipUnless(engines.available("libreoffice"), "needs LibreOffice")
    async def test_documents_do_not_swap(self):
        ids = [await self.add(f"letter-{w}.rtf", ("{\\rtf1 %s}" % w).encode())
               for w in ("alpha", "bravo", "charlie")]
        job = await self.convert(ids, "txt")
        for item, word in zip(job.items, ("alpha", "bravo", "charlie")):
            self.assertIn(word, item.outputs[0].path.read_text("utf-8", "replace"))

    async def test_archives_with_one_name_stay_apart_and_download_whole(self):
        def packed(text):
            buffer = BytesIO()
            with zipfile.ZipFile(buffer, "w") as archive:
                archive.writestr("readme.txt", text)
            return buffer.getvalue()
        ids = [await self.add("data.zip", packed(t)) for t in ("one", "two")]
        job = await self.convert(ids, "files")
        self.assertEqual([i.outputs[0].path.read_text() for i in job.items], ["one", "two"])
        response = await main.download_all(job.id)
        body = b"".join([chunk async for chunk in response.body_iterator])
        with zipfile.ZipFile(BytesIO(body)) as archive:
            self.assertEqual(sorted(archive.read(n) for n in set(archive.namelist())),
                             [b"one", b"two"])


def tearDownModule():
    shutil.rmtree(WORKSPACE, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
