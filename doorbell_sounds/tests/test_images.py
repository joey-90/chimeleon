import json
import os
import subprocess
import tempfile
import unittest

import images

TMP = tempfile.mkdtemp()


def make(name, args):
    path = os.path.join(TMP, name)
    subprocess.run(["ffmpeg", "-loglevel", "error", "-y"] + args + [path], check=True)
    return path


def size_of(path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "stream=width,height,pix_fmt", "-of", "json", path],
                         capture_output=True, text=True).stdout
    return json.loads(out)["streams"][0]


class ImageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.gif = make("a.gif", ["-f", "lavfi", "-i", "testsrc2=size=320x180:rate=15:duration=4", "-vf",
                                 "split[a][b];[a]palettegen[p];[b][p]paletteuse"])
        cls.still = make("s.png", ["-f", "lavfi", "-i", "testsrc2=size=300x500:rate=1:duration=1", "-frames:v", "1"])
        cls.video = make("v.mp4", ["-f", "lavfi", "-i", "mandelbrot=size=640x360:rate=25", "-t", "8", "-pix_fmt", "yuv420p"])
        cls.out = os.path.join(TMP, "out.png")

    def test_probe(self):
        self.assertAlmostEqual(images.probe(self.gif)["duration"], 4.0, delta=0.3)
        self.assertEqual(images.probe(self.still)["duration"], 0.0)

    def test_strip_geometry_and_metadata(self):
        r = images.convert(self.gif, self.out, start=0, length=3, fps=10)
        s = size_of(self.out)
        self.assertEqual((s["height"], s["width"]), (240, 240 * r["frames"]))
        self.assertEqual(r["frames"], 30)
        self.assertEqual(r["duration_ms"], 3000)       # total animation time, as the doorbell's own entry (57 frames, 3240 ms)
        self.assertLessEqual(r["bytes"], images.MAX_BYTES)
        self.assertEqual(s["pix_fmt"], "pal8")

    def test_frame_cap_and_clamping(self):
        r = images.convert(self.video, self.out, start=0, length=8, fps=20)
        self.assertLessEqual(r["frames"], images.MAX_FRAMES)
        self.assertEqual(size_of(self.out)["width"], 240 * r["frames"])
        r = images.convert(self.gif, self.out, start=99, length=99, fps=999)   # silly numbers are clamped, not rejected
        self.assertGreaterEqual(r["frames"], 1)

    def test_still_picture_is_one_square_frame(self):
        for fit in ("cover", "contain"):
            r = images.convert(self.still, self.out, fit=fit)
            self.assertEqual((r["frames"], r["still"]), (1, True))
            s = size_of(self.out)
            self.assertEqual((s["width"], s["height"]), (240, 240))

    def test_shrinks_to_fit_limit(self):
        orig = images.MAX_BYTES
        try:
            images.MAX_BYTES = 400000
            r = images.convert(self.video, self.out, start=0, length=8, fps=20)
            self.assertLessEqual(r["bytes"], 400000)
            images.MAX_BYTES = 500
            with self.assertRaises(images.ImageError):
                images.convert(self.video, self.out, start=0, length=8, fps=20)
        finally:
            images.MAX_BYTES = orig

    def test_junk_is_rejected_plainly(self):
        junk = os.path.join(TMP, "junk.gif")
        open(junk, "w").write("not an image")
        with self.assertRaises(images.ImageError) as cm:
            images.convert(junk, self.out)
        self.assertIn("could not be read", str(cm.exception))


if __name__ == "__main__":
    unittest.main()
