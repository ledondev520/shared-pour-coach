import tempfile
import threading
import unittest
from importlib.util import find_spec
from pathlib import Path
from types import SimpleNamespace

from support import driver, wait_until

from shared_pour_coach.hal.camera import FULL, FramePump, MaixCamera, ReplayCamera, open_camera, parse_roi, render_scene, replay_frame
from shared_pour_coach.hal.pixels import read_ppm


class Camera:
    """Counts what happens to it, and by which thread."""

    def __init__(self, fail: int = 0) -> None:
        self.reads, self.closed_by, self.fail = 0, [], fail

    def read(self, t_ms):
        assert not self.closed_by, "read after close"
        self.reads += 1
        if self.reads <= self.fail:
            raise RuntimeError("driver")
        return render_scene({"kind": "bed"}, t_ms)

    def close(self) -> None:
        self.closed_by.append(threading.current_thread().name)


class FramePumpTest(unittest.TestCase):
    def test_one_owner_one_close(self):
        camera = Camera()
        pump = FramePump(camera, lambda: 42, 0.002)
        with self.assertRaisesRegex(RuntimeError, "已经在用"):
            FramePump(Camera(), lambda: 0)
        packet = wait_until(pump.take)
        self.assertEqual(packet.t_ms, 42)
        pump.close()
        pump.close()
        self.assertEqual(camera.closed_by, ["camera"])  # by the thread that reads it, so never during a read
        reads = camera.reads
        again = FramePump(Camera(), lambda: 0, 0.002)  # the next session may open it
        again.close()
        self.assertEqual(camera.reads, reads)

    def test_a_frame_is_handed_out_once(self):
        pump = FramePump(Camera(), lambda: 0, 60)
        self.addCleanup(pump.close)
        wait_until(pump.take)
        self.assertIsNone(pump.take())

    def test_driver_errors_are_shown_and_survived(self):
        camera = Camera(fail=3)
        pump = FramePump(camera, lambda: 0, 0.02)
        self.addCleanup(pump.close)
        self.assertEqual(wait_until(lambda: pump.error), "摄像头错误: RuntimeError")
        wait_until(pump.take)
        self.assertEqual(pump.error, "")


class FakeImage:
    def __init__(self, width: int, height: int, log: list) -> None:
        self.width, self.height, self.log = width, height, log

    def crop(self, x, y, w, h):
        self.log.append(("crop", x, y, w, h))
        return FakeImage(w, h, self.log)

    def resize(self, w, h):
        return FakeImage(w, h, self.log)

    def to_format(self, _):
        return self

    def to_jpeg(self, quality):
        return SimpleNamespace(to_bytes=lambda: b"\xff\xd8%dx%d" % (self.width, self.height))

    def to_bytes(self):
        return bytes(self.width * self.height)


class MaixCameraTest(unittest.TestCase):
    def maix(self) -> tuple[list, dict]:
        log = []

        class Sensor:
            def __init__(self, w, h) -> None:
                self.size = w, h
                log.append(("open", w, h))

            def skip_frames(self, n) -> None:
                log.append(("skip", n))

            def read(self):
                return FakeImage(*self.size, log)

            def close(self) -> None:
                log.append(("close",))

        return log, {"camera": SimpleNamespace(Camera=Sensor), "image": SimpleNamespace(Format=SimpleNamespace(FMT_GRAYSCALE=1))}

    def test_one_sensor_is_opened_held_and_closed_once(self):
        log, members = self.maix()
        with driver("maix", **members):
            camera = open_camera("auto")
        self.assertIsInstance(camera, MaixCamera)
        self.assertEqual(log, [])  # nothing is opened before the first read
        first, second = camera.read(1), camera.read(2)
        camera.close()
        self.assertEqual([e for e in log if e[0] != "skip"], [("open", 640, 480), ("close",)])
        self.assertEqual(log.count(("skip", 1)), 6)  # three queued pictures before each shot
        self.assertEqual((first.mime, first.data, len(first.luma), second.t_ms), ("image/jpeg", b"\xff\xd8640x480", 32 * 24, 2))

    def test_region_of_interest(self):
        log, members = self.maix()
        with driver("maix", **members):
            shot = open_camera("maix", (0.25, 0.25, 0.5, 0.5)).read(0)
        self.assertIn(("open", 1280, 960), log)
        self.assertIn(("crop", 320, 240, 640, 480), log)
        self.assertEqual((shot.data, shot.roi), (b"\xff\xd8640x480", (0.25, 0.25, 0.5, 0.5)))

    def test_a_camera_that_was_never_read_needs_no_close(self):
        log, members = self.maix()
        with driver("maix", **members):
            open_camera("maix").close()
        self.assertEqual(log, [])


class SourcesTest(unittest.TestCase):
    def test_choice(self):
        self.assertIsNone(open_camera("none"))
        with driver("maix"), self.assertRaisesRegex(RuntimeError, "MaixPy"):
            open_camera("maix")
        with driver("maix"), driver("cv2"), self.assertRaisesRegex(RuntimeError, "requirements-live.txt"):
            open_camera("0")

    def test_roi(self):
        self.assertEqual(parse_roi("0.2,0.1,0.6,0.8"), (0.2, 0.1, 0.6, 0.8))
        self.assertEqual(parse_roi("0,0,1,1"), FULL)
        for bad in ("", "1,2", "a,b,c,d", "0.5,0,0.6,1", "0,0,0,1", "-0.1,0,0.5,0.5", "nan,0,1,1"):
            with self.assertRaises(ValueError):
                parse_roi(bad)

    def test_recorded_camera_runs_on_live_time(self):
        camera = ReplayCamera([{"t": 0, "touch": "scan"}, {"t": 100, "frame": {"kind": "bed", "tilt": 1}}, {"t": 900, "frame": {"kind": "bed"}}])
        self.assertIsNone(camera.read(50_000))
        early, late = camera.read(50_100), camera.read(59_999)
        self.assertEqual((early.t_ms, late.t_ms), (50_100, 59_999))
        self.assertNotEqual(early.luma, late.luma)

    def test_recorded_pictures_stay_next_to_the_recording(self):
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "a.jpg").write_bytes(b"\xff\xd8")
            self.assertEqual(replay_frame({"file": "a.jpg"}, 7, Path(folder)).data, b"\xff\xd8")
            for bad in ("/etc/passwd", "../a.jpg", "b/../../a.jpg"):
                with self.assertRaisesRegex(ValueError, "next to"):
                    replay_frame({"file": bad}, 7, Path(folder))
            with self.assertRaises(ValueError):
                replay_frame({"file": "a.jpg"}, 7)

    def test_synthetic_frames(self):
        packet = render_scene({"kind": "brew", "level": 0.5}, 5)
        raster = read_ppm(packet.data)
        self.assertEqual((raster.width, raster.height, len(packet.luma)), (320, 240, 32 * 24))
        self.assertEqual(packet, render_scene({"kind": "brew", "level": 0.5}, 5))
        self.assertLess(render_scene({"kind": "brew", "light": 0.04}, 5).light, 0.08)
        self.assertEqual(render_scene({"kind": "bag", "text": "瑰夏"}, 5).text, "瑰夏")
        self.assertEqual(render_scene({"kind": "bag", "text": "瑰夏", "blur": 1}, 5).text, "")
        with self.assertRaises(ValueError):
            render_scene({"kind": "cat"}, 5)

    @unittest.skipUnless(find_spec("cv2") and find_spec("numpy"), "OpenCV is an optional extra")
    def test_opencv_reads_a_video_file(self):
        import cv2
        import numpy

        with tempfile.TemporaryDirectory() as folder:
            path = str(Path(folder) / "a.avi")
            out = cv2.VideoWriter(path, cv2.VideoWriter_fourcc(*"MJPG"), 5, (1280, 720))
            for level in (40, 200):
                out.write(numpy.full((720, 1280, 3), level, numpy.uint8))
            out.release()
            camera = open_camera(path, (0.25, 0.0, 0.5, 1.0))
            first, second, end = camera.read(1), camera.read(2), camera.read(3)
            camera.close()
        self.assertEqual((first.data[:2], len(first.luma), end), (b"\xff\xd8", 32 * 24, None))
        self.assertLess(first.light, second.light)
        self.assertEqual(cv2.imdecode(numpy.frombuffer(first.data, numpy.uint8), 1).shape, (720, 640, 3))


if __name__ == "__main__":
    unittest.main()
