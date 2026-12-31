import base64
import io
import json
import unittest
import wave
from unittest import mock

from support import KEY, Reply, chat, environment, http_server, sse, wav

from shared_pour_coach.hal.camera import render_scene
from shared_pour_coach.models import Action, FramePacket
from shared_pour_coach.providers import ProviderError, get_provider, minicpm_openai, parse
from shared_pour_coach.providers.minicpm_openai import MiniCPMProvider, repair_wav, speech_from
from shared_pour_coach.providers.offline import OfflineProvider, number

JPEG = FramePacket(0, b"\xff\xd8jpeg", "image/jpeg")
CARD = {"name": "古吉", "origin": "埃塞", "process": "natural", "roast_date": "2026.12.18", "notes": "蓝莓", "confidence": 0.9}


def provider_at(url: str, **extra: str) -> MiniCPMProvider:
    with environment(MAP_API_KEY=KEY, SHARED_POUR_MAP_BASE_URL=url, **extra):
        return MiniCPMProvider()


class SpeechStreamTest(unittest.TestCase):
    """MAP sends VoxCPM2 speech as server-sent events, never as one file."""

    def lines(self, body: bytes):
        return io.BytesIO(body)

    def test_deltas_are_joined_in_order(self):
        audio = bytes(range(256)) * 5
        for field in ("audio", "delta"):
            self.assertEqual(speech_from(self.lines(sse(audio, 77, field=field))), audio)

    def test_openai_style_ending_and_comments(self):
        body = b": ping\n\n" + sse(b"abcdef", 4, done=False) + b"data: [DONE]\n\n"
        self.assertEqual(speech_from(self.lines(body)), b"abcdef")

    def test_a_stream_that_was_cut_off_is_refused(self):
        with self.assertRaisesRegex(ProviderError, "断了"):
            speech_from(self.lines(sse(b"abcdef", 4, done=False)))

    def test_bad_events(self):
        for line, message in ((b'data: {"type":"error","error":{"message":"busy"}}', "busy"), (b"data: {oops", "格式"), (b"data: []", "格式"),
                              (b'data: {"type":"speech.audio.delta"}', "格式"), (b'data: {"type":"speech.audio.delta","audio":"***"}', "格式")):
            with self.assertRaisesRegex(ProviderError, message):
                speech_from([line])

    def test_streamed_wav_header_is_repaired(self):
        pcm = b"\1\0" * 4800
        broken = wav(pcm, streamed=True)
        self.assertEqual(broken[40:44], b"\xff" * 4)
        with wave.open(io.BytesIO(repair_wav(broken))) as f:
            self.assertEqual((f.getframerate(), f.getnframes(), f.readframes(9999)), (48_000, 4800, pcm))
        with_list = broken[:36] + b"LIST" + (5).to_bytes(4, "little") + b"INFO1\0" + broken[36:]  # an odd length is followed by a zero
        with wave.open(io.BytesIO(repair_wav(with_list))) as f:
            self.assertEqual(f.getnframes(), 4800)
        for junk in (b"", b"<html>", b"RIFF\0\0\0\0WAVE", wav(b"")):
            with self.assertRaises(ProviderError):
                repair_wav(junk)


class MapAdapterTest(unittest.TestCase):
    def test_key_and_address_come_from_the_environment(self):
        with environment(), self.assertRaisesRegex(ProviderError, "MAP_API_KEY"):
            MiniCPMProvider()
        with environment(MAP_API_KEY=KEY):
            provider = MiniCPMProvider()
        self.assertEqual(provider.base_url, "https://api.modelbest.cn/v1")
        self.assertEqual(provider.models, {
            "ocr": "MiniCPM-OCR-1.0", "ocr_assist": "MiniCPM-V-4.7-1B", "vision": "MiniCPM-V-4.7-1B", "bed": "MiniCPM-V-4.7-35B-A3B",
            "omni": "minicpm-o5-realtime", "router": "MiniCPM5-2B", "tts": "VoxCPM2"})
        with environment(MAP_API_KEY=KEY, SHARED_POUR_MAP_BASE_URL="http://10.0.0.2:8000/v1/", SHARED_POUR_MODEL_ROUTER="MiniCPM5-15B-A2.5B"):
            provider = MiniCPMProvider()
        self.assertEqual((provider.base_url, provider.models["router"]), ("http://10.0.0.2:8000/v1", "MiniCPM5-15B-A2.5B"))

    def test_each_role_uses_its_own_model(self):
        replies = {"MiniCPM-OCR-1.0": json.dumps(CARD), "MiniCPM-V-4.7-35B-A3B": '{"flatness":"crater","wall":"high","fines":"some","grind":"same","confidence":0.8}',
                   "MiniCPM5-2B": '```json\n{"action":"set_water","value":240}\n```',
                   "MiniCPM-V-4.7-1B": '<think>{"pour":"center"}</think>{"view":"clear","pour":"wall","slurry":"huge","confidence":90}'}
        with http_server(lambda m, p, h, body: chat(replies[body["model"]])) as (url, requests):
            provider = provider_at(url)
            card = provider.scan_bean(JPEG)
            seen = provider.observe(JPEG, {"timer_s": 40, "weight_g": 77, "flow_gps": 9.9})
            bed = provider.review_bed(JPEG, {"weight_g": 240, "timer_s": 150, "total_s": 150})
            action = provider.route("总水量改成二百四", {"phase": "BREWING"})
        self.assertEqual((card.name, card.process, card.roast_date, card.by), ("古吉", "日晒", "2026-12-18", ""))
        self.assertEqual((seen.pour, seen.slurry, seen.confidence), ("wall", "ok", 0.9))  # an unknown word becomes the neutral one
        self.assertEqual((bed.flatness, bed.wall), ("crater", "high"))
        self.assertEqual(action, Action("set_water", 240.0))
        self.assertEqual([r[3]["model"] for r in requests], ["MiniCPM-OCR-1.0", "MiniCPM-V-4.7-1B", "MiniCPM-V-4.7-35B-A3B", "MiniCPM5-2B"])
        method, path, headers, body = requests[1]
        self.assertEqual((method, path, headers["Authorization"]), ("POST", "/v1/chat/completions", f"Bearer {KEY}"))
        picture, moment = body["messages"][1]["content"]
        self.assertEqual(picture["image_url"]["url"], "data:image/jpeg;base64," + base64.b64encode(JPEG.data).decode())
        self.assertNotIn("9.9", moment["text"])  # the picture must stay independent evidence
        self.assertNotIn("77", moment["text"])

    def test_synthetic_frames_travel_as_png(self):
        with http_server(lambda *_: chat('{"confidence":0.7}')) as (url, requests):
            provider_at(url).observe(render_scene({"kind": "brew"}, 0), {})
        self.assertTrue(requests[0][3]["messages"][1]["content"][0]["image_url"]["url"].startswith("data:image/png;base64,iVBOR"))

    def test_unsure_label_gets_a_second_reading(self):
        def answer(method, path, headers, body):
            sure = body["model"] == "MiniCPM-V-4.7-1B"
            return chat(json.dumps(CARD | {"confidence": 0.9 if sure else 0.3}))

        with http_server(answer) as (url, requests):
            card = provider_at(url).scan_bean(JPEG)
            self.assertEqual((card.confidence, card.by, len(requests)), (0.9, "MiniCPM-V-4.7-1B", 2))
            alone = provider_at(url, SHARED_POUR_MODEL_OCR_ASSIST="none").scan_bean(JPEG)
            self.assertEqual((alone.confidence, alone.by, len(requests)), (0.3, "", 3))

    def test_out_of_credit_pauses_the_model(self):
        for status in (402, 429):
            with http_server(lambda *_: Reply({"error": "no"}, status)) as (url, requests):
                provider = provider_at(url)
                for _ in range(3):
                    with self.assertRaises(ProviderError) as caught:
                        provider.speak("好")
                    self.assertIn(caught.exception.status, (402, 429))
                self.assertEqual(len(requests), 1)  # the other two never left the board
                with self.assertRaises(ProviderError):
                    provider.route("好", {})  # another model has its own limit
                self.assertEqual(len(requests), 2)
                with mock.patch.object(minicpm_openai.time, "monotonic", return_value=minicpm_openai.time.monotonic() + 31):
                    with self.assertRaises(ProviderError):
                        provider.speak("好")
                self.assertEqual(len(requests), 3)

    def test_speech(self):
        streamed = wav(b"\1\0" * 4800, streamed=True)
        with http_server(lambda *_: Reply(sse(streamed, 1000), kind="text/event-stream; charset=utf-8")) as (url, requests):
            sound = provider_at(url).speak("停，水多了", "沉稳温和")
        with wave.open(io.BytesIO(sound)) as f:
            self.assertEqual(f.getnframes(), 4800)
        self.assertEqual(requests[0][1], "/v1/audio/speech")
        self.assertEqual((requests[0][3]["model"], requests[0][3]["input"]), ("VoxCPM2", "(沉稳温和)停，水多了"))
        with http_server(lambda *_: Reply(wav(), kind="audio/wav")) as (url, _):  # a vLLM server answers with a plain file
            self.assertEqual(provider_at(url).speak("好"), wav())

    def test_errors_never_carry_the_key(self):
        with http_server(lambda m, p, h, b: Reply({"detail": "bad " + h["Authorization"]}, 401)) as (url, _):
            with self.assertRaises(ProviderError) as caught:
                provider_at(url).route("好", {})
        self.assertNotIn(KEY, str(caught.exception))
        self.assertIn("401", str(caught.exception))
        for broken in ("line\nbreak", "two words", "你的个人Key"):  # http.client would complain and quote all of it
            with environment(MAP_API_KEY=broken), self.assertRaisesRegex(ProviderError, "MAP_API_KEY") as caught:
                MiniCPMProvider()
            self.assertNotIn(broken, str(caught.exception))

    def test_redirects_are_not_followed(self):
        with http_server(lambda *_: Reply({}, 200)) as (elsewhere, stolen):
            with http_server(lambda *_: Reply({}, 302, headers={"Location": elsewhere})) as (url, _):
                with self.assertRaisesRegex(ProviderError, "302"):
                    provider_at(url).list_models()
        self.assertEqual(stolen, [])

    def test_unusable_replies(self):
        for reply in (Reply(b"<html>", kind="text/html"), Reply({"choices": []}), chat(""), Reply({"choices": [{"message": {"content": None}}]}), chat("好的")):
            with http_server(lambda *_: reply) as (url, _), self.assertRaises(ProviderError):
                provider_at(url).route("好", {})
        with self.assertRaisesRegex(ProviderError, "连接失败"):
            provider_at("http://127.0.0.1:9").route("好", {})

    def test_text_question_goes_to_the_fast_vision_model(self):
        with http_server(lambda *_: chat("**液面正常**，\n照这个节奏走。")) as (url, requests):
            answer = provider_at(url).answer("液面高吗", JPEG, {"weight_g": 100.0})
        self.assertEqual((answer.text, answer.said, answer.by), ("液面正常， 照这个节奏走。", "液面高吗", "MiniCPM-V-4.7-1B"))
        self.assertIn('"weight_g": 100.0', requests[0][3]["messages"][1]["content"][1]["text"])

    def test_prompts_and_spoken_enforce_16_char_budget(self):
        self.assertIn("不超过14字", minicpm_openai.BED_PROMPT)
        self.assertIn("不超过 16 个字", minicpm_openai.ANSWER_PROMPT)
        self.assertEqual(minicpm_openai._spoken("液面正常，照这个节奏继续稳稳注水，到点就停。"), "液面正常。")
        self.assertEqual(minicpm_openai._spoken("先停水，再等五秒，然后继续注水到目标克数。"), "先停水，再等五秒。")
        self.assertEqual(minicpm_openai._spoken("水流快了，放细一点。后面按节奏稳住就行。"), "水流快了，放细一点。")
        self.assertEqual(minicpm_openai._spoken("没听清。先停水，等液面降下去再继续注水。"), "没听清。先停水。")
        hard = minicpm_openai._spoken("这是一个没有任何标点符号的超级长句子用来测试硬上限")
        self.assertLessEqual(len(hard), 16)
        self.assertTrue(hard.endswith("。"))

    def test_list_models(self):
        with http_server(lambda *_: Reply({"data": [{"id": "b"}, {"id": "a"}]})) as (url, requests):
            self.assertEqual(provider_at(url).list_models(), ["a", "b"])
        self.assertEqual(requests[0][:2], ("GET", "/v1/models"))


class ParseTest(unittest.TestCase):
    def test_labels(self):
        cases = {
            "产品名称：花月夜\n产地：哥伦比亚\n处理法：厌氧水洗\n烘焙日期：2026年12月5日\n风味：玫瑰": ("花月夜", "哥伦比亚", "厌氧水洗", "2026-12-05", "玫瑰"),
            "<table><tr><td>品名</td><td>花月夜</td></tr><tr><td>产区</td><td>慧兰</td></tr></table>": ("花月夜", "慧兰", "", "", ""),
            "KIAMBU AA\nOrigin: Kenya\nWashed\nRoasted on Dec 12, 2026\nNotes: lime": ("KIAMBU AA", "Kenya", "水洗", "2026-12-12", "lime"),
            "精品咖啡\n净含量 200g\n瑰夏": ("瑰夏", "", "", "", ""),
        }
        for text, wanted in cases.items():
            card = parse.bean_text(text)
            self.assertEqual((card.name, card.origin, card.process, card.roast_date, card.notes), wanted)

    def test_a_nearly_empty_label_cannot_be_certain(self):
        self.assertLess(parse.bean_text('{"name":"瑰夏","confidence":1}').confidence, 0.6)
        self.assertEqual(parse.bean_text('{"name":"","origin":"肯尼亚","confidence":1}').confidence, 0)

    def test_dates(self):
        for text, wanted in (("2026-12-18", "2026-12-18"), ("20261218", "2026-12-18"), ("18 Dec 2026", "2026-12-18"), ("Dec. 18th, 2026", "2026-12-18"),
                             ("03/04/2026", ""), ("2026-13-40", ""), ("", "")):
            self.assertEqual(parse.iso_date(text), wanted)

    def test_untrusted_values(self):
        self.assertEqual(parse.action('{"action":"rm -rf","value":1}'), Action("ask"))
        self.assertEqual(parse.action('{"action":"set_water","value":"240"}'), Action("set_water"))
        self.assertEqual(parse.action('{"action":"set_water","value":1e300}'), Action("set_water"))
        self.assertEqual(parse.observation('{"confidence":true,"pour":["wall"]}').confidence, 0)
        self.assertEqual(parse.taste('{"taste":"sour_weak","sensory":{"acidity":4,"body":9,"x":1}}', "酸").sensory, {"acidity": 4})
        self.assertEqual(parse.bed_report('{"flatness":"flat","pour_fix":"' + "长" * 90 + '"}').pour_fix, "长" * 14)
        with self.assertRaises(ProviderError):
            parse.extract_json("没有 JSON {")


class OfflineTest(unittest.TestCase):
    def setUp(self):
        self.provider = OfflineProvider()

    def test_routing(self):
        for text, name, value in (("总水量改成二百四十克", "set_water", 240), ("adjust total water to 240g", "set_water", 240), ("水量调到两百四", "set_water", 240),
                                  ("switch to 3-stage recipe", "set_stages", 3), ("帮我切换到三段式", "set_stages", 3), ("水温改成九十度", "set_temp", 90),
                                  ("粉改成 18 克", "set_dose", 18), ("开始冲煮", "start", None), ("取消", "cancel", None), ("下一步", "next", None),
                                  ("要注到多少克？", "ask", None), ("今天天气", "ask", None)):
            self.assertEqual(self.provider.route(text, {"phase": "BREWING"}), Action(name, value), text)
        self.assertEqual(self.provider.route("有点酸", {"phase": "POST_BREW_REVIEW"}).name, "taste")

    def test_numbers(self):
        for text, value in (("二百四十", 240), ("两百四", 240), ("二百零五", 205), ("十五", 15), ("百", 100), ("三", 3), ("240.5", 240.5)):
            self.assertEqual(number(text), value)

    def test_taste(self):
        self.assertEqual(self.provider.taste("不酸，有点苦").verdict, "bitter_astringent")
        self.assertEqual(self.provider.taste("又酸又苦").verdict, "")
        sour = self.provider.taste("非常酸，微微的甜")
        self.assertEqual((sour.verdict, sour.sensory), ("sour_weak", {"acidity": 5, "sweetness": 3}))

    def test_vision_reads_pixels_not_labels(self):
        for scene, wanted in (({"stream": 1}, {"pour": "center"}), ({"level": 1.0}, {"slurry": "high"}), ({"crater": 0.9}, {"channeling": "clear"}),
                              ({"steam": 0.8}, {"view": "steam"}), ({"cover": 0.6}, {"view": "blocked"}), ({"light": 0.04}, {"view": "dark"})):
            seen = self.provider.observe(render_scene({"kind": "brew", "level": 0.5} | scene, 7), {})
            for key, value in wanted.items():
                self.assertEqual(getattr(seen, key), value, scene)
        self.assertEqual(self.provider.observe(JPEG, {}).confidence, 0)  # real photographs are beyond the rules, and it says so

    def test_fines_in_the_bed(self):
        for scene, fines in (({}, "none"), ({"tilt": 1.0}, "none"), ({"light": 0.5}, "none"), ({"steam": 0.3}, "none"), ({"mud": 0.5}, "some"), ({"mud": 0.95}, "clogged")):
            for t in (0, 500, 1000):  # sensor noise differs per picture
                self.assertEqual(self.provider.review_bed(render_scene({"kind": "bed", "wall": 0.1} | scene, t), {}).fines, fines, scene)

    def test_no_speech_offline(self):
        with self.assertRaises(ProviderError):
            self.provider.speak("好")
        with self.assertRaises(ProviderError):
            self.provider.answer("", None, {}, iter([b"\0\0"]))

    def test_get_provider(self):
        self.assertIsNone(get_provider("none"))
        self.assertEqual(get_provider("offline").name, "offline")
        with self.assertRaises(ValueError):
            get_provider("gpt")


if __name__ == "__main__":
    unittest.main()
