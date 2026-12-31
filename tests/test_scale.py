import tempfile
import time
import unittest
from functools import reduce
from operator import xor
from pathlib import Path

from support import Reply, driver, environment, http_server, status, wait_until

from shared_pour_coach.hal.scale import (COMMAND_UUID, STOP_TIMER, TARE, WEIGHT_UUID, BleScale, ReplayScale, StatusPoller, decode, encode_event,
                                         encode_powder, encode_weight, is_scale_name, load_replay, open_scale, parse_status)

WEIGHT = "030b00f618012b0034bc2b01c2500000000000fc"  # 63.0 s, +135.00 g, +4.50 g/s, 80 %, written out by hand
REAL_START = "030d01000000000000000000000000000000000f"  # captured from the real scale, from shared-pour's own tests


def sealed(text: str) -> str:
    body = bytes.fromhex(text.replace(" ", "")).ljust(19, b"\0")
    return (body + bytes([reduce(xor, body)])).hex()


class CodecTest(unittest.TestCase):
    def test_weight(self):
        frame = decode(WEIGHT)
        self.assertEqual((frame.kind, frame.timer_ms, frame.weight_cg, frame.flow_cgps, frame.battery_pct), ("weight", 63_000, 13_500, 450, 80))
        self.assertEqual(decode(bytes.fromhex(WEIGHT)), frame)
        negative = decode(sealed("03 0b 000000 02 2d 000835 2d 0064 64"))
        self.assertEqual((negative.weight_cg, negative.flow_cgps, negative.battery_pct), (-2101, -100, 100))

    def test_event(self):
        start = decode(REAL_START)
        self.assertEqual((start.kind, start.event, start.timer_ms, start.weight_cg, start.result_centi), ("event", 1, 0, None, None))
        stop = decode(sealed("03 0d 00 0249f0 2b 005dc0 2b 0640"))
        self.assertEqual((stop.event, stop.timer_ms, stop.weight_cg, stop.result_centi), (0, 150_000, 24_000, 1600))

    def test_powder(self):
        self.assertEqual(decode(sealed("03 0f 2b 0005dc")).powder_cg, 1500)
        self.assertIsNone(decode(sealed("03 0f")).powder_cg)

    def test_not_a_frame(self):
        flipped = WEIGHT[:-2] + "00"
        for junk in ("", WEIGHT[:-2], WEIGHT + "00", flipped, "04" + WEIGHT[2:], "zz" * 20, b"\x03" * 19):
            with self.assertRaises(ValueError):
                decode(junk)

    def test_valid_checksum_but_unknown_content_is_kept(self):
        for text in ("03 7f 0102", "03 0b 000000 03 2b 000000 2b 0000 50", "03 0b 000000 01 41 000000 2b 0000 50",
                     "03 0b 000000 01 2b 000000 2b 0000 65", "03 0d 05", "03 0d 01 000000 41 000001", "03 0f 41 000001"):
            frame = decode(sealed(text))
            self.assertEqual((frame.kind, frame.raw), ("unknown", sealed(text)))

    def test_encoders_match_the_decoder(self):
        self.assertEqual(encode_weight(63_000, 13_500, 450), WEIGHT)
        self.assertEqual(encode_event(1, 0), REAL_START)
        self.assertEqual(decode(encode_weight(1, -7, -9, 3)).weight_cg, -7)
        self.assertEqual(decode(encode_powder(1530)).powder_cg, 1530)

    def test_commands_carry_a_valid_checksum(self):
        self.assertEqual((STOP_TIMER.hex(" "), TARE.hex(" ")), ("03 0a 05 00 00 0c", "03 0a 01 00 00 08"))
        for command in (STOP_TIMER, TARE):
            self.assertEqual(reduce(xor, command), 0)

    def test_names(self):
        self.assertEqual([is_scale_name(n) for n in ("BOOKOO_SC_U 123", "bookoo sc u12", "BOOKOO_SC 1", "", None)], [True, True, False, False, False])


class FakeClient:
    """The part of bleak's client that the coach uses."""

    made: list = []

    def __init__(self, device) -> None:
        self.device, self.is_connected, self.written, self.notify = device, False, [], None
        FakeClient.made.append(self)

    async def __aenter__(self):
        self.is_connected = True
        return self

    async def __aexit__(self, *exc) -> None:
        self.is_connected = False

    async def start_notify(self, uuid, callback) -> None:
        self.notify = uuid, callback

    async def write_gatt_char(self, uuid, data, response) -> None:
        if not self.is_connected:
            raise OSError("gone")
        self.written.append((uuid, data, response))


class FakeScanner:
    @staticmethod
    async def find_device_by_filter(wanted, timeout):
        from types import SimpleNamespace as N
        seen = [(N(name="Kettle"), N(local_name="Kettle")), (N(name=None), N(local_name="BOOKOO_SC_U 7"))]
        return next((device for device, adv in seen if wanted(device, adv)), None)


class BluetoothTest(unittest.TestCase):
    def connect(self, **options) -> tuple[BleScale, FakeClient]:
        FakeClient.made.clear()
        with driver("bleak", BleakScanner=FakeScanner, BleakClient=FakeClient):
            source = BleScale(**options)
        source.start(lambda: 1234)
        self.addCleanup(source.close)
        wait_until(lambda: source._link)
        return source, FakeClient.made[0]

    def test_frames_arrive_stamped_and_noise_is_dropped(self):
        source, client = self.connect()
        uuid, notify = client.notify
        self.assertEqual(uuid, WEIGHT_UUID)
        notify(0, bytearray(b"noise"))
        notify(0, bytearray.fromhex(WEIGHT))
        self.assertEqual(source.read(1), (1234, decode(WEIGHT)))
        self.assertIsNone(source.read(0))

    def test_commands_stay_here_in_a_dry_run(self):
        source, client = self.connect()
        self.assertFalse(source.send(STOP_TIMER))
        self.assertEqual(client.written, [])

    def test_commands_go_out_only_when_asked_for(self):
        source, client = self.connect(dry_run=False)
        self.assertTrue(source.send(STOP_TIMER))
        self.assertEqual(client.written, [(COMMAND_UUID, STOP_TIMER, False)])
        with self.assertRaises(ValueError):
            source.send(b"\x03\x0a\x02\0\0\x0b")
        client.is_connected = False
        wait_until(lambda: source.error)
        with self.assertRaisesRegex(RuntimeError, "没有连上|没有送到"):
            source.send(TARE)
        self.assertEqual(len(client.written), 1)

    def test_without_bleak(self):
        with driver("bleak"), self.assertRaisesRegex(RuntimeError, "pip install bleak"):
            BleScale()


class StatusTest(unittest.TestCase):
    def test_what_is_taken_over(self):
        got = parse_status(status(running_brew_id=27, pending_dose={"g": 15.2}))
        self.assertEqual((got.latest.timer_ms, got.latest.weight_cg, got.latest.flow_cgps, got.age_ms), (65_000, 13_900, 430, 500))
        self.assertEqual((got.running_brew_id, got.pending_dose_g, got.brew_total), (27, 15.2, 26))
        self.assertEqual((got.bean.bean_id, got.bean.name, got.bean.freshness), (7, "示例日晒", "黄金赏味峰 · 还能冲 4 杯"))
        self.assertEqual([s.target_g for s in got.bean.recipe.stages], [38, 140, 240])
        self.assertNotIn("某位", repr(got))  # guests' names and notes go no further

    def test_an_old_reading_does_not_count(self):
        got = parse_status(status(now_ms=1_000_000 + 30_001))
        self.assertIsNone(got.latest)
        self.assertEqual(got.age_ms, 30_001)
        self.assertIsNotNone(got.bean)

    def test_odd_values(self):
        for key, value in (("latest", None), ("latest", {"timer_ms": "1", "weight_cg": 1}), ("latest", {"timer_ms": True, "weight_cg": 1, "received_ms": 1_000_000})):
            self.assertIsNone(parse_status(status(**{key: value})).latest)
        for dose in ({"g": 200}, {"g": True}, {"g": "15"}, [], 15):
            self.assertIsNone(parse_status(status(pending_dose=dose)).pending_dose_g)
        for bean in (None, [], {}, {"name": ""}):
            self.assertIsNone(parse_status(status(active_bean=bean)).bean)
        self.assertIsNone(parse_status(status(active_bean={"name": "x", "recipe": {"dose_g": 15, "water_g": 9000}})).bean.recipe)
        self.assertIsNone(parse_status({}).latest)
        with self.assertRaises(ValueError):
            parse_status([])


class PollerTest(unittest.TestCase):
    def test_reads_only_and_hands_each_reading_over_once(self):
        with http_server(lambda *_: Reply(status(pending_dose={"g": 15.2}, running_brew_id=27))) as (url, requests):
            source = StatusPoller(url + "/api/status", interval_s=0.01)
            source.start(lambda: 5)
            wait_until(lambda: len(requests) >= 3)
            source.close()
        self.assertEqual({(r[0], r[1], r[3]) for r in requests}, {("GET", "/api/status", None)})
        self.assertRegex(requests[0][2]["User-Agent"], r"^Python-urllib/")  # nothing about us or the project
        frames = [source.read(0), source.read(0), source.read(0)]
        self.assertEqual([f and (f[0], f[1].kind) for f in frames], [(5, "weight"), (5, "powder"), None])
        self.assertEqual((source.last_brew_id, source.error), (27, ""))

    def test_failure_is_shown_and_survived(self):
        replies = [Reply(b"<html>", 502, "text/html"), Reply(b"not json"), Reply(status())]
        with http_server(lambda *_: replies.pop(0) if len(replies) > 1 else replies[0]) as (url, _):
            source, errors = StatusPoller(url, interval_s=0.01), set()
            source.start()
            wait_until(lambda: errors.add(source.error) or source.status)
            source.close()
        self.assertTrue(any("状态接口不可用" in e for e in errors), errors)
        self.assertEqual(source.error, "")

    def test_it_cannot_write_to_the_scale(self):
        with self.assertRaisesRegex(RuntimeError, "蓝牙直连"):
            StatusPoller().send(STOP_TIMER)

    def test_url_follows_shared_pour_url_and_explicit_overrides(self):
        with environment():
            self.assertEqual(StatusPoller().url, "https://withkeya.com/coffee/api/status")
            self.assertEqual(open_scale("poll").url, "https://withkeya.com/coffee/api/status")
        with environment(SHARED_POUR_URL="   "):
            self.assertEqual(StatusPoller().url, "https://withkeya.com/coffee/api/status")
        with environment(SHARED_POUR_URL="http://127.0.0.1:8080/coffee/"):
            self.assertEqual(StatusPoller().url, "http://127.0.0.1:8080/coffee/api/status")
            self.assertEqual(open_scale("poll").url, "http://127.0.0.1:8080/coffee/api/status")
            self.assertEqual(StatusPoller("http://127.0.0.1:9/custom").url, "http://127.0.0.1:9/custom")
            self.assertEqual(open_scale("poll:http://127.0.0.1:9/custom").url, "http://127.0.0.1:9/custom")

    def test_wait_seconds_scales_backoff_cap_with_interval(self):
        default = StatusPoller(interval_s=1.0)
        self.assertEqual(default.max_backoff_s, 15.0)
        self.assertEqual([default._wait_seconds(f) for f in range(6)], [1.0, 2.0, 4.0, 8.0, 15.0, 15.0])

        ble = StatusPoller(interval_s=60)
        self.assertEqual(ble.max_backoff_s, 300.0)
        self.assertEqual([ble._wait_seconds(f) for f in range(6)], [60.0, 120.0, 240.0, 300.0, 300.0, 300.0])

        capped = StatusPoller(interval_s=60, max_backoff_s=180.0)
        self.assertEqual(capped.max_backoff_s, 180.0)
        self.assertEqual([capped._wait_seconds(f) for f in range(4)], [60.0, 120.0, 180.0, 180.0])

        floored = StatusPoller(interval_s=60, max_backoff_s=15.0)
        self.assertEqual(floored.max_backoff_s, 60.0)
        self.assertEqual([floored._wait_seconds(f) for f in range(4)], [60.0, 60.0, 60.0, 60.0])

    def test_long_interval_backoff_and_recovery_reset(self):
        healthy = parse_status(status())
        outcomes = [healthy, OSError("down"), OSError("down"), OSError("down"), OSError("down"), OSError("down"), healthy]
        waits: list[float] = []
        source = StatusPoller("http://127.0.0.1:9/unused", interval_s=60)

        def fake_fetch():
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        def fake_wait(timeout: float | None = None) -> bool:
            assert timeout is not None
            waits.append(timeout)
            if not outcomes:
                source._stop.set()
            return source._stop.is_set()

        source.fetch = fake_fetch  # type: ignore[method-assign]
        source._stop.wait = fake_wait  # type: ignore[method-assign]
        source._run()

        self.assertEqual(waits, [60.0, 120.0, 240.0, 300.0, 300.0, 300.0, 60.0])
        self.assertEqual(source.error, "")

    def test_close_wakes_long_interval_wait_promptly(self):
        with http_server(lambda *_: Reply(status())) as (url, requests):
            source = StatusPoller(url + "/api/status", interval_s=60)
            source.start()
            wait_until(lambda: len(requests) >= 1 and source.status is not None)
            began = time.monotonic()
            source.close()
            elapsed = time.monotonic() - began
        self.assertLess(elapsed, 2.0)


class ReplaySourceTest(unittest.TestCase):
    def test_file(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / "a.jsonl"
            path.write_text('{"t": 200, "touch": "next"}\n\n{"t": 100, "scale": "%s"}\n' % WEIGHT)
            self.assertEqual([r["t"] for r in load_replay(path)], [100, 200])
            for bad in ("{", "[]", '{"t": "1"}', '{"t": -1}', "{}"):
                path.write_text('{"t": 1}\n' + bad)
                with self.assertRaisesRegex(ValueError, "a.jsonl:2"):
                    load_replay(path)

    def test_pace(self):
        records = [{"t": t, "scale": encode_weight(t, t, 0)} for t in (0, 1000, 2000)] + [{"t": 1500, "scale": "00"}]
        source, began = ReplayScale(records, speed=20), time.monotonic()
        source.start(lambda: round((time.monotonic() - began) * 20_000))
        got = [source.read(1) for _ in range(3)]
        source.close()
        self.assertEqual([f.timer_ms for _, f in got], [0, 1000, 2000])
        for (at, _), wanted in zip(got, (0, 1000, 2000)):
            self.assertGreaterEqual(at, wanted - 20)

    def test_a_stalled_reader_gets_the_newest_readings(self):
        source = ReplayScale([])
        for i in range(700):
            source._put(decode(encode_weight(i, 0, 0)))
        self.assertEqual(source.read(0)[1].timer_ms, 100)

    def test_choice_of_source(self):
        self.assertIsNone(open_scale("none"))
        self.assertEqual(open_scale("poll").url, "https://withkeya.com/coffee/api/status")
        self.assertEqual(open_scale("poll:http://127.0.0.1:1/x").url, "http://127.0.0.1:1/x")
        with driver("bleak", BleakScanner=FakeScanner, BleakClient=FakeClient):
            self.assertEqual((open_scale("ble:AA:BB").address, open_scale("ble").dry_run, open_scale("ble", dry_run=False).dry_run), ("AA:BB", True, False))
        for bad in ("usb", "replay:", ""):
            with self.assertRaisesRegex(ValueError, "不认识的秤"):
                open_scale(bad)


if __name__ == "__main__":
    unittest.main()
