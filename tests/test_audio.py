import io
import tempfile
import threading
import time
import unittest
import wave
from array import array
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from support import commands, driver, environment, wait_until, wav

from shared_pour_coach.hal import audio
from shared_pour_coach.hal.audio import (RATE, ArecordRecorder, HalfDuplex, KeywordSpotter, Microphone, Speaker, WakeDebounce, beeps, open_recorder,
                                         player, unstuff)
from shared_pour_coach.models import Cue
from shared_pour_coach.providers import ProviderError


def sound(seconds: float, level: int) -> bytes:
    n = round(seconds * RATE)
    return array("h", (level if i % 2 else -level for i in range(n))).tobytes()


def quiet(seconds: float) -> bytes:
    return sound(seconds, 20)


class HalfDuplexTest(unittest.TestCase):
    def test_nobody_speaks_while_somebody_listens(self):
        floor, inside, overlaps = HalfDuplex(), [], []

        def use(hold):
            for _ in range(20):
                with hold():
                    inside.append(1)
                    overlaps.append(len(inside))
                    time.sleep(0.0005)
                    inside.pop()

        threads = [threading.Thread(target=use, args=(hold,)) for hold in (floor.speaking, floor.listening, floor.speaking, floor.listening)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10)
        self.assertEqual((len(overlaps), max(overlaps)), (80, 1))

    def test_urgent_goes_first(self):
        floor, order = HalfDuplex(), []

        def speak(name, urgent):
            with floor.speaking(urgent) as got:
                order.append((name, got))

        with floor.listening():
            self.assertEqual(floor.wanted, 0)
            ordinary = threading.Thread(target=speak, args=("stage", False))
            ordinary.start()
            wait_until(lambda: floor.wanted == 1)
            urgent = threading.Thread(target=speak, args=("stop", True))
            urgent.start()
            wait_until(lambda: floor.wanted == 2)
        ordinary.join(5)
        urgent.join(5)
        self.assertEqual(order, [("stop", True), ("stage", True)])

    def test_a_sentence_does_not_wait_for_ever(self):
        floor = HalfDuplex()
        with floor.listening(), floor.speaking(timeout_s=0.01) as got:
            self.assertFalse(got)
        with floor.speaking() as got:
            self.assertTrue(got)


class FakeVoice:
    models = {"tts": "VoxCPM2"}

    def __init__(self, status: int | None = None) -> None:
        self.status, self.asked = status, []

    def speak(self, text, mood=""):
        self.asked.append((mood, text))
        if self.status is not None:
            raise ProviderError("no", self.status)
        return wav()


class SpeakerTest(unittest.TestCase):
    PLAY = 'echo "$@" >> "$LOG"\n'

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder, self.lines = Path(folder.name), []
        self.log = self.folder / "played.txt"
        for patch in (environment(SHARED_POUR_SPEAKER="plughw:0,1", LOG=str(self.log)), mock.patch.object(audio, "TAIL_S", 0.01)):
            patch.start()
            self.addCleanup(patch.stop)

    def speaker(self, provider=None, **scripts) -> Speaker:
        patch = commands(self.folder / "bin", **scripts)
        patch.start()
        self.addCleanup(patch.stop)
        made = Speaker(provider, cache=self.folder / "cache", log=self.lines.append)
        self.addCleanup(made.close)
        return made

    def played(self, count: int = 1) -> list[str]:
        return wait_until(lambda: self.log.exists() and len(lines := self.log.read_text().splitlines()) >= count and lines)

    def cue(self, text="闷蒸，注到 38 克", level="info", spoken=True) -> Cue:
        return Cue(0, "stage", text, level, spoken)

    def test_cached_sentence_plays_at_once(self):
        voice = FakeVoice()
        speaker = self.speaker(voice, aplay=self.PLAY)
        speaker.prewarm([("停，水多了", "stop"), ("停，水多了", "stop"), ("好", "info")])
        wait_until(lambda: len(list(speaker.folder.glob("*.wav"))) == 2)
        self.assertEqual(voice.asked, [("急促有力", "停，水多了"), ("沉稳温和", "好")])
        speaker.say(self.cue("停，水多了", "stop"))
        self.assertEqual(self.played(), [f"-q -D plughw:0,1 {speaker.path('停，水多了', 'stop')}"])
        self.assertEqual(len(voice.asked), 2)

    def test_new_sentence_is_synthesized(self):
        voice = FakeVoice()
        speaker = self.speaker(voice, aplay='cp "$4" "$LOG.wav"\n' + self.PLAY)
        speaker.say(self.cue("再等 5 秒"))
        self.played()
        self.assertEqual(Path(f"{self.log}.wav").read_bytes(), wav())
        self.assertEqual(voice.asked, [("沉稳温和", "再等 5 秒")])

    def test_no_credit_falls_back_to_a_beep_and_stops_asking(self):
        for status in (402, 429, 0):  # 0: a timeout never got a status
            voice = FakeVoice(status)
            speaker = self.speaker(voice, aplay='cp "$4" "$LOG.wav"\n' + self.PLAY)
            speaker.say(self.cue("一", "warn"))
            self.played(1)
            speaker.say(self.cue("二"))
            self.played(2)
            self.assertEqual(len(voice.asked), 1)
            self.assertEqual(Path(f"{self.log}.wav").read_bytes(), beeps(audio.BEEPS["info"]))
            self.log.unlink()
        self.assertTrue(any("语音合成不可用" in line for line in self.lines))

    def test_a_refused_sentence_does_not_silence_the_others(self):
        voice = FakeVoice(400)
        speaker = self.speaker(voice, aplay=self.PLAY)
        for count, text in enumerate(("甲", "甲", "乙"), 1):
            speaker.say(self.cue(text))
            self.played(count)
        self.assertEqual([text for _, text in voice.asked], ["甲", "乙"])

    def test_stop_cuts_in_and_never_waits_for_the_network(self):
        voice = FakeVoice()
        speaker = self.speaker(voice, aplay=self.PLAY + 'exec sleep "$(cat "$LOG.nap" 2>/dev/null || echo 0)"\n')
        Path(f"{self.log}.nap").write_text("20")
        speaker.say(self.cue("一句很长的话"))
        self.played(1)
        Path(f"{self.log}.nap").write_text("0")
        began = time.monotonic()
        speaker.say(self.cue("停，水多了", "stop"))
        self.played(2)
        self.assertLess(time.monotonic() - began, 2)
        self.assertEqual([text for _, text in voice.asked], ["一句很长的话"])
        self.assertFalse(any("播放失败" in line for line in self.lines))  # cutting it short is not a failure

    def test_playback_failure_is_logged(self):
        speaker = self.speaker(aplay="echo device busy >&2\nexit 1\n")
        speaker.say(self.cue())
        wait_until(lambda: any("device busy" in line for line in self.lines))

    def test_mac_voice(self):
        speaker = self.speaker(say='[ "$2" = "?" ] && { echo "Alex en_US # Hi"; echo "Tingting (Enhanced) zh_CN # 你好"; exit; }\n' + self.PLAY)
        speaker.say(self.cue("好"))
        self.assertEqual(self.played(), ["-v Tingting (Enhanced) 好"])

    def test_only_logged(self):
        with commands(self.folder / "bin", aplay=self.PLAY):
            silent = Speaker(FakeVoice(), silent=True, cache=self.folder / "cache", log=self.lines.append)
        silent.prewarm([("好", "info")])
        silent.say(self.cue("好"))
        silent.say(self.cue("快到了", spoken=False))
        silent.chime()
        self.assertEqual(self.lines, ["[说] 好", "[显示] 快到了"])
        self.assertEqual((self.log.exists(), (self.folder / "cache").exists()), (False, False))

    def test_default_device_on_the_board(self):
        with environment(), commands(self.folder / "bin", aplay=""):
            with mock.patch.object(audio, "BOARD", self.folder):
                self.assertEqual(player(), ["aplay", "-q", "-D", "plughw:0,1"])
            self.assertEqual(player(), ["aplay", "-q"])

    def test_beeps_are_a_valid_file(self):
        with wave.open(io.BytesIO(beeps((880, 660)))) as f:
            self.assertEqual((f.getframerate(), f.getnchannels(), f.getsampwidth()), (RATE, 1, 2))
            self.assertGreater(max(array("h", f.readframes(RATE))), 8000)


class SignalTest(unittest.TestCase):
    def test_zero_stuffed_audio_is_repaired(self):
        samples = array("h", [5, 0, -7, 0, 0, 0, 9, 0])
        self.assertEqual(unstuff(samples.tobytes()), array("h", [5, -7, 0, 9]).tobytes())
        for untouched in (array("h", [5, 1, -7, 0]).tobytes(), bytes(8), b""):
            self.assertEqual(unstuff(untouched), untouched)

    def events(self, debounce: WakeDebounce, pcm: bytes) -> list[tuple[str, float]]:
        step, out = 640, []  # 20 ms
        for at in range(0, len(pcm), step):
            if event := debounce.feed(pcm[at:at + step]):
                out.append((event, round((at + step) / 2 / RATE, 2)))
        return out

    def test_speech_has_a_start_and_an_end(self):
        got = self.events(WakeDebounce(), quiet(1) + sound(1.5, 3000) + quiet(0.4) + sound(0.5, 3000) + quiet(1.5))
        self.assertEqual(got, [("start", 1.2), ("end", 4.1)])

    def test_a_knock_is_not_speech(self):
        self.assertEqual(self.events(WakeDebounce(), (quiet(0.5) + sound(0.1, 20_000)) * 5 + quiet(1)), [])

    def test_a_grinder_becomes_the_new_silence(self):
        debounce = WakeDebounce(max_s=2)
        self.assertEqual(self.events(debounce, sound(6, 4000)), [("start", 0.2), ("end", 2.0)])
        self.assertEqual(self.events(debounce, sound(1, 16_000)), [("start", 0.2)])  # louder than the grinder still counts


class ArecordTest(unittest.TestCase):
    def test_command_line_and_repair(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            stuffed = array("h", [v for i in range(4000) for v in (100 + i % 7, 0)]).tobytes()
            (root / "pcm").write_bytes(stuffed)
            with environment(OUT=folder), commands(root / "bin", arecord='echo "$@" > "$OUT/args"\nexec cat "$OUT/pcm"\n'), \
                    mock.patch.object(audio, "BOARD", root), driver("maix"), driver("sounddevice"):
                recorder = open_recorder()
                self.assertIsInstance(recorder, ArecordRecorder)
                recorder.start()
                pcm = recorder.read()
                with self.assertRaises(OSError):  # it ended by itself: say so instead of listening to nothing
                    for _ in range(20):
                        recorder.read()
                recorder.stop()
                recorder.stop()
            self.assertEqual((root / "args").read_text().split(), "-q -D plughw:0,0 -r 16000 -c 1 -f S16_LE -t raw".split())
            self.assertEqual((len(pcm), array("h", pcm)[:3].tolist()), (ArecordRecorder.CHUNK // 2, [100, 101, 102]))

    def test_board_microphone_comes_first(self):
        made = []

        class Recorder:
            def __init__(self, **options) -> None:
                made.append(options)

            def reset(self, start) -> None:
                made.append(start)

            def record(self, ms):
                return b"\1\0" * 320 if ms == 20 else None

        api = SimpleNamespace(Recorder=Recorder, Format=SimpleNamespace(FMT_S16_LE=7))
        with environment(), driver("maix", audio=api):
            recorder = open_recorder()
        recorder.start()
        self.assertEqual(made, [{"sample_rate": 16_000, "channel": 1, "format": 7, "block": False}, True])
        self.assertEqual(recorder.read(), b"\1\0" * 320)

    def test_none_at_all(self):
        with tempfile.TemporaryDirectory() as folder, environment(), commands(Path(folder)), driver("maix"), driver("sounddevice"):
            with self.assertRaisesRegex(RuntimeError, "没有能用的麦克风"):
                open_recorder()


class Tape:
    """A recorder that plays back prepared sound, then silence."""

    def __init__(self, room: dict, *parts: bytes) -> None:
        self.room, self.parts, self.data = room, list(parts), b""

    def start(self) -> None:
        self.room["recording"] = True
        self.data = self.parts.pop(0) if self.parts else b""

    def read(self) -> bytes:
        assert not self.room.get("playing"), "recorded our own voice"
        time.sleep(0.0002)
        chunk, self.data = self.data[:640], self.data[640:]
        return chunk or quiet(0.02)

    def stop(self) -> None:
        self.room["recording"] = False


class MicrophoneTest(unittest.TestCase):
    def setUp(self):
        self.room, self.floor = {}, HalfDuplex()

    def microphone(self, tape: Tape, **options) -> Microphone:
        def chime():
            assert not self.room.get("recording"), "chimed into the microphone"
            self.room["chimes"] = self.room.get("chimes", 0) + 1

        made = Microphone(tape, self.floor, chime=chime, **options)
        self.addCleanup(made.close)
        return made

    def test_a_tap_records_one_question(self):
        spoken = sound(1, 3000)
        mic = self.microphone(Tape(self.room, quiet(1) + spoken + quiet(2)))
        time.sleep(0.01)
        self.assertIsNone(mic.take())  # nothing is recorded unasked
        mic.listen()
        question = b"".join(wait_until(mic.take))
        self.assertIn(spoken, question)
        self.assertTrue(1.4 <= len(question) / 2 / RATE <= 2.2, len(question) / 2 / RATE)  # with a little silence around it
        wait_until(lambda: not mic.active)
        self.assertEqual((self.room["chimes"], self.room["recording"], mic.error), (1, False, ""))

    def test_nobody_says_anything(self):
        mic = self.microphone(Tape(self.room))
        mic.listen()
        wait_until(lambda: self.room.get("recording"))
        wait_until(lambda: not mic.active and not self.room["recording"])
        self.assertIsNone(mic.take())

    def test_our_own_voice_waits_for_the_question_unless_it_is_urgent(self):
        for urgent in (False, True):
            tape = Tape(self.room, sound(3, 3000))
            mic = self.microphone(tape)
            mic.listen()
            chunks = wait_until(mic.take)
            next(chunks)
            with self.floor.speaking(urgent, 5) as got:
                self.assertTrue(got)
                self.room["playing"] = True
                left = len(tape.data) / 2 / RATE
                time.sleep(0.01)
                self.room["playing"] = False
            b"".join(chunks)  # the stream ends either way
            self.assertEqual(left > 0.5, urgent, left)
            mic.close()

    def test_wake_word(self):
        heard = []
        spotter = SimpleNamespace(heard=lambda pcm: heard.append(len(pcm)) or len(heard) == 2)
        mic = self.microphone(Tape(self.room, sound(0.5, 3000), sound(0.5, 3000), sound(1.0, 5000)), spotter=spotter)
        question = b"".join(wait_until(mic.take))
        self.assertIn(sound(1.0, 5000), question)
        self.assertEqual((len(heard) >= 2, self.room["chimes"]), (True, 1))

    def test_a_driver_error_is_shown_and_survived(self):
        tape = Tape(self.room, b"", sound(1, 3000))
        tape.read = mock.Mock(side_effect=OSError)
        mic = self.microphone(tape)
        mic.listen()
        self.assertEqual(wait_until(lambda: mic.error), "麦克风错误: OSError")
        del tape.read
        with mock.patch.object(mic._stop, "wait"):
            mic.listen()
            wait_until(mic.take)


class KeywordSpotterTest(unittest.TestCase):
    def test_against_the_documented_interface(self):
        calls = []

        class Speech:
            def __init__(self, model) -> None:
                calls.append(("model", model))

            def init(self, device, path) -> None:
                self.path = path
                calls.append(("init", device))

            def device(self, device, path) -> None:
                self.path = path
                calls.append(("device", device))

            def kws(self, words, gates, callback, similar) -> None:
                calls.append(("kws", words, gates))
                self.callback, self.left = callback, 0

            def run(self, frames) -> int:
                with wave.open(self.path) as f:
                    level = max(array("h", f.readframes(f.getnframes())))
                self.left = 2 if self.left == 0 else self.left - 1
                self.callback([0.9 if level > 1000 else 0.01], 1)
                return self.left

        nn = SimpleNamespace(Speech=Speech, SpeechDevice=SimpleNamespace(DEVICE_WAV=2))
        with tempfile.NamedTemporaryFile() as model, mock.patch.object(KeywordSpotter, "MODEL", Path(model.name)), driver("maix", nn=nn):
            spotter = KeywordSpotter()
            self.assertEqual((spotter.heard(sound(0.5, 3000)), spotter.heard(quiet(0.5))), (True, False))
        self.assertEqual([c[0] for c in calls], ["model", "init", "kws", "device"])
        self.assertEqual(calls[2][1:], (["jiao4 lian4"], [0.1]))

    def test_without_the_model(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(KeywordSpotter, "MODEL", Path(folder) / "none.mud"):
            with self.assertRaisesRegex(RuntimeError, "唤醒词模型"):
                KeywordSpotter()


if __name__ == "__main__":
    unittest.main()
