import base64
import json
import time
import unittest
from array import array
from unittest import mock

from support import KEY, Peer, http_server, chat, environment, ws_server

from shared_pour_coach.models import Action, FramePacket
from shared_pour_coach.providers import ProviderError, realtime

SECOND = b"\x00\x40" * 16_000  # one second of a constant 0.5


def open_session(peer: Peer) -> dict:
    peer.upgrade()
    peer.send({"type": "session.queued", "position": 0, "estimated_wait_s": 0}, {"type": "session.queue_done"})
    init = peer.receive()
    peer.send({"type": "session.created", "session_id": "s1"})
    return init


def heard(peer: Peer) -> bytes:
    """Serve one unit: acknowledge it and return its samples."""
    unit = peer.receive()["input"]
    peer.send({"type": "response.unit.started", "input_id": unit["input_id"]})
    return base64.b64decode(unit["audio_base64"])


@mock.patch.object(realtime, "UNIT_S", 0.15)
class RealtimeTest(unittest.TestCase):
    def ask(self, script, audio=(SECOND,), picture=None):
        with ws_server(script) as (url, peers):
            answer = realtime.ask(url, KEY, "minicpm-o5-realtime", "提示", iter(audio), picture)
        return answer, peers[0]

    def test_question_with_picture_gets_a_text_reply(self):
        def script(peer):
            open_session(peer)
            heard(peer)
            peer.send({"type": "response.spoken.end", "reason": "listen", "full_text": ""}, {"type": "response.unit.committed"})
            heard(peer)
            peer.send({"type": "response.spoken.delta", "steps": [{"kind": "text", "text": "再等五秒，"}], "audio": None},
                      {"type": "response.spoken.end", "reason": "slot_end"}, {"type": "response.unit.committed"})
            heard(peer)
            peer.send({"type": "response.spoken.delta", "steps": [{"kind": "text", "text": "再注水。"}]},
                      {"type": "response.spoken.end", "reason": "turn_eos", "full_text": "再注水。"}, {"type": "response.unit.committed"})
            while True:
                peer.receive()

        answer, peer = self.ask(script, picture=b"\xff\xd8jpeg")
        self.assertEqual(answer.text, "再等五秒，再注水。")
        self.assertIsNone(answer.action)
        self.assertIn("GET /v1/realtime?model=minicpm-o5-realtime&mode=video HTTP/1.1", peer.request)
        self.assertIn(f"Authorization: Bearer {KEY}", peer.request)
        init, first, second = peer.got[0]["payload"], peer.got[1]["input"], peer.got[2]["input"]
        self.assertEqual((init["protocol_version"], init["fc_duplex"], init["generate_audio"]), ("5", True, False))
        self.assertEqual(init["system"]["segments"], [{"kind": "text", "text": "提示"}])
        self.assertEqual(init["system"]["tools"][0]["function"]["name"], "coach_action")
        samples = array("f", base64.b64decode(first["audio_base64"]))
        self.assertEqual((len(samples), samples[0], first["sample_rate"], first["input_id"]), (16_000, 0.5, 16_000, "unit_000001"))
        self.assertEqual(base64.b64decode(first["video_frames"][0]), b"\xff\xd8jpeg")
        self.assertEqual(set(base64.b64decode(second["audio_base64"])), {0})  # silence keeps the session alive
        self.assertIn({"type": "session.close", "reason": "user_stop"}, peer.got)

    def test_a_command_comes_back_as_an_action(self):
        def script(peer):
            open_session(peer)
            heard(peer)
            heard(peer)
            # The promise arrives first; returning on it would lose the command.
            peer.send({"type": "response.spoken.delta", "steps": [{"kind": "text", "text": "好的"}]},
                      {"type": "response.spoken.end", "reason": "turn_eos", "full_text": "好的"},
                      {"type": "response.tool_call.begin", "tool_call_id": "t"},
                      {"type": "response.tool_call.done", "tool_call_id": "t", "call": {
                          "name": "coach_action", "arguments": json.dumps({"action": "set_water", "value": 240, "said": "改成二百四"})}})
            while True:
                peer.receive()

        answer, peer = self.ask(script)
        self.assertEqual((answer.action, answer.said), (Action("set_water", 240.0), "改成二百四"))
        self.assertIn("mode=audio", peer.request)
        self.assertNotIn("video_frames", peer.got[1]["input"])

    def test_remarks_during_the_question_are_not_the_answer(self):
        def script(peer):
            open_session(peer)
            heard(peer)
            peer.send({"type": "response.spoken.end", "reason": "turn_eos", "full_text": "嗯？"}, {"type": "response.unit.committed"})
            heard(peer)
            heard(peer)
            peer.send({"type": "response.spoken.end", "reason": "turn_eos", "full_text": "液面正常。"}, {"type": "response.unit.committed"})
            while True:
                peer.receive()

        self.assertEqual(self.ask(script, (SECOND, SECOND))[0].text, "液面正常。")

    def test_silence_from_the_server_gives_up_within_a_second(self):
        def script(peer):
            peer.upgrade()
            time.sleep(1.6)

        began = time.monotonic()
        with self.assertRaises(ProviderError):
            self.ask(script)
        self.assertLess(time.monotonic() - began, 3.5)  # includes the mock server's own sleep

        def deaf(peer):
            open_session(peer)
            while True:
                peer.receive()

        with self.assertRaisesRegex(ProviderError, "没有回应"):
            self.ask(deaf)

    def test_a_model_that_never_speaks_is_given_up(self):
        def script(peer):
            open_session(peer)
            while True:
                heard(peer)

        with self.assertRaisesRegex(ProviderError, "没有等到回答"):
            self.ask(script)

    def test_errors_and_refusals(self):
        def failing(peer):
            open_session(peer)
            peer.send({"type": "error", "error": {"code": "x", "message": "坏了"}})
            peer.receive()

        with self.assertRaisesRegex(ProviderError, "坏了"):
            self.ask(failing)
        with self.assertRaises(ProviderError) as caught:
            self.ask(lambda peer: peer.upgrade("429 Too Many Requests"))
        self.assertEqual(caught.exception.status, 429)
        with self.assertRaisesRegex(ProviderError, "连不上"):
            realtime.ask("ws://127.0.0.1:9/v1/realtime", KEY, "m", "p", iter([SECOND]))

    def test_frames_may_arrive_in_pieces(self):
        long = {"type": "x", "text": "液" * 30_000}  # needs the 8-byte length

        def script(peer):
            peer.upgrade()
            text = json.dumps(long, ensure_ascii=False).encode()
            data = Peer.frame(text[:70_000], 1, False) + Peer.frame(b"hi", 9) + Peer.frame(text[70_000:], 0, True)
            peer.sock.sendall(data[:5])
            time.sleep(0.2)
            peer.sock.sendall(data[5:])
            peer.receive()

        with ws_server(script) as (url, peers):
            ws = realtime.WebSocket(url + "?a=1", KEY)
            self.assertIsNone(ws.receive(0.05))  # half a header so far; nothing is lost
            self.assertEqual(ws.receive(2), long)
            ws.close()
        self.assertEqual(peers[0].got[0], {"opcode": 10, "payload": b"hi"})

    def test_full_text_may_be_partial(self):
        for before, full, whole in (("你好，我", "你好，我是教练。", "你好，我是教练。"), ("前半句，后半句", "后半句", "前半句，后半句"),
                                    ("前半句，后", "后半句。", "前半句，后半句。"), ("", "好", "好"), ("好", "", "好")):
            self.assertEqual(realtime._merge(before, full), whole)


@mock.patch.object(realtime, "UNIT_S", 0.15)
class FallbackTest(unittest.TestCase):
    def test_failed_voice_falls_back_to_the_fast_vision_model(self):
        from shared_pour_coach.providers.minicpm_openai import MiniCPMProvider

        with http_server(lambda method, path, headers, body: chat("先停水。") if body else chat("")) as (url, requests):
            with environment(MAP_API_KEY=KEY, SHARED_POUR_MAP_BASE_URL=url):
                provider = MiniCPMProvider()
                frame = FramePacket(0, b"\xff\xd8jpeg", "image/jpeg")
                answer = provider.answer("", frame, {"timer_s": 40}, iter([SECOND]))
        self.assertEqual(answer.text, "没听清。先停水。")
        self.assertEqual(answer.by, "MiniCPM-V-4.7-1B")
        self.assertIn("HTTP 200", answer.fallback)  # the plain HTTP server did not switch protocols
        self.assertEqual([r[3]["model"] for r in requests if r[3]], ["MiniCPM-V-4.7-1B"])


if __name__ == "__main__":
    unittest.main()
