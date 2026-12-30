"""Camera sources, and the one thread that owns whichever is in use.

All of them return FramePacket; none of them guesses when there is no picture. PineaCAM units open their
sensor through MaixPy, so `auto` tries that first and then V4L2.
"""
from __future__ import annotations

import math
import random
import threading
from bisect import bisect_right
from collections.abc import Callable
from functools import lru_cache
from pathlib import Path

from ..models import FramePacket
from .pixels import RGB, Raster
from .scale import load_replay

LUMA_W, LUMA_H = 32, 24
JPEG_WIDTH = 640  # enough for the model to see the bed, small enough to upload in a brew
Roi = tuple[float, float, float, float]  # x, y, width, height as fractions of the frame
FULL: Roi = (0.0, 0.0, 1.0, 1.0)


def parse_roi(text: str) -> Roi:
    try:
        x, y, w, h = map(float, text.split(","))
    except ValueError:
        raise ValueError("ROI 写成 x,y,w,h，例如 0.2,0.1,0.6,0.8") from None
    if not (0 <= x < 1 and 0 <= y < 1 and 0.05 <= w <= 1 - x + 1e-9 and 0.05 <= h <= 1 - y + 1e-9):
        raise ValueError("ROI 要落在画面内")
    return x, y, w, h


class OpenCVCamera:
    """`/dev/video0` over V4L2, a USB camera index, or a recorded video file."""

    def __init__(self, source: str, roi: Roi = FULL) -> None:
        try:
            import cv2
        except ImportError as e:
            raise RuntimeError("摄像头需要 OpenCV: pip install -r requirements-live.txt") from e
        self._cv2, self.roi, self.source = cv2, roi, f"opencv:{source}"
        self._stale = 4 if source.startswith("/dev/") or source.isdigit() else 0  # a live driver queues this many old pictures
        if source.startswith("/dev/"):
            self._cap = cv2.VideoCapture(source, cv2.CAP_V4L2)
        else:
            self._cap = cv2.VideoCapture(int(source) if source.isdigit() else source)
        if not self._cap.isOpened():
            raise RuntimeError(f"打不开摄像头 {source}")

    def read(self, t_ms: int) -> FramePacket | None:
        cv2 = self._cv2
        for _ in range(self._stale):
            self._cap.grab()
        ok, image = self._cap.read()
        if not ok:
            return None
        height, width = image.shape[:2]
        x, y, w, h = self.roi
        image = image[int(y * height):int((y + h) * height), int(x * width):int((x + w) * width)]
        if image.shape[1] > JPEG_WIDTH:
            image = cv2.resize(image, (JPEG_WIDTH, round(image.shape[0] * JPEG_WIDTH / image.shape[1])), interpolation=cv2.INTER_AREA)
        ok, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 85])
        luma = cv2.resize(cv2.cvtColor(image, cv2.COLOR_BGR2GRAY), (LUMA_W, LUMA_H), interpolation=cv2.INTER_AREA)
        return FramePacket(t_ms, jpeg.tobytes(), "image/jpeg", luma.tobytes(), self.roi, self.source) if ok else None

    def close(self) -> None:
        self._cap.release()


class MaixCamera:
    """PineaCAM's sensor through MaixPy: opened by the first read, held, and closed once at the end.

    The official notes ask to close it before every model request. What they warn of is opening it again
    before it is fully closed (AX_POOL error, reboot), and the projects that ran on real boards avoid that
    by holding one sensor for the whole session. So does this one.
    """

    def __init__(self, roi: Roi = FULL) -> None:
        from maix import camera, image

        self._camera, self._image, self.roi, self.source = camera, image, roi, "maix"
        self._size = (JPEG_WIDTH, 480) if roi == FULL else (1280, 960)
        self._sensor = None

    def read(self, t_ms: int) -> FramePacket | None:
        width, height = self._size
        if self._sensor is None:
            self._sensor = self._camera.Camera(width, height)
        for _ in range(3):  # the driver queues three old pictures; one call each, as every call holds Python's lock
            self._sensor.skip_frames(1)
        shot = self._sensor.read()
        if shot is None:
            return None
        if self.roi != FULL:
            x, y, w, h = self.roi
            shot = shot.crop(int(x * width), int(y * height), int(w * width), int(h * height))
            shot = shot.resize(JPEG_WIDTH, round(JPEG_WIDTH * (h * height) / (w * width)))
        luma = shot.resize(LUMA_W, LUMA_H).to_format(self._image.Format.FMT_GRAYSCALE).to_bytes()
        return FramePacket(t_ms, bytes(shot.to_jpeg(85).to_bytes()), "image/jpeg", bytes(luma), self.roi, self.source)

    def close(self) -> None:
        if self._sensor is not None:
            self._sensor.close()  # never read again: MaixPy would silently reopen the sensor


class ReplayCamera:
    """The camera half of a recording; its clock starts with the first read."""

    def __init__(self, records: list[dict], folder: Path | None = None) -> None:
        frames = [r for r in records if "frame" in r]
        self._times, self._frames, self._folder = [r["t"] for r in frames], [r["frame"] for r in frames], folder
        self._start: int | None = None

    def read(self, t_ms: int) -> FramePacket | None:
        self._start = t_ms if self._start is None else self._start
        i = bisect_right(self._times, t_ms - self._start) - 1
        return replay_frame(self._frames[i], t_ms, self._folder) if i >= 0 else None

    def close(self) -> None:
        pass


def replay_frame(frame: dict, t_ms: int, folder: Path | None = None) -> FramePacket:
    """`{"file": "shot.jpg"}` loads a recorded picture next to the replay; anything else is a synthetic scene."""
    if "file" not in frame:
        return render_scene(frame, t_ms)
    name = Path(frame["file"])
    if folder is None or name.is_absolute() or ".." in name.parts:
        raise ValueError(f"replay picture must sit next to the replay file: {name}")
    mime = "image/png" if name.suffix.lower() == ".png" else "image/jpeg"
    return FramePacket(t_ms, (folder / name).read_bytes(), mime, source="replay")


class FramePump:
    """The only owner of the camera in this process: one thread reads it, keeps the newest frame and closes it.

    A slow camera or model therefore never holds up the 10 Hz scale loop, and nobody can read a sensor
    that is already closed.
    """

    _in_use = threading.Lock()

    def __init__(self, camera, clock: Callable[[], int], interval_s: float = 0.5) -> None:
        if not FramePump._in_use.acquire(blocking=False):
            raise RuntimeError("摄像头已经在用")
        self._camera, self._clock, self._interval_s = camera, clock, interval_s
        self._lock, self._stop, self._latest = threading.Lock(), threading.Event(), None
        self.error = ""
        self._thread = threading.Thread(target=self._run, name="camera", daemon=True)
        self._thread.start()

    def _run(self) -> None:
        try:
            while not self._stop.is_set():
                try:
                    packet = self._camera.read(self._clock())
                    self.error = "" if packet else "摄像头没有画面"
                    if packet:
                        with self._lock:
                            self._latest = packet
                except Exception as e:  # driver errors differ per backend; the coach goes on by scale
                    self.error = f"摄像头错误: {type(e).__name__}"
                self._stop.wait(self._interval_s)
        finally:
            try:
                self._camera.close()
            finally:
                FramePump._in_use.release()

    def take(self) -> FramePacket | None:
        """The newest frame, once."""
        with self._lock:
            packet, self._latest = self._latest, None
        return packet

    def close(self) -> None:
        self._stop.set()
        self._thread.join(timeout=5)


def open_camera(spec: str, roi: Roi = FULL):
    """`none`, `auto`, `maix`, `replay:FILE`, or anything OpenCV opens. Never falls back to synthetic frames."""
    if spec == "none":
        return None
    if spec.startswith("replay:"):
        path = Path(spec[7:])
        return ReplayCamera(load_replay(path), path.parent)
    if spec in ("auto", "maix"):
        try:
            return MaixCamera(roi)
        except ImportError:
            if spec == "maix":
                raise RuntimeError("这台机器没有 MaixPy") from None
        if not Path("/dev/video0").exists():
            return None
        spec = "/dev/video0"
    return OpenCVCamera(spec, roi)


# --- synthetic scenes --------------------------------------------------------------------------
# A top view of a V60 on a fixed bracket, built from 8 rings x 8 sectors. A cone shows its water
# level as the radius of the wet disc, so `level` moves the edge of the slurry. Real pixels, not
# labels: the gate, the offline provider and, with a key, the real MiniCPM all see the same picture.

SCENE_W, SCENE_H, RINGS, SECTORS, RING_PX = 320, 240, 8, 8, 15

PAPER, SLURRY, FOAM, DRY = (236, 226, 205), (96, 62, 38), (170, 126, 84), (182, 146, 104)
WATER, CRATER, FOG, KETTLE = (222, 236, 250), (24, 14, 9), (226, 228, 230), (118, 122, 128)
GROUNDS, MUD, COUNTER = (84, 54, 34), (44, 27, 18), (74, 80, 74)


@lru_cache(1)
def region_map() -> bytes:
    """Per pixel: ring * 32 + sector * 4 + grain. One lookup table per channel then paints a frame."""
    rng, out = random.Random(7), bytearray()
    grain = [[rng.randrange(4) for _ in range(SCENE_W // 2)] for _ in range(SCENE_H // 2)]
    for y in range(SCENE_H):
        for x in range(SCENE_W):
            dx, dy = x - SCENE_W / 2 + 0.5, y - SCENE_H / 2 + 0.5
            ring = min(RINGS - 1, int(math.hypot(dx, dy) / RING_PX))
            out.append(ring * 32 + int(math.atan2(dy, dx) / math.tau % 1 * SECTORS) % SECTORS * 4 + grain[y // 2][x // 2])
    return bytes(out)


def _mix(a: RGB, b: RGB, k: float) -> RGB:
    return tuple(round(p + (q - p) * k) for p, q in zip(a, b))


def _region(scene: dict, ring: int, sector: int) -> tuple[RGB, float]:
    """Colour and grain contrast of one region before light, fog and sensor noise."""
    get = scene.get
    if sector < get("cover", 0) * SECTORS:
        return KETTLE, 1
    if ring == RINGS - 1:
        return COUNTER, 3
    bed = scene["kind"] == "bed"
    edge = 4 + 1.8 * get("tilt", 0) * math.cos(math.tau * sector / SECTORS) if bed else 2 + 4 * get("level", 0.5)
    inside = min(1.0, max(0.0, edge - ring))
    wall = get("wall", 0.1)
    if bed:
        wet, grain = _mix(GROUNDS, MUD, get("mud", 0)), 12 * (1 - get("mud", 0))
    else:
        wet, grain = _mix(SLURRY, FOAM, get("bubbles", 0)), 5 + 26 * get("bubbles", 0)
        if sector < get("dry", 0) and ring >= 1:
            wet, grain = DRY, 2
    color = _mix(_mix(PAPER, GROUNDS, wall * 0.7), wet, inside)
    grain = grain * inside + (3 + 24 * wall) * (1 - inside)
    if get("crater", 0) and ring < 2:
        color, grain = _mix(color, CRATER, get("crater")), grain * (1 - get("crater"))
    if get("stream") is not None and ring == int(get("stream")) and sector in (2, 3):
        color, grain = WATER, 3
    return color, grain


def render_scene(scene: dict, t_ms: int) -> FramePacket:
    if scene.get("kind") == "bag":
        return _bag(scene, t_ms)
    if scene.get("kind") not in ("brew", "bed"):
        raise ValueError(f"unknown synthetic scene: {scene.get('kind')!r}")
    fog, light, rng = scene.get("steam", 0.0), scene.get("light", 1.0), random.Random(t_ms)
    tables = [bytearray(256) for _ in range(3)]
    for ring in range(RINGS):
        for sector in range(SECTORS):
            color, grain = _region(scene, ring, sector)
            noise = rng.uniform(-3, 3)
            for level in range(4):
                for table, value, haze in zip(tables, color, FOG):
                    value += (level - 1.5) * grain * 0.67
                    value = (value + (haze - value) * fog) * light + noise
                    table[ring * 32 + sector * 4 + level] = min(255, max(0, round(value)))
    regions, px = region_map(), bytearray(SCENE_W * SCENE_H * 3)
    for channel in range(3):
        px[channel::3] = regions.translate(bytes(tables[channel]))
    return packet_from(Raster(SCENE_W, SCENE_H, data=px), t_ms)


def _bag(scene: dict, t_ms: int) -> FramePacket:
    """A printed label with the transcript on it, readable by a real OCR model too."""
    canvas = Raster(SCENE_W, SCENE_H, (92, 74, 56))
    canvas.rect(16, 10, SCENE_W - 32, SCENE_H - 20, (240, 233, 216), 8)
    lines = scene["text"].splitlines()
    for i, line in enumerate(lines[:10]):
        canvas.text(28, 20 + i * 22, line, 16, (52, 40, 30), bold=i == 0)
    if scene.get("blur"):  # out of focus: every pixel takes its neighbourhood's first value
        small = Raster(SCENE_W // 12, SCENE_H // 12)
        small.image(0, 0, small.width, small.height, canvas)
        canvas.image(0, 0, SCENE_W, SCENE_H, small)
    return packet_from(canvas, t_ms, "" if scene.get("blur") else scene["text"])


def packet_from(raster: Raster, t_ms: int, text: str = "") -> FramePacket:
    """Wrap a raster as a frame, with a box-averaged luma thumbnail."""
    green = bytes(raster.px[1::3])
    bw, bh = raster.width // LUMA_W, raster.height // LUMA_H
    luma = bytearray()
    for y in range(LUMA_H):
        rows = [green[(y * bh + k) * raster.width:(y * bh + k + 1) * raster.width] for k in range(0, bh, 5)]
        luma += bytes(sum(sum(row[x * bw:(x + 1) * bw]) for row in rows) // (bw * len(rows)) for x in range(LUMA_W))
    return FramePacket(t_ms, raster.ppm(), "image/x-portable-pixmap", bytes(luma), source="synthetic", text=text)
