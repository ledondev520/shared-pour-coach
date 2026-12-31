"""Speaker and microphone. They sit in one small case, so they strictly take turns (`HalfDuplex`).

Speaker      cached VoxCPM2 WAVs first, then live synthesis, then macOS `say`, then beeps.
Microphone   records only after a tap or the wake word, and hands the question on while it is being spoken.
"""
from __future__ import annotations

import hashlib
import io
import math
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import wave
from array import array
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path

from ..models import Cue
from ..providers import Provider, ProviderError

RATE = 16_000
TAIL_S = 0.3  # room echo after the last sample
STALE_S = 4.0  # a cue that waited longer than this describes a moment that is over; the screen showed it
CACHE_MAX = 300
RETRY_S = 60.0
MOODS = {"info": "沉稳温和", "warn": "温和提醒", "stop": "急促有力"}
BEEPS = {"info": (880,), "warn": (740, 740), "stop": (988, 988, 988), "listen": (660, 990)}
BOARD = Path("/maixapp")


class HalfDuplex:
    """Whoever holds it has the air: one voice at a time, ours or the brewer's. Urgent sentences go first."""

    def __init__(self) -> None:
        self._turn = threading.Condition()
        self._held = False
        self._waiting = [0, 0]  # sentences waiting: ordinary, urgent

    @property
    def wanted(self) -> int:
        """0 nobody waits to speak, 1 somebody does, 2 it is urgent. The microphone gives way by this."""
        return 2 if self._waiting[1] else 1 if self._waiting[0] else 0

    @contextmanager
    def speaking(self, urgent: bool = False, timeout_s: float = STALE_S) -> Iterator[bool]:
        """Yields False when the air did not get free in time."""
        with self._turn:
            self._waiting[urgent] += 1
            got = self._turn.wait_for(lambda: not self._held and (urgent or not self._waiting[1]), max(0.0, timeout_s))
            self._waiting[urgent] -= 1
            if got:
                self._held = True
            else:
                self._turn.notify_all()
        try:
            yield got
        finally:
            if got:
                self._release()

    @contextmanager
    def listening(self) -> Iterator[None]:
        with self._turn:
            self._turn.wait_for(lambda: not self._held and not self.wanted)
            self._held = True
        try:
            yield
        finally:
            self._release()

    def _release(self) -> None:
        with self._turn:
            self._held = False
            self._turn.notify_all()


# --- speaker -----------------------------------------------------------------------------------

def beeps(tones: tuple[int, ...]) -> bytes:
    """A few short sine tones as a WAV, faded in and out so that they do not click."""
    samples = array("h")
    for hz in tones:
        for i in range(RATE // 8):
            samples.append(round(9000 * min(1, i / 160, (RATE // 8 - i) / 160) * math.sin(math.tau * hz * i / RATE)))
        samples.extend([0] * (RATE // 14))
    out = io.BytesIO()
    with wave.open(out, "wb") as f:
        f.setnchannels(1)
        f.setsampwidth(2)
        f.setframerate(RATE)
        f.writeframes(samples.tobytes())
    return out.getvalue()


def player() -> list[str] | None:
    """The command that plays a WAV file here, without the file name."""
    device = os.environ.get("SHARED_POUR_SPEAKER") or ("plughw:0,1" if BOARD.is_dir() else "")
    if shutil.which("aplay"):
        return ["aplay", "-q", *(["-D", device] if device else [])]
    return ["afplay"] if shutil.which("afplay") else None


def say_command() -> list[str] | None:
    """macOS `say` with a Chinese voice; on an English system the default voice skips Chinese text."""
    if not shutil.which("say"):
        return None
    voices = subprocess.run(["say", "-v", "?"], capture_output=True, text=True, timeout=5).stdout
    chinese = re.search(r"^(.+?)\s+zh_CN\b", voices, re.M)
    return ["say", *(["-v", chinese[1]] if chinese else [])]


class Speaker:
    """Says cues without ever holding up the caller. With no way to make a sound it only logs them."""

    def __init__(self, provider: Provider | None = None, floor: HalfDuplex | None = None, *, silent: bool = False,
                 cache: Path | None = None, log: Callable[[str], None] = print) -> None:
        self.floor, self._log = floor or HalfDuplex(), log
        self._provider = provider if provider and provider.models.get("tts") else None
        self._player, self._say = (None, None) if silent else (player(), say_command())
        self.folder = cache or Path(os.environ.get("SHARED_POUR_CACHE") or Path.home() / ".cache/shared-pour-coach")
        self._refused: set[str] = set()  # sentences the service will not say
        self._mute_until = 0.0  # synthesis is failing; do not wait for it again before this
        self._process: subprocess.Popen | None = None
        self._stop = threading.Event()

    # --- cache

    def path(self, text: str, level: str = "info") -> Path:
        """Where the sentence is kept. After changing the voice, delete the folder."""
        return self.folder / (hashlib.sha256(f"{MOODS[level]}|{text}".encode()).hexdigest()[:32] + ".wav")

    def _write(self, path: Path, data: bytes) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path.parent, suffix=".part", delete=False) as part:
            part.write(data)
        os.replace(part.name, path)  # a power cut never leaves half a sentence behind
        return path

    def _synthesize(self, text: str, level: str) -> bytes | None:
        if self._provider is None or text in self._refused or time.monotonic() < self._mute_until:
            return None
        try:
            return self._provider.speak(text, MOODS[level])
        except ProviderError as e:
            if e.status == 400:  # content policy; the next sentence may be fine
                self._refused.add(text)
            else:
                self._mute_until = time.monotonic() + RETRY_S
            self._log(f"[语音合成不可用] {e}")
        return None

    def fetch(self, text: str, level: str = "info") -> bool:
        """Whether the sentence is in the cache, after asking for it if it was not."""
        path = self.path(text, level)
        if not path.exists() and (sound := self._synthesize(text, level)):
            self._write(path, sound)
        return path.exists()

    def prewarm(self, lines: list[tuple[str, str]]) -> None:
        """Fetch fixed (text, level) sentences in the background, so that they play without delay in a brew."""
        def work() -> None:
            for text, level in lines:
                if self._stop.is_set() or time.monotonic() < self._mute_until:
                    return
                self.fetch(text, level)
            files = sorted(self.folder.glob("*.wav"), key=lambda p: p.stat().st_mtime, reverse=True)
            for old in files[CACHE_MAX:]:
                old.unlink(missing_ok=True)

        if self._player and self._provider:
            threading.Thread(target=work, name="prewarm", daemon=True).start()

    # --- speaking

    def say(self, cue: Cue) -> None:
        self._log(f"[{'说' if cue.spoken else '显示'}] {cue.text}")
        if not cue.spoken or not (self._player or self._say):
            return
        if cue.level == "stop" and (playing := self._process):
            playing.terminate()
        threading.Thread(target=self._speak, args=(cue, time.monotonic()), name="speaker", daemon=True).start()

    def _speak(self, cue: Cue, since: float) -> None:
        urgent, path = cue.level == "stop", self.path(cue.text, cue.level)
        sound = None if path.exists() or urgent else self._synthesize(cue.text, cue.level)  # "stop" has no time for that
        with self.floor.speaking(urgent, STALE_S - (time.monotonic() - since)) as free:
            if not free or self._stop.is_set():
                return
            if self._player and path.exists():
                self._run([*self._player, str(path)])
            elif self._player and sound:
                self._play(sound)
            elif self._say:
                self._run([*self._say, cue.text])
            else:
                self._play(beeps(BEEPS[cue.level]))
            if self.floor.wanted < 2:
                time.sleep(TAIL_S)

    def chime(self) -> None:
        """"I am listening". The caller holds the air already."""
        if self._player:
            self._play(beeps(BEEPS["listen"]))
            time.sleep(TAIL_S)

    def _play(self, sound: bytes) -> None:
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            f.write(sound)
            f.flush()
            self._run([*self._player, f.name])

    def _run(self, command: list[str]) -> None:
        try:
            process = subprocess.Popen(command, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True)
        except OSError as e:
            self._log(f"[播放失败] {e}")
            return
        self._process = process
        try:
            _, problem = process.communicate(timeout=20)
            if process.returncode > 0:  # negative: we cut it short ourselves
                self._log(f"[播放失败] {problem.strip()[:120]}")
        except subprocess.TimeoutExpired:
            process.kill()
            process.communicate()
        finally:
            self._process = None

    def close(self) -> None:
        self._stop.set()
        if playing := self._process:
            playing.terminate()


# --- microphone --------------------------------------------------------------------------------

def unstuff(pcm: bytes) -> bytes:
    """Undo what `arecord -c 1` does on this board: it puts a zero after every sample, doubling the length."""
    samples = array("h", pcm)
    return samples[::2].tobytes() if not any(samples[1::2]) and any(samples[::2]) else pcm


class WakeDebounce:
    """Decides from loudness alone when somebody starts and stops speaking. A knock is too short to count.

    Time is counted in samples, so a slow machine cannot stretch it.
    """

    def __init__(self, max_s: float = 8.0, end_s: float = 0.7, noise: float = 100.0) -> None:
        self._start, self._end, self._max = (round(s * RATE) for s in (0.2, end_s, max_s))
        self.noise = noise
        self._loud = self._quiet = self._spoken = 0
        self.speaking = False

    def feed(self, pcm: bytes) -> str:
        """"start" and "end" once each, "" otherwise."""
        samples = array("h", pcm)
        some = samples[::4]
        level = math.sqrt(sum(v * v for v in some) / len(some))
        loud = level > max(300.0, 3 * self.noise)
        if not self.speaking:
            if not loud:  # a voice must not raise its own threshold
                self.noise += (level - self.noise) * 0.1
            self._loud = self._loud + len(samples) if loud else 0
            if self._loud < self._start:
                return ""
            self.speaking, self._quiet, self._spoken = True, 0, self._loud
            return "start"
        self._spoken += len(samples)
        self._quiet = 0 if loud else self._quiet + len(samples)
        if self._spoken >= self._max:
            self.noise = level  # nobody talks that long without a pause: it is the grinder
        elif self._quiet < self._end:
            return ""
        self.speaking, self._loud = False, 0
        return "end"


class MaixRecorder:
    """The board's microphones. The driver buffers only 80 ms, so somebody must read at least every 40 ms."""

    def __init__(self) -> None:
        from maix import audio

        self._recorder = audio.Recorder(sample_rate=RATE, channel=1, format=audio.Format.FMT_S16_LE, block=False)

    def start(self) -> None:
        self._recorder.reset(True)  # drops what was captured while nobody listened

    def read(self) -> bytes:
        pcm = self._recorder.record(20)
        if not pcm:
            time.sleep(0.008)
        return bytes(pcm or b"")

    def stop(self) -> None:
        pass  # the driver has no real stop


class ArecordRecorder:
    """ALSA's own recorder, for Linux without MaixPy or with a microphone named by SHARED_POUR_MIC."""

    CHUNK = 2560  # 80 ms, or 40 ms when every second sample is a zero

    def __init__(self, device: str) -> None:
        self._command = ["arecord", "-q", "-D", device, "-r", str(RATE), "-c", "1", "-f", "S16_LE", "-t", "raw"]
        self._process: subprocess.Popen | None = None

    def start(self) -> None:
        self._process = subprocess.Popen(self._command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)

    def read(self) -> bytes:
        pcm = self._process.stdout.read(self.CHUNK)
        if len(pcm) < self.CHUNK:
            raise OSError("arecord 停止了")
        return unstuff(pcm)

    def stop(self) -> None:
        if self._process:
            self._process.kill()
            self._process.communicate()
            self._process = None


class SoundDeviceRecorder:
    """macOS and everything else, through PortAudio."""

    def __init__(self) -> None:
        import sounddevice

        self._stream = sounddevice.RawInputStream(samplerate=RATE, channels=1, dtype="int16")

    def start(self) -> None:
        self._stream.start()

    def read(self) -> bytes:
        return bytes(self._stream.read(RATE // 25)[0])

    def stop(self) -> None:
        self._stream.stop()


def open_recorder():
    device = os.environ.get("SHARED_POUR_MIC")
    if not device:
        try:
            return MaixRecorder()
        except ImportError:
            pass
        try:
            return SoundDeviceRecorder()
        except (ImportError, OSError):  # OSError: the PortAudio library is missing
            pass
    if shutil.which("arecord"):
        return ArecordRecorder(device or ("plughw:0,0" if BOARD.is_dir() else "default"))
    raise RuntimeError("没有能用的麦克风：需要 MaixPy、arecord 或 pip install sounddevice")


class KeywordSpotter:
    """The wake word, offline, with the model MaixPy ships.

    shortcut: written from MaixPy's documentation for the first MaixCAM and not yet run on a PineaCAM; if the
    word is missed too often there, tune THRESHOLD, or use the touch trigger.
    """

    MODEL = Path("/root/models/am_3332_192_int8.mud")
    WORD = "jiao4 lian4"  # 教练
    THRESHOLD = 0.1

    def __init__(self) -> None:
        try:
            present = self.MODEL.exists()
        except OSError:
            present = False
        if not present:
            raise RuntimeError(f"没有唤醒词模型 {self.MODEL}")
        from maix import nn

        self._device, self._speech, self._best = nn.SpeechDevice.DEVICE_WAV, nn.Speech(str(self.MODEL)), 0.0
        self._ready = False

    def _on_score(self, scores, _count: int) -> None:
        self._best = max(self._best, scores[0])

    def heard(self, pcm: bytes) -> bool:
        with tempfile.NamedTemporaryFile(suffix=".wav") as f:
            with wave.open(f, "wb") as out:
                out.setnchannels(1)
                out.setsampwidth(2)
                out.setframerate(RATE)
                out.writeframes(pcm)
            f.flush()
            self._best = 0.0
            if self._ready:
                self._speech.device(self._device, f.name)
            else:
                self._speech.init(self._device, f.name)
                self._speech.kws([self.WORD], [self.THRESHOLD], self._on_score, True)
                self._ready = True
            while self._speech.run(1) >= 1:
                pass
        return self._best >= self.THRESHOLD


class Microphone:
    """One thread that records a question after a tap (`listen`), or after the wake word when it has a spotter."""

    PATIENCE_S = 5.0  # after the chime, for the first word
    PREROLL_S = 0.4  # the debounce needs time to be sure, and the first syllable must not be lost meanwhile

    def __init__(self, recorder, floor: HalfDuplex, *, chime: Callable[[], None] = lambda: None, spotter=None) -> None:
        self._recorder, self._floor, self._chime, self._spotter = recorder, floor, chime, spotter
        self._asked, self._stop = threading.Event(), threading.Event()
        self._questions: queue.SimpleQueue[Iterator[bytes]] = queue.SimpleQueue()
        self._noise = 100.0
        self.active = False  # shown on the HUD: speak now
        self.error = ""
        self._thread = threading.Thread(target=self._run, name="microphone", daemon=True)
        self._thread.start()

    def listen(self) -> None:
        self._asked.set()

    def take(self) -> Iterator[bytes] | None:
        """A question that has just begun. Its chunks go on arriving until the last word."""
        try:
            return self._questions.get_nowait()
        except queue.Empty:
            return None

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                if self._asked.is_set():
                    self._asked.clear()
                    self._question()
                elif self._spotter is None:
                    self._asked.wait(0.2)
                elif (said := self._utterance()) and self._spotter.heard(said):
                    self._asked.set()
                self.error = ""
            except Exception as e:  # a driver error; the coach still works by touch and by scale
                self.error = f"麦克风错误: {type(e).__name__}"
                self._stop.wait(1.0)

    def _speech(self, debounce: WakeDebounce, patience_s: float | None = None) -> Iterator[bytes]:
        """One utterance with its first syllable, until its end or until our own voice needs the air."""
        before: deque[bytes] = deque()
        waited = 0
        self._recorder.start()
        try:
            # Whoever speaks may finish the sentence, unless the cue that waits is a "stop".
            while not self._stop.is_set() and self._floor.wanted <= (1 if debounce.speaking else 0):
                if self._asked.is_set() and patience_s is None:
                    return  # a tap needs no wake word
                pcm = self._recorder.read()
                if not pcm:
                    continue
                event = debounce.feed(pcm)
                before.append(pcm)
                if event or debounce.speaking:
                    yield b"".join(before)
                    before.clear()
                if event == "end":
                    return
                while sum(map(len, before)) > 2 * RATE * self.PREROLL_S:
                    before.popleft()
                waited += len(pcm) // 2
                if patience_s is not None and not debounce.speaking and waited > patience_s * RATE:
                    return
        finally:
            self._noise = debounce.noise
            self._recorder.stop()

    def _question(self) -> None:
        with self._floor.listening():
            self._chime()
            self.active, words = True, None
            try:
                for pcm in self._speech(WakeDebounce(noise=self._noise), self.PATIENCE_S):
                    if words is None:
                        words = queue.SimpleQueue()
                        self._questions.put(iter(words.get, None))
                    words.put(pcm)
            finally:
                self.active = False
                if words is not None:
                    words.put(None)

    def _utterance(self) -> bytes:
        """Something short that may be the wake word."""
        with self._floor.listening():
            return b"".join(self._speech(WakeDebounce(3.0, 0.4, self._noise)))

    def close(self) -> None:
        self._stop.set()
        self._asked.set()
        self._thread.join(timeout=3)
