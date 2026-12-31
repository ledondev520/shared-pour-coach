"""The web console: what it refuses, the sandbox cup, and the console of a real brew."""
import http.client
import json
import re
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from support import KEY, environment, wait_until

from scenarios import BEAN3, THREE, brew
from shared_pour_coach.hal.camera import ReplayCamera
from shared_pour_coach.hal.scale import ReplayScale, encode_weight
from shared_pour_coach.models import Phase
from shared_pour_coach.providers.offline import OfflineProvider
from shared_pour_coach.session import run_live, run_replay
from shared_pour_coach.store import BrewStore
from shared_pour_coach.web_server import ACTIONS, MAX_BODY, MAX_STREAMS, PAGE, LiveConsole, Sandbox, WebServer


class Served(unittest.TestCase):
    def serve(self, console) -> WebServer:
        self.server = WebServer(console, port=0).start()
        self.addCleanup(self.server.close)
        return self.server

    def ask(self, method: str, path: str, body=None, **headers) -> tuple[int, dict, bytes]:
        link = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=20)
        self.addCleanup(link.close)
        raw = body if isinstance(body, (bytes, type(None))) else json.dumps(body).encode()
        link.request(method, path, raw, {name.replace("_", "-"): value for name, value in headers.items()})
        reply = link.getresponse()
        return reply.status, dict(reply.getheaders()), reply.read()

    def get(self, path: str) -> dict:
        code, _, body = self.ask("GET", path)
        self.assertEqual(code, 200, body.decode())
        return json.loads(body)

    def act(self, action: str, code: int = 200, **args) -> dict:
        got, _, body = self.ask("POST", "/api/action", {"action": action, **args}, Content_Type="application/json")
        self.assertEqual(got, code, body.decode())
        return json.loads(body)


class GateTest(Served):
    """There is no login, so what another web page could send through the visitor's browser has to stop here."""

    def setUp(self):
        self.serve(Sandbox())

    def test_it_listens_on_this_machine_only(self):
        self.assertEqual(self.server.server_address[0], "127.0.0.1")
        self.assertEqual(self.server.url, f"http://127.0.0.1:{self.server.server_port}")

    def test_only_this_page_may_change_anything(self):
        json_type, scan = {"Content_Type": "application/json"}, {"action": "scan"}
        ours = f"http://127.0.0.1:{self.server.server_port}"
        for code, headers in ((200, json_type), (200, json_type | {"Origin": ours, "Sec_Fetch_Site": "same-origin"}),
                              (403, json_type | {"Origin": "https://evil.example"}), (403, json_type | {"Origin": "null"}),
                              (403, json_type | {"Origin": ours.replace("http:", "https:")}), (403, json_type | {"Origin": "http://127.0.0.1:1"}),
                              (403, json_type | {"Sec_Fetch_Site": "cross-site"}), (403, json_type | {"Sec_Fetch_Site": "same-site"}),
                              (403, json_type | {"Host": "evil.example"}), (403, json_type | {"Host": "evil.example", "Origin": "http://evil.example"}),
                              (415, {"Content_Type": "text/plain"}), (415, {"Content_Type": "application/x-www-form-urlencoded"}), (415, {})):
            before = self.server.console.state()
            self.assertEqual(self.ask("POST", "/api/action", scan, **headers)[0], code, headers)
            if code != 200:
                self.assertIs(self.server.console.state(), before, headers)  # nothing was even redrawn

    def test_a_rebound_name_cannot_read_either(self):
        for host, code in (("evil.example", 403), ("evil.example:8766", 403), ("", 403), ("[", 403), ("localhost:8766", 200), ("127.0.0.1", 200), ("192.168.1.20:8766", 200), ("[::1]:8766", 200)):
            for path in ("/", "/api/state"):
                self.assertEqual(self.ask("GET", path, Host=host)[0], code, (host, path))

    def test_broken_requests_get_an_answer(self):
        json_type = {"Content_Type": "application/json"}
        for body, code in ((b"{", 400), (b"\xff\xfe", 400), (b"[]", 400), (b"{}", 400), ({"action": "tare"}, 400), ({"action": ["scan"]}, 400), (b" " * (MAX_BODY + 1), 413)):
            got, _, text = self.ask("POST", "/api/action", body, **json_type)
            self.assertEqual((got, bool(json.loads(text)["error"])), (code, True), str(body)[:40])
        self.assertEqual(self.ask("POST", "/api/action", b"{}", Content_Length="-1", **json_type)[0], 413)
        for path in ("/nothing", "/api", "/../store.py", "/web/index.html"):
            self.assertEqual(self.ask("GET", path)[0], 404, path)
        self.assertEqual(self.ask("POST", "/api/state", {"action": "scan"}, **json_type)[0], 404)
        self.assertEqual(self.ask("GET", "/api/history?audit=..%2F..%2Fetc%2Fpasswd")[0], 404)

    def test_no_action_can_move_the_scale(self):
        self.assertFalse({"tare", "stop", "stop_timer", "tare_scale", "start_timer"} & set(ACTIONS))

    def test_the_page_runs_only_its_own_script(self):
        code, headers, body = self.ask("GET", "/")
        page = body.decode()
        self.assertEqual((code, headers["Content-Type"], body), (200, "text/html; charset=utf-8", PAGE.read_bytes()))
        policy = headers["Content-Security-Policy"]
        self.assertIn("default-src 'none'; script-src 'sha256-", policy)
        self.assertNotRegex(policy, "script-src[^;]*(unsafe|\\*)")
        self.assertIn("frame-ancestors 'none'", policy)
        self.assertEqual((len(re.findall("<script", page)), re.findall(r'\son\w+="', page)), (1, []))  # a second script or an inline handler would not run
        self.assertNotRegex(page, r"innerHTML|insertAdjacentHTML|document\.write|eval\(")  # OCR and voice text must stay text
        self.assertEqual(set(re.findall(r"""(?:src|href)="([^"]*)""", page)), {"data:,"})  # nothing from another server
        self.assertIn('name="viewport"', page)


class SandboxTest(Served):
    def setUp(self):
        self.serve(Sandbox())

    def step(self, until, limit: int = 60) -> dict:
        for _ in range(limit):
            if until(state := self.get("/api/state")):
                return state
            self.act("run_demo_step")
        self.fail(f"never happened, stuck at {state['phase']} {state['banner']}")

    def test_the_first_picture(self):
        state = self.get("/api/state")
        self.assertEqual((state["mode"], state["phase"], state["provider"], state["memory"]), ("sandbox", "IDLE", "offline", None))
        self.assertEqual(state["safety"], {"dry_run": True, "sync_write": False})
        self.assertIn('viewBox="0 0 640 480"', state["svg"])
        self.assertFalse(state["scale"]["online"])
        self.assertEqual((state["model_calls"], state["cues"]), ([], []))

    def test_a_cup_teaches_the_next_one(self):
        state = self.step(lambda s: s["phase"] == "BREWING" and s["eye"] and any(c["changed"] for c in s["model_calls"] if c["role"] == "vision"))
        self.assertTrue(state["scale"]["online"])
        self.assertGreater(state["scale"]["weight_g"], 0)
        call = next(c for c in state["model_calls"] if c["changed"] and c["role"] == "vision")
        self.assertEqual((call["model"], call["changed"]), ("离线代 MiniCPM-V-4.7-1B", "水流偏外，收回中心"))
        self.assertIn(state["eye"], state["svg"])

        state = self.step(lambda s: s["phase"] == "POST_BREW_REVIEW" and any(c["role"] == "bed" for c in s["model_calls"]))
        bed = next(c for c in state["model_calls"] if c["role"] == "bed")
        self.assertEqual((bed["model"], bed["changed"]), ("离线代 MiniCPM-V-4.7-35B-A3B", "收尾 -1：粉床不平"))
        self.assertEqual([b["action"] for b in state["buttons"]], ["taste:sour_weak", "taste:balanced", "taste:bitter_astringent"])

        sour = state["buttons"][0]
        self.assertEqual(self.act("touch", x=sour["x"] + 5, y=sour["y"] + 5), {"did": "taste:sour_weak"})
        state = self.get("/api/state")
        self.assertEqual((state["taste"], state["banner"]), ("sour_weak", "下杯研磨细半格，水流收在中心"))
        (cup,) = self.get("/api/history")["cups"]
        self.assertEqual((cup["bean"], cup["taste"], cup["next_cup"]), ("古吉 罕贝拉", "sour_weak", state["banner"]))

        state = self.step(lambda s: s["demo"]["cup"] == 2 and s["banner"].startswith("上次"))
        self.assertEqual((state["banner"], state["memory"]["last"]["taste"]), ("上次偏酸，研磨细半格", "sour_weak"))
        kept = self.get("/api/history")
        self.assertEqual((len(kept["cups"]), [a["name"] for a in kept["audits"]], kept["beans"][0]["cups"][0]["taste"]), (1, ["sandbox-1"], "sour_weak"))
        audit = self.get("/api/history?audit=sandbox-1")
        self.assertEqual(audit["score"], kept["cups"][0]["score"])
        self.assertIn("水流偏外，收回中心", [c["changed"] for c in audit["model_calls"]])

        self.act("reset_sandbox")
        self.assertEqual((self.get("/api/state")["demo"]["cup"], self.get("/api/history")["cups"]), (1, []))

    def test_buttons_that_do_not_fit_the_moment(self):
        self.assertIn("冲完", self.act("taste", 409, verdict="balanced")["error"])
        self.assertIn("sour_weak", self.act("taste", 409, verdict="salty")["error"])
        self.assertIn("一句话", self.act("voice_text", 409, text="  ")["error"])
        for x, y in ((640, 10), (-1, 10), (10, 480), ("1", 2), (True, 2), (None, None), (float("nan"), 3)):
            self.assertIn("640×480", self.act("touch", 409, x=x, y=y)["error"])

    def test_words_change_the_recipe(self):
        self.step(lambda s: s["phase"] == "PREP_DOSE")
        self.act("voice_text", text="总水量改成 230 克")
        self.assertEqual(self.get("/api/state")["recipe"]["water_g"], 230)

    def test_the_same_clicks_give_the_same_brew(self):
        def played() -> list:
            self.act("reset_sandbox")
            seen = []
            for _ in range(12):
                self.act("run_demo_step")
                seen.append(self.get("/api/state"))
            return seen

        self.assertEqual(played(), played())

    def test_the_submission_leaves_sandbox_cups_out(self):
        with environment(MAP_API_KEY=KEY):
            code, _, body = self.ask("GET", "/api/export-submission")
        got = json.loads(body)
        self.assertEqual((code, got["evidence"]["local"], len(got["fields"])), (200, None, 4))
        self.assertNotIn(KEY, body.decode())

    def test_events(self):
        link = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(link.close)
        link.request("GET", "/api/events")
        reply = link.getresponse()
        self.addCleanup(reply.close)
        self.assertEqual((reply.status, reply.getheader("Content-Type")), (200, "text/event-stream; charset=utf-8"))

        def event() -> dict:
            line = reply.readline()
            self.assertEqual((line[:6], reply.readline()), (b"data: ", b"\n"))
            return json.loads(line[6:])

        self.assertEqual(event()["phase"], "IDLE")
        self.act("scan")
        self.assertEqual(event()["phase"], "BEAN_SCAN")

    def test_too_many_pages_are_told_to_ask_instead(self):
        links = []
        for _ in range(MAX_STREAMS + 1):
            link = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
            self.addCleanup(link.close)
            link.request("GET", "/api/events")
            reply = link.getresponse()
            self.addCleanup(reply.close)
            links.append(reply.status)
        self.assertEqual(links, [200] * MAX_STREAMS + [503])
        self.assertEqual(self.get("/api/state")["phase"], "IDLE")

    def test_closing_does_not_wait_for_an_open_page(self):
        link = http.client.HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)
        self.addCleanup(link.close)
        link.request("GET", "/api/events")
        reply = link.getresponse()
        self.addCleanup(reply.close)
        reply.readline()
        began = time.monotonic()
        self.server.close()
        self.assertLess(time.monotonic() - began, 3)


class LiveConsoleTest(Served):
    """Next to the real loop, which stays the only one that touches the engine."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.runs = Path(folder.name)
        self.store = BrewStore()
        self.addCleanup(self.store.close)

    def live(self, provider, records) -> LiveConsole:
        console, over = LiveConsole(self.store, self.runs), threading.Event()
        loop = threading.Thread(target=run_live, args=(provider,), daemon=True, kwargs={
            "stop": over.is_set, "scale": ReplayScale(records), "camera": ReplayCamera([]) if provider else None, "typed": console.typed, "bean": BEAN3,
            "store": self.store, "on_view": console.publish, "log": lambda line: None})
        loop.start()
        self.addCleanup(loop.join, 10)
        self.addCleanup(over.set)
        self.serve(console)
        return console

    def test_clicks_reach_the_engine_through_the_loop(self):
        self.live(OfflineProvider(), [{"t": 100 * i, "scale": encode_weight(0, 0, 0)} for i in range(200)])
        state = self.get("/api/state")
        self.assertEqual((state["mode"], state["phase"], state["safety"]), ("live", "IDLE", {"dry_run": True, "sync_write": False}))
        self.assertNotIn("demo", state)
        self.act("start")
        wait_until(lambda: self.get("/api/state")["phase"] == "PREP_DOSE")
        self.act("voice_text", text="总水量改成 230 克")
        wait_until(lambda: self.get("/api/state")["recipe"]["water_g"] == 230)
        self.act("voice_text", text="cancel")  # said, not pressed
        self.act("cancel")
        wait_until(lambda: self.get("/api/state")["phase"] == "IDLE")
        for action in ("run_demo_step", "reset_sandbox"):
            self.assertIn("沙盒", self.act(action, 409)["error"])

    def test_without_a_model_it_does_not_pretend_to_understand(self):
        self.live(None, [])
        self.assertEqual(self.get("/api/state")["provider"], "none")
        self.assertIn("没有接模型", self.act("voice_text", 409, text="开始")["error"])

    def test_before_the_loop_runs(self):
        self.serve(LiveConsole(self.store, self.runs))
        with mock.patch.object(threading.Event, "wait", return_value=False):
            with self.assertRaisesRegex(RuntimeError, "没准备好"):
                self.server.console.state()

    def test_no_page_no_work(self):
        console, engine = LiveConsole(None, self.runs), mock.Mock(phase=Phase.IDLE)
        with mock.patch("shared_pour_coach.web_server.snapshot", return_value={}) as drawn:
            console.publish(0, engine)
            self.assertEqual(drawn.call_count, 0)
            console._asked = time.monotonic()
            for now in range(5):
                console.publish(now, engine)
            self.assertEqual(drawn.call_count, 1)  # five a second at most

    def test_the_armed_state_is_shown(self):
        engine = run_replay(brew(THREE)[0], OfflineProvider(), bean=BEAN3)
        for dry, env, shown in ((True, {"SHARED_POUR_SYNC_WRITE": "1"}, [True, False]), (False, {}, [False, False]), (False, {"SHARED_POUR_SYNC_WRITE": "1"}, [False, True])):
            console = LiveConsole(None, self.runs, dry_run=dry)
            console._asked = time.monotonic()
            with environment(**env):
                console.publish(1000, engine)
            self.assertEqual(list(console._state["safety"].values()), shown)

    def test_saved_audits(self):
        (audit,) = run_replay(brew(THREE)[0], OfflineProvider(), bean=BEAN3).completed
        for name, text in (("20261231-101500.json", json.dumps(audit)), ("20261231-111500.json", json.dumps(audit)), ("20261231-121500.json", "{half"),
                           ("20261231-131500.json", '{"schema": "something else"}'), ("notes.json", json.dumps(audit))):
            (self.runs / name).write_text(text, encoding="utf-8")
        self.serve(LiveConsole(self.store, self.runs))
        self.assertEqual([a["name"] for a in self.get("/api/history")["audits"]], ["20261231-111500", "20261231-101500"])
        self.assertEqual(self.get("/api/history?audit=20261231-101500")["next_cup"], audit["next_cup"])
        self.assertEqual(self.ask("GET", "/api/history?audit=notes")[0], 404)


if __name__ == "__main__":
    unittest.main()
