"""The command line, the board package, and the generated files that are kept in the repository."""
import contextlib
import io
import json
import os
import re
import runpy
import signal
import subprocess
import sys
import tempfile
import unittest
import urllib.request
from pathlib import Path
from unittest import mock

from support import KEY, ROOT, Reply, driver, environment, http_server, sse, status, wait_until, wav

from scenarios import FIXTURES, all_scenarios, fixture
from shared_pour_coach import __version__, cli
from shared_pour_coach.hal.scale import encode_weight
from shared_pour_coach.harness import o5_config
from shared_pour_coach.providers.minicpm_openai import MODELS
from shared_pour_coach.session import FIXED_LINES


def run(*args: str) -> tuple[int | str, str]:
    """(exit status or message, everything printed)."""
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        try:
            code = cli.main(list(args))
        except SystemExit as e:
            code = e.code
    return code, out.getvalue()


class Temporary(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)


class DoctorTest(unittest.TestCase):
    def test_offline_report(self):
        with environment(MAP_API_KEY=KEY), mock.patch("socket.socket", side_effect=AssertionError("network")):
            code, text = run("doctor")
        self.assertEqual(code, 0)
        self.assertIn("[有] MAP_API_KEY", text)
        self.assertNotIn(KEY, text)
        self.assertRegex(text, r"画一帧 HUD \d+ ms，本进程内存峰值 \d+ MB")

    def test_model_ids_are_checked_against_the_server(self):
        listed = sorted(set(MODELS.values()) - {"minicpm-o5-realtime"})
        for offered, wanted in ((listed, 0), (listed[1:], 1)):
            with http_server(lambda *_: Reply({"data": [{"id": name} for name in offered]})) as (url, requests), \
                    environment(MAP_API_KEY=KEY, SHARED_POUR_MAP_BASE_URL=url):
                code, text = run("doctor", "--check-models")
            self.assertEqual((code, requests[0][:2]), (wanted, ("GET", "/v1/models")))
            self.assertIn("[？] omni：minicpm-o5-realtime", text)  # it is reached another way, so this proves nothing
            self.assertNotIn(KEY, text)
        self.assertIn(f"[无] ocr：{listed[0]}", text)
        self.assertIn("SHARED_POUR_MODEL_OCR=…", text)

    def test_model_check_that_cannot_run_is_a_failure(self):
        with environment():
            self.assertEqual(run("doctor", "--check-models")[0], 1)
        with environment(MAP_API_KEY=KEY, SHARED_POUR_MAP_BASE_URL="http://127.0.0.1:9"):
            code, text = run("doctor", "--check-models")
            self.assertEqual((code, "连接失败" in text), (1, True))

    def test_hud_font_reports_usable_with_and_without_pillow(self):
        real_find_spec = cli.find_spec
        with environment(), mock.patch.object(cli, "find_spec", side_effect=lambda name: None if name == "PIL" else real_find_spec(name)):
            code, text = run("doctor")
        self.assertEqual(code, 0)
        self.assertIn("[有] HUD 字体：自带点阵字", text)
        with environment(), mock.patch.object(cli, "find_spec", side_effect=lambda name: object() if name == "PIL" else real_find_spec(name)), \
                mock.patch.object(cli, "find_font", return_value="/fake/font.otf"):
            code, text = run("doctor")
        self.assertEqual(code, 0)
        self.assertIn("[有] HUD 字体：Pillow + /fake/font.otf", text)


class ReplayTest(Temporary):
    def test_the_demo_cup(self):
        audit, shots = self.folder / "new/audit.json", self.folder / "hud"
        code, text = run("replay", "--audit", str(audit), "--hud", str(shots))
        self.assertEqual(code, 0)
        story = ("没看清，靠近一点再试", "认出来了，水温 90 度", "粉 15.2 克", "第 2 段，注到 141 克", "水流偏外，收回中心", "好，总水量 220 克", "液面还高，先等等",
                 "滴完了，拿起滤杯", "尝一口", "下杯研磨细半格，水流收在中心", "[同步 dry-run] 没有发送")
        places = [text.find(line) for line in story]
        self.assertNotIn(-1, places)
        self.assertEqual(places, sorted(places))
        cup, = json.loads(audit.read_text(encoding="utf-8"))
        self.assertEqual((cup["schema"], cup["provider"], cup["bed"]["flatness"]), ("shared-pour-coach/audit@1", "offline", "tilted"))
        pictures = sorted(shots.iterdir())
        self.assertEqual(len(pictures), len(cup["cues"]))
        self.assertEqual(pictures[0].read_bytes()[16:24], (640).to_bytes(4, "big") + (480).to_bytes(4, "big"))

    def test_the_baseline_sees_nothing(self):
        code, text = run("replay", "--provider", "none")
        self.assertEqual(code, 0)
        self.assertIn("第 2 段", text)
        self.assertNotIn("水流偏外", text)

    def test_unusable_recordings(self):
        file = self.folder / "a.jsonl"
        file.write_text(json.dumps({"t": 0, "scale": encode_weight(0, 0, 0)}))
        self.assertEqual(run("replay", str(file)), (1, "这段记录里没有完整的一杯\n"))
        file.write_text("{")
        self.assertRegex(run("replay", str(file))[0], "a.jsonl:1")
        self.assertRegex(run("replay", str(self.folder / "none.jsonl"))[0], "FileNotFoundError")


class HudTest(Temporary):
    def test_one_screen_per_phase(self):
        self.assertEqual(run("render-hud", "--out", str(self.folder / "hud"))[0], 0)
        files = {path.name: path for path in (self.folder / "hud").iterdir()}
        names = ["1-idle", "2-bean-scan", "3-prep-dose", "4-brewing", "5-review"]
        self.assertEqual(sorted(files), sorted([f"{name}.{kind}" for name in names for kind in ("svg", "ppm", "png")] + ["index.html"]))
        for name, shown in zip(names, ("示例豆", "古吉 罕贝拉", "15.2", "第 2/3 段", "粉床偏斜")):
            self.assertTrue(files[f"{name}.ppm"].read_bytes().startswith(b"P6\n640 480\n255\n"))
            self.assertIn(shown, files[f"{name}.svg"].read_text(encoding="utf-8"))


class StatusCommandTest(unittest.TestCase):
    def test_fetch_status(self):
        with http_server(lambda *_: Reply(status())) as (url, requests):
            code, text = run("fetch-status", "--url", url)
        self.assertEqual((code, json.loads(text)["bean"]["name"], [r[0] for r in requests]), (0, "示例日晒", ["GET"]))
        self.assertNotIn("某位", text)
        self.assertRegex(run("fetch-status", "--url", "http://127.0.0.1:9")[0], "^URLError")

    def test_fetch_status_uses_shared_pour_url_and_url_override(self):
        with http_server(lambda *_: Reply(status())) as (url, requests):
            with environment(SHARED_POUR_URL=url + "/coffee/"):
                code, text = run("fetch-status")
            self.assertEqual((code, json.loads(text)["bean"]["name"], requests[0][:2]), (0, "示例日晒", ("GET", "/coffee/api/status")))
            with environment(SHARED_POUR_URL="http://127.0.0.1:9"):
                code, text = run("fetch-status", "--url", url + "/custom")
            self.assertEqual((code, json.loads(text)["bean"]["name"], requests[1][:2]), (0, "示例日晒", ("GET", "/custom")))


class SubmissionCommandTest(Temporary):
    def test_export(self):
        with environment(MAP_API_KEY=KEY), mock.patch.object(cli, "DB", self.folder / "none.sqlite3"), mock.patch("socket.socket", side_effect=AssertionError("network")):
            code, printed = run("export-submission")
            self.assertEqual((run("export-submission", "--out", str(self.folder / "new/s2.md"))[0], run("export-submission", "--out", str(self.folder / "s2.json"))[0]), (0, 0))
        self.assertEqual((code, (self.folder / "new/s2.md").read_text(encoding="utf-8")), (0, printed))
        found = json.loads((self.folder / "s2.json").read_text(encoding="utf-8"))
        self.assertEqual((found["markdown"], found["synthetic"]), (printed, True))
        for name in ("作品介绍", "MiniCPM 承担角色", "实践过程与结论", "能力边界与失败案例"):
            self.assertIn(f"## {name}（第 ", printed)
        self.assertNotIn(KEY, printed)
        self.assertFalse((self.folder / "none.sqlite3").exists())  # looking must not create a memory


class WarmTtsTest(Temporary):
    def test_dry_run_only_looks(self):
        with environment(SHARED_POUR_CACHE=str(self.folder / "cache")), mock.patch("socket.socket", side_effect=AssertionError("network")):
            code, text = run("warm-tts", "--dry-run")
        self.assertEqual((code, text.count("[无]")), (0, len(FIXED_LINES)))
        self.assertIn(f"0/{len(FIXED_LINES)} 句", text)
        self.assertEqual(list(self.folder.rglob("*.wav")), [])

    def test_every_line_is_fetched_once(self):
        with http_server(lambda *_: Reply(sse(wav()), kind="text/event-stream")) as (url, requests), \
                environment(MAP_API_KEY=KEY, SHARED_POUR_MAP_BASE_URL=url, SHARED_POUR_CACHE=str(self.folder)):
            self.assertEqual([run("warm-tts")[0], run("warm-tts")[0]], [0, 0])
            code, text = run("warm-tts", "--dry-run")
        self.assertEqual((code, text.count("[有]"), len(requests)), (0, len(FIXED_LINES), len(FIXED_LINES)))
        self.assertEqual(len(list(self.folder.glob("*.wav"))), len(FIXED_LINES))
        self.assertEqual({r[3]["model"] for r in requests}, {"VoxCPM2"})

    def test_failure_is_reported(self):
        with environment():
            self.assertRegex(run("warm-tts")[0], "MAP_API_KEY")
        with http_server(lambda *_: Reply({"error": "no credit"}, 402)) as (url, requests), \
                environment(MAP_API_KEY=KEY, SHARED_POUR_MAP_BASE_URL=url, SHARED_POUR_CACHE=str(self.folder)):
            self.assertEqual(run("warm-tts")[0], 1)
        self.assertEqual(len(requests), 1)  # without credit the other lines are not even asked for


class EvalCommandTest(Temporary):
    def test_eval(self):
        with mock.patch("subprocess.call", return_value=0) as call:
            self.assertEqual(run("eval", "--only", "fast_flow")[0], 0)
        self.assertEqual(call.call_args[0][0], [sys.executable, str(ROOT / "eval/benchmark.py"), "--only=fast_flow"])
        with mock.patch.object(cli, "REPO", self.folder):  # installed as a package
            self.assertRegex(run("eval")[0], "源码仓库")


class LiveCommandTest(Temporary):
    def start(self, *args: str, **env: str) -> subprocess.Popen:
        """Everything the coach writes lands in our own folder; a proxy would be somebody else's network."""
        kept = {k: v for k, v in os.environ.items() if not k.startswith(("SHARED_POUR_", "MAP_"))}
        process = subprocess.Popen([sys.executable, "-u", "-m", "shared_pour_coach", *args], cwd=self.folder, text=True, stdout=subprocess.PIPE,
                                   stderr=subprocess.STDOUT, env=kept | {"PYTHONPATH": str(ROOT)} | env)
        self.addCleanup(process.stdout.close)
        self.addCleanup(process.kill)
        return process

    def test_a_cup_cut_short_still_leaves_its_record(self):
        cup = self.folder / "cup.jsonl"
        lines = [{"t": 100 * i, "scale": encode_weight(1000 * i, min(3900, 280 * i), 0)} for i in range(200)]  # its timer runs ten times too fast
        lines.append({"t": 0, "frame": {"kind": "brew", "level": 0.5}})
        cup.write_text("".join(json.dumps(line) + "\n" for line in lines))
        process = self.start("live", "--provider", "offline", "--scale", f"replay:{cup}", "--camera", f"replay:{cup}", "--display", "screen", "--speaker", "log")
        for line in process.stdout:
            if "第 2 段" in line:
                break
        self.assertTrue((self.folder / "screen/hud.png").exists())
        process.send_signal(signal.SIGTERM)
        rest = process.stdout.read()
        self.assertEqual(process.wait(20), 128 + signal.SIGTERM, rest)
        self.assertIn("同步", rest)
        audit = [p for p in (self.folder / "runs").glob("*.json")]
        self.assertEqual([json.loads(p.read_text(encoding="utf-8"))["brew"]["reason"] for p in audit], ["closed"])

    def page(self, process: subprocess.Popen) -> str:
        """The address it printed."""
        for line in process.stdout:
            if found := re.search(r"http://127\.0\.0\.1:\d+", line):
                return found[0]
        self.fail("no address")

    def state(self, url: str) -> dict:
        with urllib.request.urlopen(f"{url}/api/state", timeout=10) as reply:
            return json.load(reply)

    def test_the_sandbox_needs_nothing_and_leaves_nothing(self):
        process = self.start("serve-web", "--sandbox", "--port", "0")
        self.assertEqual(self.state(self.page(process))["mode"], "sandbox")
        process.send_signal(signal.SIGINT)
        self.assertEqual((process.stdout.read(), process.wait(10)), ("", 128 + signal.SIGINT))
        self.assertEqual(list(self.folder.iterdir()), [])

    def test_the_console_follows_the_bar(self):
        with http_server(lambda *_: Reply(status())) as (url, requests):
            process = self.start("serve-web", "--port", "0", SHARED_POUR_URL=url)
            page = self.page(process)
            state = wait_until(lambda: (got := self.state(page))["bean"] and got, 15)
            process.send_signal(signal.SIGINT)
            process.stdout.read()
            self.assertEqual(process.wait(10), 128 + signal.SIGINT)
        self.assertEqual((state["mode"], state["bean"]["name"], state["provider"], state["safety"]), ("live", "示例日晒", "none", {"dry_run": True, "sync_write": False}))
        self.assertEqual({method for method, *_ in requests}, {"GET"})
        self.assertNotIn("某位", json.dumps(state, ensure_ascii=False))

    def test_live_with_the_console(self):
        cup = self.folder / "cup.jsonl"
        cup.write_text("".join(json.dumps({"t": 100 * i, "scale": encode_weight(0, 0, 0)}) + "\n" for i in range(600)))
        process = self.start("live", "--provider", "offline", "--scale", f"replay:{cup}", "--camera", "none", "--display", "none", "--speaker", "log", "--web", "0")
        page = self.page(process)
        self.assertEqual(self.state(page)["mode"], "live")
        click = urllib.request.Request(f"{page}/api/action", b'{"action": "start"}', {"Content-Type": "application/json"})
        with urllib.request.urlopen(click, timeout=10) as reply:
            self.assertEqual(json.load(reply), {"did": "start"})
        wait_until(lambda: self.state(page)["phase"] == "BEAN_SCAN")  # no bean is known yet
        process.send_signal(signal.SIGTERM)
        rest = process.stdout.read()
        self.assertEqual(process.wait(20), 128 + signal.SIGTERM, rest)
        self.assertFalse((self.folder / "runs/coach.sqlite3").exists())  # a recording is not a cup somebody drank

    def test_the_console_stays_on_this_machine_unless_told(self):
        for args in (["serve-web"], ["serve-web", "--sandbox"]):
            parsed = cli._parser().parse_args(args)
            self.assertEqual((parsed.host, parsed.port), ("127.0.0.1", 8766))
        self.assertEqual((cli._parser().parse_args(["live"]).web, cli._parser().parse_args(["live", "--web"]).web), (None, 8766))

    def test_refused_before_anything_is_opened(self):
        with environment(), mock.patch.object(cli.board, "BusyLock", side_effect=AssertionError("opened")):
            self.assertRegex(run("live", "--provider", "offline", "--mic", "touch")[0], "--provider map")
            self.assertRegex(run("live")[0], "MAP_API_KEY")
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(run("live", "--roi", "2,0,1,1")[0], 2)
        self.assertIn("ROI", err.getvalue())

    def test_dry_run_is_the_default(self):
        with driver("bleak", BleakScanner=None, BleakClient=None):
            for extra, dry in (((), True), (("--dry-run",), True), (("--no-dry-run",), False)):
                args = cli._parser().parse_args(["live", "--scale", "ble", *extra])
                scale, bar = cli._open(args)
                self.assertEqual((args.dry_run, scale.dry_run, bar.mode), (dry, dry, "shared_pour_poll"))

    def test_mode_banner_distinguishes_safety_states(self):
        dry_args = cli._parser().parse_args(["serve-tools", "--scale", "ble"])
        live_args = cli._parser().parse_args(["serve-tools", "--scale", "ble", "--no-dry-run"])
        with environment(SHARED_POUR_SYNC_WRITE="1"):
            dry_text = cli._mode(dry_args)
            armed_text = cli._mode(live_args)
        with environment():
            scale_only_text = cli._mode(live_args)
        self.assertIn("dry-run", dry_text)
        self.assertIn("不控制秤", dry_text)
        self.assertIn("不写线上笔记", dry_text)
        self.assertIn("会控制秤", scale_only_text)
        self.assertIn("不写线上笔记", scale_only_text)
        self.assertIn("SHARED_POUR_SYNC_WRITE=1", scale_only_text)
        self.assertIn("会控制秤", armed_text)
        self.assertIn("会写线上笔记", armed_text)
        self.assertIn("SHARED_POUR_SYNC_WRITE=1", armed_text)
        self.assertEqual(len({dry_text, scale_only_text, armed_text}), 3)

    def test_open_bar_poller_follows_shared_pour_url(self):
        with driver("bleak", BleakScanner=None, BleakClient=None), environment(SHARED_POUR_URL="http://127.0.0.1:8080/coffee/"):
            scale, bar = cli._open(cli._parser().parse_args(["live", "--scale", "ble"]))
            self.assertEqual((scale.mode, bar.url), ("ble_direct", "http://127.0.0.1:8080/coffee/api/status"))

    def test_serve_tools(self):
        process = self.start("serve-tools", "--scale", "none", "--port", "0")
        url = re.search(r"http://127\.0\.0\.1:\d+", process.stdout.readline())[0]
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(urllib.request.Request(url + "/get_scale_live", b"{}"), timeout=5) as reply:
            self.assertEqual(json.loads(reply.read()), {"online": False, "reason": "没有接秤"})
        process.send_signal(signal.SIGTERM)
        self.assertEqual((process.wait(20), "Traceback" in process.stdout.read()), (128 + signal.SIGTERM, False))

    def test_merge_config(self):
        base = self.folder / "config.example.json"
        base.write_text('{"foreground": {"apiKey": ""}, "log": 1}')
        code, text = run("serve-tools", "--merge-config", str(base))
        self.assertEqual((code, json.loads(text)), (0, o5_config({"foreground": {"apiKey": ""}, "log": 1})))
        base.write_text("not json")
        self.assertRegex(run("serve-tools", "--merge-config", str(base))[0], "JSONDecodeError")


class BoardPackageTest(Temporary):
    package = ROOT / "packaging/shared_pour_coach"

    def launcher(self) -> dict:
        return runpy.run_path(str(self.package / "main.py"))

    def test_app_yaml(self):
        fields = dict(re.findall(r"^([\w\[\]]+): +(.+)$", (self.package / "app.yaml").read_text(encoding="utf-8"), re.M))
        self.assertEqual((fields["id"], fields["version"], fields["icon"]), (self.package.name, __version__, "icon.png"))
        self.assertEqual((self.package / "icon.png").read_bytes()[16:24], (128).to_bytes(4, "big") * 2)

    def test_what_the_launcher_starts(self):
        main = self.launcher()
        with environment():
            args = main["arguments"]()
            self.assertEqual((cli._parser().parse_args(args).provider, cli._parser().parse_args(args).camera), ("none", "none"))
        with environment(MAP_API_KEY=KEY, SHARED_POUR_ARGS="--no-dry-run --roi '0.2, 0.1, 0.6, 0.8'"):
            args = cli._parser().parse_args(main["arguments"]())
        self.assertEqual((args.scale, args.provider, args.camera, args.mic, args.dry_run, args.roi), ("ble", "map", "maix", "touch", False, (0.2, 0.1, 0.6, 0.8)))

    def test_settings_file(self):
        file = self.folder / "coach.env"
        file.write_text("# comment=1\nMAP_API_KEY='from file'\n\nSHARED_POUR_ROLE = x=y\nnonsense\n")
        with environment(MAP_API_KEY="already set"):
            self.launcher()["load_settings"](file)
            self.assertEqual((os.environ["MAP_API_KEY"], os.environ["SHARED_POUR_ROLE"], "# comment" in os.environ), ("already set", "x=y", False))
            self.launcher()["load_settings"](self.folder / "missing.env")

    def test_settings_file_shell_syntax(self):
        file = self.folder / "shell.env"
        file.write_text(
            "# full-line comment\n"
            'export MAP_API_KEY="secret-key" # personal key\n'
            "  export   SHARED_POUR_ROLE='from single' # trailing\n"
            "SHARED_POUR_ARGS=--no-dry-run --mic keyword # inline comment\n"
            'SHARED_POUR_NOTE="keep # inside quotes" # outside comment\n'
        )
        with environment():
            self.launcher()["load_settings"](file)
            self.assertEqual(os.environ.get("MAP_API_KEY"), "secret-key")
            self.assertNotIn("export MAP_API_KEY", os.environ)
            self.assertEqual(os.environ.get("SHARED_POUR_ROLE"), "from single")
            self.assertEqual(os.environ.get("SHARED_POUR_ARGS"), "--no-dry-run --mic keyword")
            self.assertEqual(os.environ.get("SHARED_POUR_NOTE"), "keep # inside quotes")

    def test_settings_file_unclosed_quote_does_not_leak_secret(self):
        file = self.folder / "broken.env"
        file.write_text('export MAP_API_KEY="super-secret-value\n')
        with environment(), self.assertRaises(ValueError) as ctx:
            self.launcher()["load_settings"](file)
        self.assertNotIn("super-secret-value", str(ctx.exception))

    def test_mic_without_api_key_is_rejected(self):
        main = self.launcher()
        for raw in ("--mic keyword", "--mic=keyword", "--mic touch"):
            with environment(SHARED_POUR_ARGS=raw), self.assertRaises(ValueError) as ctx:
                main["arguments"]()
            self.assertIn("MAP_API_KEY", str(ctx.exception))
            self.assertIn("--mic", str(ctx.exception))
        with environment(SHARED_POUR_ARGS="--mic none"):
            args = cli._parser().parse_args(main["arguments"]())
            self.assertEqual((args.provider, args.mic, args.dry_run), ("none", "none", True))

    def test_provider_override_with_api_key_gates_default_mic(self):
        main = self.launcher()
        for raw, expected_provider, expected_mic in (
            ("--provider none", "none", "none"),
            ("--provider=none", "none", "none"),
            ("--provider offline", "offline", "none"),
            ("--provider none --provider map", "map", "touch"),
            ("--provider map --provider none", "none", "none"),
        ):
            with environment(MAP_API_KEY=KEY, SHARED_POUR_ARGS=raw):
                argv = main["arguments"]()
                args = cli._parser().parse_args(argv)
            self.assertEqual((args.provider, args.mic), (expected_provider, expected_mic), raw)
            if expected_provider != "map":
                self.assertNotIn("--mic", argv, raw)

        # Explicit --mic touch with --provider none is forwarded so live() still rejects it
        with environment(MAP_API_KEY=KEY, SHARED_POUR_ARGS="--provider none --mic touch"):
            args = cli._parser().parse_args(main["arguments"]())
            self.assertEqual((args.provider, args.mic), ("none", "touch"))
            with mock.patch.object(cli.board, "BusyLock", side_effect=AssertionError("opened")), \
                    self.assertRaisesRegex(RuntimeError, "--provider map"):
                cli.live(args)

        # Option parser stops at --
        self.assertEqual(
            main["_requested_option"](["--provider", "offline", "--", "--provider", "map"], "--provider"),
            "offline",
        )

    def test_a_failed_start_is_shown_on_the_screen(self):
        shown = []
        app = mock.Mock(set_exit_msg=lambda code, text: shown.append((code, text)))
        fake = mock.Mock(app=app, err=mock.Mock(**{"Err.ERR_RUNTIME": 13}))
        main, here = self.launcher(), os.getcwd()
        self.addCleanup(os.chdir, here)
        with environment(), mock.patch.object(sys, "path", list(sys.path)), mock.patch.dict(sys.modules, {"maix": fake, "bleak": None}), \
                self.assertRaises(SystemExit):
            main["run"]()
        self.assertEqual(shown, [(13, "蓝牙直连需要 bleak: pip install bleak")])
        self.assertFalse((self.package / "runs").exists())  # nothing left behind for the next copy to the board

    def test_launcher_forwards_parse_and_config_errors_to_exit_msg(self):
        main, here = self.launcher(), os.getcwd()
        self.addCleanup(os.chdir, here)

        def run_with(env: dict[str, str], settings_file: Path | None = None) -> list[tuple[int, str]]:
            shown: list[tuple[int, str]] = []
            app = mock.Mock(set_exit_msg=lambda code, text: shown.append((code, text)))
            fake = mock.Mock(app=app, err=mock.Mock(**{"Err.ERR_RUNTIME": 13}))
            with environment(**env), mock.patch.object(sys, "path", list(sys.path)), mock.patch.dict(sys.modules, {"maix": fake}), \
                    contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                main["run"](settings_file)
            return shown

        # Unclosed quote in SHARED_POUR_ARGS
        shown = run_with({"SHARED_POUR_ARGS": '--no-dry-run "unclosed'})
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0][0], 13)
        self.assertIn("SHARED_POUR_ARGS", shown[0][1])

        # argparse exit code 2 on unknown flag typo
        shown = run_with({"SHARED_POUR_ARGS": "--no-dryrun"})
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0][0], 13)
        self.assertIn("--no-dryrun", shown[0][1])

        # --mic keyword without MAP_API_KEY
        shown = run_with({"SHARED_POUR_ARGS": "--mic keyword"})
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0][0], 13)
        self.assertIn("MAP_API_KEY", shown[0][1])
        self.assertIn("--mic", shown[0][1])

        # Unclosed quote in env file (must not leak secret value)
        bad_env = self.folder / "bad.env"
        bad_env.write_text('export MAP_API_KEY="top-secret-unclosed\n')
        shown = run_with({}, settings_file=bad_env)
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0][0], 13)
        self.assertTrue(shown[0][1])
        self.assertNotIn("top-secret-unclosed", shown[0][1])


class GeneratedFilesTest(unittest.TestCase):
    def test_fixtures(self):
        for name in FIXTURES:
            self.assertEqual((ROOT / "eval/fixtures" / name).read_text(encoding="utf-8"), fixture(name), "python3 eval/scenarios.py")

    def test_benchmark_result(self):
        """The numbers themselves are checked by tools/check_demo.py, which runs the whole benchmark."""
        result = json.loads((ROOT / "eval/benchmark_result.json").read_text(encoding="utf-8"))
        ids = [s.id for s in all_scenarios()]
        self.assertEqual([s["id"] for s in result["scenarios"]], ids)
        self.assertGreaterEqual(len(ids), 20)
        self.assertEqual((result["synthetic"], result["live_hardware"], result["provider"]), (True, False, "offline"))


if __name__ == "__main__":
    unittest.main()
