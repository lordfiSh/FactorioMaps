"""Small, deterministic fixtures for the capture post-processing steps."""

import io
import json
import tempfile
import unittest
from argparse import Namespace
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

import numpy
from PIL import Image

import crop
import ref
import zoom


class RenderTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.images = self.root / "world" / "Images"
        self.today = self.images / "3" / "nauvis" / "day"
        self.today.mkdir(parents=True)
        self.args = Namespace(maxthreads=2, cropthreads=None, zoomthreads=None, refthreads=None,
                              quality=57, no_compress=False, verbose=False)
        # Leave the test runner's process priority alone.
        priority = patch("psutil.Process.nice")
        priority.start()
        self.addCleanup(priority.stop)
        self.log = io.StringIO()
        redirect = redirect_stdout(self.log)
        redirect.__enter__()
        self.addCleanup(redirect.__exit__, None, None, None)

    def metadata(self, snapshots=("3",), minimum=18):
        surface = {"day": True, "zoom": {"max": 20, "min": minimum}, "links": []}
        maps = [{"path": p, "surfaces": {"nauvis": surface}} for p in snapshots]
        (self.images.parent / "mapInfo.json").write_text(json.dumps({"maps": maps}))

    def tile(self, x, y, color, snapshot="3", z=20):
        suffix = ".png" if snapshot == "3" else ".jpg"
        path = self.images / snapshot / "nauvis" / "day" / str(z) / str(x) / (str(y) + suffix)
        path.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (64, 64), color).save(path)
        return path

    def render(self, thumbnail=True):
        zoom.zoom("world", "3", "nauvis", "day", self.root, thumbnail, self.args)

    def test_sparse_tree_negative_coordinates_and_uncompressed_thumbnail(self):
        self.metadata()
        # Interleave two branches deliberately, crossing zero on both axes.
        colors = {(-2, -2): "red", (0, 0): "green", (-1, -2): "blue", (1, 1): "white"}
        groups = {}
        paths = set()
        for (x, y), color in colors.items():
            self.tile(x, y, color)
            pos = x // 2, y // 2
            group = groups.setdefault(pos, Image.new("RGB", (64, 64), zoom.BACKGROUNDCOLOR))
            group.paste(Image.new("RGB", (32, 32), color), ((x % 2) * 32, (y % 2) * 32))
            for shift in range(3):
                paths.add(f"{20 - shift}/{x >> shift}/{y >> shift}.jpg")

        # The second resize filters the joins inside each 2x2 group.
        expected = Image.new("RGB", (64, 64), zoom.BACKGROUNDCOLOR)
        for (x, y), group in groups.items():
            expected.paste(group.resize((32, 32), Image.Resampling.LANCZOS), ((x + 1) * 32, (y + 1) * 32))
        self.render()
        self.assertEqual(paths, {f.relative_to(self.today).as_posix() for f in self.today.rglob("*.jpg")})
        self.assertFalse(list(self.today.rglob("*.png")))
        with Image.open(self.images / "thumbnail.png") as thumb:
            self.assertEqual(expected.tobytes(), thumb.tobytes())
        self.assertIn("zoom 100.0% done", self.log.getvalue())

    def test_newest_available_sibling_is_used_at_each_level(self):
        self.metadata(("1", "2", "3"))
        self.tile(0, 0, "red")
        self.tile(1, 0, "black", "1")
        self.tile(1, 0, "blue", "2")
        self.tile(0, 1, "white", "1", z=19)
        self.args.zoomthreads = 1
        self.render(False)
        with Image.open(self.today / "18/0/0.jpg") as tile:
            for pos, rgb in [((8, 8), (255, 0, 0)), ((24, 8), (0, 0, 255)),
                             ((8, 48), (255, 255, 255)), ((48, 48), zoom.BACKGROUNDCOLOR)]:
                self.assertLess(max(abs(a - b) for a, b in zip(tile.getpixel(pos), rgb)), 12)
        self.assertFalse((self.today / "20/1/0.jpg").exists())
        self.assertFalse((self.images / "thumbnail.png").exists())

    def test_encoder_matches_the_previous_bgr_conversion_at_custom_quality(self):
        self.metadata()
        pixels = numpy.random.default_rng(42).integers(0, 256, (64, 64, 3), dtype="uint8")
        path = self.tile(0, 0, "black")
        Image.fromarray(pixels).save(path)
        self.render()
        expected = zoom.jpeg.encode(pixels[:, :, ::-1].copy(), quality=self.args.quality)
        self.assertEqual(expected, path.with_suffix(".jpg").read_bytes())

    def test_no_compress_and_one_changed_tile_on_a_large_map(self):
        self.metadata(minimum=10)
        path = self.tile(-1, 2, "red")
        self.args.no_compress = True
        self.render()
        expected = io.BytesIO()
        Image.new("RGB", (64, 64), "red").save(expected, format="JPEG", subsampling=0, quality=100)
        self.assertEqual(expected.getvalue(), path.with_suffix(".jpg").read_bytes())
        self.assertEqual(len(list(self.today.rglob("*.jpg"))), 11)
        with Image.open(self.images / "thumbnail.png") as thumb:
            self.assertEqual(thumb.size, (1, 1))

    def test_unchanged_snapshot_leaves_thumbnail_alone(self):
        self.metadata()
        (self.today / "20/1").mkdir(parents=True)
        thumb = self.images / "thumbnail.png"
        thumb.write_bytes(b"previous")
        self.render()
        self.assertEqual(b"previous", thumb.read_bytes())
        self.assertIn("zoom 100.0% done", self.log.getvalue())

    def test_worker_failure_is_reported_and_failed_input_is_retained(self):
        self.metadata()
        path = self.tile(0, 0, "black")
        with patch.object(zoom, "saveCompress", side_effect=OSError("disk full")):
            with self.assertRaisesRegex(OSError, "disk full"):
                self.render()
        self.assertTrue(path.exists())
        self.assertNotIn("zoom 100.0% done", self.log.getvalue())

    def test_crop_retries_only_while_screenshots_are_being_written(self):
        line = "2 4 16 24 0 3/nauvis/day/20/0/0.png"
        self.assertEqual(line, crop.work(line, self.images, complete=False))
        with self.assertRaises(FileNotFoundError):
            crop.work(line, self.images, complete=True)
        path = self.tile(0, 0, "white")
        (self.today / "crop.txt").write_text("v2\n" + line)
        (self.today / "done.txt").touch()
        crop.crop("world", "3", "nauvis", "day", self.root, self.args)
        with Image.open(path) as cropped:
            self.assertEqual((16, 24), cropped.size)

    def test_repeat_render_keeps_only_changed_tiles_and_direct_crop_neighbours(self):
        self.metadata(("1", "3"))
        for x in range(3):
            self.tile(x, 0, "black", "1")
            self.tile(x, 0, "black" if x else "white")
        old = self.images / "1/nauvis/day"
        (old / "crop.txt").write_text("v2")
        (self.today / "crop.txt").write_text("v2\n0 0 64 64 3 3/nauvis/day/20/0/0.png")
        ref.ref("world", "3", "nauvis", "day", self.root, self.args)
        self.assertEqual({"0 0", "1 0"}, set((self.today / "ref.txt").read_text().splitlines()))
        self.assertFalse((self.today / "20/2/0.png").exists())
        self.render()
        self.assertTrue((self.today / "18/0/0.jpg").is_file())
