"""The coach as tools: for a Skill caller, and over HTTP for the board's O5 Harness."""
import http.client
import json
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from support import ROOT, Reply, environment, http_server, status

from scenarios import BEAN3, THREE, brew
from shared_pour_coach.hal import clock_ms
from shared_pour_coach.hal.scale import STOP_TIMER, TARE, StatusPoller, decode, encode_powder, encode_weight
from shared_pour_coach.harness import HARNESS, PORT, SKILL, Toolbox, ToolServer, o5_config, problem
from shared_pour_coach.providers import ProviderError
from shared_pour_coach.providers.offline import OfflineProvider
from shared_pour_coach.session import run_replay
from shared_pour_coach.store import BrewStore

FIXTURES = ROOT / "eval/fixtures"
WALL = str(FIXTURES / "wall_pour.json")
SECOND_POUR = {"timer_s": 41, "weight_g": 82, "flow_gps": 4.5}


class Temporary(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)


class ArgumentsTest(unittest.TestCase):
    def test_what_a_model_may_get_wrong(self):
        for name, args, reason in (
                ("scan_bean", [], "JSON 对象"), ("scan_bean", {}, "缺少 image_path"), ("scan_bean", {"image_path": 3}, "string"),
                ("scan_bean", {"image_path": "a.jpg", "zoom": 2}, "没有 zoom"), ("coach_step", {"timer_s": "41"}, "number"),
                ("coach_step", {"timer_s": True}, "number"), ("coach_step", {"timer_s": -1}, "0 到 900"), ("coach_step", {"stages": 2.5}, "integer"),
                ("coach_step", {"flow_gps": float("nan")}, "-100 到 100"), ("save_taste_feedback", {"verdict": "sour"}, "sour_weak")):
            self.assertIn(reason, Toolbox().call(name, args)["error"], (name, args))
        self.assertEqual(problem(SKILL["coach_step"]["parameters"], SECOND_POUR | {"dose_g": 15}), "")
        self.assertIn("没有 format_disk", Toolbox().call("format_disk", {})["error"])


class SkillToolsTest(Temporary):
    def box(self, **options) -> Toolbox:
        return Toolbox(options.pop("provider", None) or OfflineProvider(), **options)

    def test_scan_bean(self):
        got = self.box().call("scan_bean", {"image_path": str(FIXTURES / "bag.json")})
        self.assertEqual((got["clear"], got["bean"]["name"], got["bean"]["roast_date"], got["recipe"]["temp_c"]), (True, "古吉 罕贝拉", "2026-12-18", "90°C"))
        blurred = self.folder / "blurred.json"
        blurred.write_text('{"kind": "bag", "text": "古吉", "blur": 1}')
        self.assertFalse(self.box().call("scan_bean", {"image_path": str(blurred)})["clear"])

    def test_pictures(self):
        for name, data, reason in (("a.txt", b"hello", "不是 JPEG"), ("a.json", b"[]", "不是合成画面"), ("b.json", b'{"kind": "cat"}', "不是合成画面"),
                                   ("big.jpg", b"\xff\xd8\xff" + bytes(10_000_000), "10 MB")):
            (self.folder / name).write_bytes(data)
            self.assertIn(reason, self.box().call("scan_bean", {"image_path": str(self.folder / name)})["error"])
        self.assertIn("missing.jpg", self.box().call("scan_bean", {"image_path": str(self.folder / "missing.jpg")})["error"])
        (self.folder / "real.jpg").write_bytes(b"\xff\xd8\xff\xe0 a photo")
        self.assertFalse(self.box().call("scan_bean", {"image_path": str(self.folder / "real.jpg")})["clear"])  # the offline rules cannot read photos

    def test_a_cup_is_remembered_between_processes(self):
        def step(**args) -> dict:
            return self.box(session=self.folder / "runs/cup.jsonl").call("coach_step", args)

        first = step(timer_s=1, weight_g=3, flow_gps=4)
        self.assertEqual(first["say"], ["闷蒸，注到 38 克"])
        look = step(**SECOND_POUR, image_path=WALL)
        self.assertEqual((look["say"], look["look_again"], look["seen"]["pour"]), (["第 2 段，注到 139 克"], True, "wall"))  # one sighting is not enough
        again = step(timer_s=46, weight_g=104, flow_gps=4.5, image_path=WALL)
        self.assertEqual((again["say"], again["look_again"]), (["水流偏外，收回中心"], False))
        self.assertEqual(step(timer_s=2, weight_g=5, flow_gps=4)["say"], ["闷蒸，注到 38 克"])  # the timer went back: another cup

    def test_a_caller_that_can_see_needs_no_picture(self):
        box, seen = self.box(provider=OfflineProvider()), {"view": "clear", "pour": "wall", "confidence": 0.9}
        said = [cue for t in (41, 46, 51) for cue in box.call("coach_step", {"timer_s": t, "weight_g": 82 + 4.5 * (t - 41), "flow_gps": 4.5, "observation": seen})["say"]]
        self.assertIn("水流偏外，收回中心", said)
        self.assertIn("object", box.call("coach_step", SECOND_POUR | {"observation": "wall"})["error"])

    def test_without_the_model_the_scale_still_coaches(self):
        class Down(OfflineProvider):
            def observe(self, frame, context):
                raise ProviderError("HTTP 429")

        got = self.box(provider=Down()).call("coach_step", SECOND_POUR | {"image_path": WALL})
        self.assertEqual((got["vision_error"], got["say"], got["seen"]), ("HTTP 429", ["第 2 段，注到 139 克"], None))

    def test_the_reading_comes_from_the_bar_when_none_is_given(self):
        with http_server(lambda *_: Reply(status())) as (url, _):
            got = self.box(bar=StatusPoller(url)).call("coach_step", {})
            self.assertEqual((got["facts"]["timer_s"], got["facts"]["weight_g"], got["facts"]["dose_g"], got["facts"]["temp_c"]), (65, 139, 15, "91-92°C"))
        self.assertIn("一起给", self.box().call("coach_step", {"timer_s": 5})["error"])
        self.assertIn("还没开始计时", self.box().call("coach_step", {"timer_s": 0, "weight_g": 0, "flow_gps": 0})["error"])
        with http_server(lambda *_: Reply(status(now_ms=9_000_000))) as (url, _):
            self.assertIn("秤不在线", self.box(bar=StatusPoller(url)).call("coach_step", {})["error"])
        self.assertIn("不可用", self.box(bar=StatusPoller("http://127.0.0.1:9/")).call("fetch_bar_status", {})["error"])

    def test_review_bed(self):
        got = self.box().call("review_bed", {"image_path": str(FIXTURES / "bed_tilted.json")})
        self.assertEqual((got["bed"]["flatness"], got["next_cup"]), ("tilted", "下杯先拍平粉床再注水"))
        slow = self.box().call("review_bed", {"image_path": str(FIXTURES / "bed_tilted.json"), "timer_s": 220})
        self.assertIn("研磨粗半格", slow["next_cup"])

    def test_ask_coach(self):
        box = self.box()
        self.assertEqual(box.call("ask_coach", SECOND_POUR | {"question": "这段注到多少克？"}), {"answer": "注到139克，还差57克。"})
        self.assertEqual(box.call("ask_coach", {"question": "总水量改成二百二十克"}), {"action": "set_water", "value": 220.0})
        self.assertIn("液面正常", box.call("ask_coach", SECOND_POUR | {"question": "液面太高了吗？", "image_path": WALL})["answer"])

    def test_bar_status_leaves_guests_out(self):
        with http_server(lambda *_: Reply(status(running_brew_id=27))) as (url, _):
            got = self.box(bar=StatusPoller(url)).call("fetch_bar_status", {})
        self.assertEqual((got["scale"]["weight_g"], got["running_brew_id"], got["bean"]["name"], got["recipe"]["stages"][1]["pour_to_g"]), (139, 27, "示例日晒", 140))
        self.assertNotIn("某位", json.dumps(got, ensure_ascii=False))

    def test_default_bar_follows_shared_pour_url(self):
        with http_server(lambda *_: Reply(status())) as (url, requests), environment(SHARED_POUR_URL=url + "/coffee/"):
            box = self.box()
            self.assertEqual(box.bar.url, url + "/coffee/api/status")
            got = box.call("fetch_bar_status", {})
        self.assertEqual((got["bean"]["name"], requests[0][:2]), ("示例日晒", ("GET", "/coffee/api/status")))


class SkillCommandTest(Temporary):
    def run_skill(self, *args: str, text: str = "") -> tuple[int, dict]:
        with environment():
            done = subprocess.run([sys.executable, str(ROOT / "skill/cli.py"), *args], input=text, capture_output=True, text=True, cwd=self.folder)
        return done.returncode, json.loads(done.stdout)

    def test_one_tool_per_call(self):
        code, got = self.run_skill("scan_bean", "--json", json.dumps({"image_path": str(FIXTURES / "bag.json")}))
        self.assertEqual((code, got["provider"], got["bean"]["process"]), (0, "offline", "日晒"))
        code, got = self.run_skill("coach_step", "--session", "cup.jsonl", text=json.dumps(SECOND_POUR))
        self.assertEqual((code, got["say"], (self.folder / "cup.jsonl").exists()), (0, ["第 2 段，注到 139 克"], True))

    def test_errors_are_json_too(self):
        for args in (("scan_bean", "--json", "{"), ("scan_bean", "--json", "{}"), ("scan_bean", "--json", '{"image_path": "none.jpg"}'),
                     ("fetch_bar_status", "--provider", "map", "--json", "{}")):  # no key
            code, got = self.run_skill(*args)
            self.assertEqual((code, bool(got["error"])), (1, True), args)
        (self.folder / "other.jsonl").write_text('{"some": "file"}\n')
        self.assertEqual(self.run_skill("coach_step", "--session", "other.jsonl", "--json", "{}")[0], 1)

    def test_the_manifest_is_up_to_date(self):
        _, got = self.run_skill("--manifest")
        self.assertEqual(json.loads((ROOT / "skill/skill.json").read_text(encoding="utf-8")), got, "python3 skill/cli.py --manifest > skill/skill.json")
        self.assertEqual([tool["name"] for tool in got["tools"]], ["scan_bean", "coach_step", "review_bed", "ask_coach", "fetch_bar_status"])


class Scale:
    """A connected scale; `frames` are what arrives next."""

    mode, error = "ble_direct", ""

    def __init__(self, dry_run: bool = False) -> None:
        self.frames, self.sent, self.dry_run = [], [], dry_run

    def reads(self, timer_ms: int, grams: float, age_ms: int = 0) -> "Scale":
        self.frames.append((clock_ms() - age_ms, decode(encode_weight(timer_ms, round(grams * 100), 420))))
        return self

    def read(self, timeout_s: float = 0.1):
        return self.frames.pop(0) if self.frames else None

    def send(self, command: bytes) -> bool:
        if not self.dry_run:
            self.sent.append(command)
        return not self.dry_run


class HarnessToolsTest(Temporary):
    def test_the_live_reading(self):
        scale = Scale().reads(40_900, 81.6).reads(41_000, 82)
        scale.frames.append((clock_ms(), decode(encode_powder(1500))))  # not a reading of the water
        box = Toolbox(scale=scale)
        got = box.call("get_scale_live", {})
        self.assertEqual({k: got[k] for k in ("online", "weight_g", "flow_gps", "timer_s", "timer_running")},
                         {"online": True, "weight_g": 82, "flow_gps": 4.2, "timer_s": 41, "timer_running": True})
        self.assertTrue(box.call("get_scale_live", {})["online"])  # nothing new since, but still fresh
        for silent in (None, Scale(), Scale().reads(41_000, 82, age_ms=31_000)):
            self.assertFalse(Toolbox(scale=silent).call("get_scale_live", {})["online"])

    def test_commands(self):
        scale = Scale().reads(0, 200)
        box = Toolbox(scale=scale)
        self.assertEqual((box.call("tare_scale", {}), box.call("stop_timer", {}), scale.sent), ({"done": True}, {"done": True}, [TARE, STOP_TIMER]))
        rehearsal = Toolbox(scale=Scale(dry_run=True)).call("stop_timer", {})
        self.assertEqual((rehearsal["done"], rehearsal["would_send"]), (False, "03 0a 05 00 00 0c"))
        self.assertIn("没有接秤", Toolbox().call("tare_scale", {})["error"])
        self.assertIn("蓝牙直连", Toolbox(scale=StatusPoller("http://127.0.0.1:9/")).call("stop_timer", {})["error"])

    def test_a_misheard_word_does_not_tare_a_running_cup(self):
        scale = Scale().reads(40_900, 81.6).reads(41_000, 82)
        self.assertIn("计时还在走", Toolbox(scale=scale).call("tare_scale", {})["error"])
        self.assertEqual(scale.sent, [])

    def test_single_mid_brew_frame_refuses_tare_while_zero_timer_permits_it(self):
        mid_brew = Scale().reads(41_000, 82)
        self.assertIn("计时还在走", Toolbox(scale=mid_brew).call("tare_scale", {})["error"])
        self.assertEqual(mid_brew.sent, [])
        early_tick = Scale().reads(40, 10)
        self.assertIn("计时还在走", Toolbox(scale=early_tick).call("tare_scale", {})["error"])
        self.assertEqual(early_tick.sent, [])
        idle = Scale().reads(0, 82)
        self.assertEqual((Toolbox(scale=idle).call("tare_scale", {}), idle.sent), ({"done": True}, [TARE]))

    def test_recipe(self):
        with http_server(lambda *_: Reply(status())) as (url, _):
            got = Toolbox(bar=StatusPoller(url)).call("get_active_bean_recipe", {})
        self.assertEqual((got["bean"]["name"], got["recipe"]["water_g"], [s["pour_to_g"] for s in got["recipe"]["stages"]]), ("示例日晒", 240, [38, 140, 240]))
        self.assertNotIn("某位", json.dumps(got, ensure_ascii=False))
        with http_server(lambda *_: Reply(status(active_bean=None))) as (url, _):
            self.assertEqual(Toolbox(bar=StatusPoller(url)).call("get_active_bean_recipe", {}), {"bean": None, "recipe": None})

    def test_taste(self):
        outbox = self.folder / "outbox.jsonl"
        poller = StatusPoller()
        poller.last_brew_id = 27
        said = {"verdict": "sour_weak", "words": "有点酸"}
        # The poller watched this very scale, so the notebook knows the cup; over Bluetooth it saw another one, or none.
        for box, state, path in ((Toolbox(scale=poller, bar=poller, outbox=outbox), "dry-run", "/api/brews/27"), (Toolbox(scale=Scale(), bar=poller, outbox=outbox), "local", "")):
            self.assertEqual(box.call("save_taste_feedback", said)["state"], state)
            kept = json.loads(outbox.read_text().splitlines()[-1])
            self.assertEqual((kept["state"], kept["path"], kept["body"]), (state, path, {"taste_feedback": "sour_weak"}))
            self.assertIn("有点酸", kept["note"])

    def test_taste_reaches_the_cup_in_memory(self):
        store, poller = BrewStore(), StatusPoller()
        self.addCleanup(store.close)
        box = Toolbox(scale=Scale(), bar=poller, outbox=self.folder / "outbox.jsonl", store=store)
        said = {"verdict": "sour_weak", "words": "有点酸"}
        self.assertNotIn("next_cup", box.call("save_taste_feedback", said))  # nothing was brewed yet
        run_replay(brew(THREE)[0], OfflineProvider(), bean=BEAN3, store=store)
        got = box.call("save_taste_feedback", said)
        (cup,) = store.history()
        self.assertEqual((got["next_cup"], cup["taste"], cup["taste_words"]), (cup["next_cup"], "sour_weak", "有点酸"))
        self.assertIn("细", got["next_cup"])


class ToolServerTest(Temporary):
    def setUp(self):
        super().setUp()
        self.log = []
        self.scale = Scale(dry_run=True).reads(41_000, 82)
        self.server = ToolServer(Toolbox(scale=self.scale, outbox=self.folder / "outbox.jsonl"), 0, self.log.append)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def ask(self, path: str, body: bytes = b"{}", method: str = "POST", **headers: str) -> tuple[int, dict]:
        link = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        self.addCleanup(link.close)
        link.request(method, path, body, {name.replace("_", "-"): value for name, value in headers.items()})
        reply = link.getresponse()
        return reply.status, json.loads(reply.read())

    def test_a_call(self):
        code, got = self.ask("/get_scale_live")
        self.assertEqual((code, got["weight_g"]), (200, 82))
        self.assertEqual(self.ask("/get_scale_live", b"")[0], 200)  # no arguments at all
        self.assertIn("get_scale_live", self.log[0])
        self.assertEqual(self.ask("/", method="GET"), (200, {
            "tools": list(HARNESS),
            "scale": "ble_direct",
            "dry_run": True,
            "sync_write_armed": False,
            "scale_online": True,
            "scale_error": "",
        }))

    def test_health_reports_safety_and_scale_state(self):
        def get_health(toolbox: Toolbox) -> dict:
            server = ToolServer(toolbox, 0, lambda _: None)
            threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
            try:
                link = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=5)
                try:
                    link.request("GET", "/")
                    reply = link.getresponse()
                    self.assertEqual(reply.status, 200)
                    return json.loads(reply.read())
                finally:
                    link.close()
            finally:
                server.shutdown()
                server.server_close()

        offline = Scale(dry_run=False)
        offline.error = "没找到 BOOKOO 秤（ESP32 是否还连着它？）"
        with environment(SHARED_POUR_SYNC_WRITE="1"):
            self.assertEqual(get_health(Toolbox(scale=Scale(dry_run=True).reads(0, 15), dry_run=True)), {
                "tools": list(HARNESS), "scale": "ble_direct", "dry_run": True, "sync_write_armed": False, "scale_online": True, "scale_error": "",
            })
            self.assertEqual(get_health(Toolbox(scale=offline, dry_run=False)), {
                "tools": list(HARNESS), "scale": "ble_direct", "dry_run": False, "sync_write_armed": True, "scale_online": False, "scale_error": offline.error,
            })
        with environment():
            self.assertEqual(get_health(Toolbox(scale=None, dry_run=False)), {
                "tools": list(HARNESS), "scale": "none", "dry_run": False, "sync_write_armed": False, "scale_online": False, "scale_error": "",
            })

    def test_the_model_hears_what_went_wrong(self):
        code, got = self.ask("/save_taste_feedback", b'{"verdict": "yummy"}')
        self.assertEqual((code, "sour_weak" in got["error"]), (200, True))

    def test_requests_that_are_refused(self):
        self.assertEqual(self.ask("/get_scale_live", b"{oops")[0], 400)
        for path in ("/scan_bean", "/call", "/../etc/passwd", "/"):  # the Skill's tools read files, so they stay off the network
            self.assertEqual(self.ask(path)[0], 404)
        self.assertEqual(self.ask("/get_scale_live", b"x" * 64_001)[0], 413)
        self.assertEqual(self.ask("/get_scale_live", b"", Content_Length="-1")[0], 413)

    def test_web_pages_cannot_reach_it(self):
        port = self.server.server_port
        for headers in ({"Origin": "https://example.com"}, {"Host": "example.com"}, {"Host": f"example.com:{port}"}):
            self.assertEqual(self.ask("/stop_timer", **headers)[0], 403)
            self.assertEqual(self.ask("/", method="GET", **headers)[0], 403)
        self.assertEqual(self.ask("/stop_timer", Host=f"localhost:{port}")[0], 200)
        self.assertEqual(self.server.server_address[0], "127.0.0.1")


class HarnessConfigTest(unittest.TestCase):
    def test_everything_else_is_kept(self):
        base = {"wake": {"word": "小松果"}, "foreground": {"apiKey": "theirs", "voice": "builtin:zh-male", "mode": "audio", "taskPrompt": "旧的"},
                "tools": {"builtin": {"camera": True}, "custom": {"mcp": [1], "http": [{"name": "lamp", "url": "http://127.0.0.1:1"}, {"name": "tare_scale", "url": "old"}]}}}
        before = json.dumps(base)
        got = o5_config(base, 9000)
        self.assertEqual(json.dumps(base), before)
        self.assertEqual((got["wake"], got["tools"]["builtin"], got["tools"]["custom"]["mcp"]), (base["wake"], {"camera": True}, [1]))
        self.assertEqual({k: got["foreground"][k] for k in ("apiKey", "voice", "mode", "omniMode", "protocolVersion")},
                         {"apiKey": "theirs", "voice": "builtin:zh-male", "mode": "omni", "omniMode": "video", "protocolVersion": "5"})
        tools = got["tools"]["custom"]["http"]
        self.assertEqual([t["name"] for t in tools], ["lamp", *HARNESS])
        self.assertEqual(tools[2]["url"], "http://127.0.0.1:9000/tare_scale")
        self.assertEqual(o5_config(got, 9000), got)  # merging twice changes nothing

    def test_the_documented_limits(self):
        for tool in o5_config({})["tools"]["custom"]["http"]:
            self.assertRegex(tool["name"], r"^[A-Za-z0-9_-]{1,64}$")
            self.assertEqual(tool["parameters"]["type"], "object")

    def test_the_template_is_up_to_date(self):
        template = json.loads((ROOT / "harness/o5_config.coffee.json").read_text(encoding="utf-8"))
        self.assertIn("config.example.json", template.pop("_note"))
        self.assertEqual(template, o5_config({}, PORT))


if __name__ == "__main__":
    unittest.main()
