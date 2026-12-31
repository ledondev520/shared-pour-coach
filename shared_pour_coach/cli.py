"""python3 -m shared_pour_coach <command>: check a machine, replay a cup, benchmark, draw the HUD, brew for real, serve tools."""
from __future__ import annotations

import argparse
import json
import os
import platform
import queue
import shutil
import signal
import subprocess
import sys
import threading
import time
from contextlib import ExitStack, closing, suppress
from importlib.util import find_spec
from pathlib import Path

from . import __version__, net, submission, sync
from .hal import board
from .hal.audio import KeywordSpotter, Microphone, Speaker, open_recorder, player, say_command
from .hal.camera import open_camera, parse_roi
from .hal.display import HudView, find_font, layout, open_display, render, to_html, to_raster, to_svg
from .hal.scale import StatusPoller, load_replay, open_scale
from .harness import PORT, Toolbox, ToolServer, describe_status, o5_config
from .models import BeanCard, Phase
from .providers import ProviderError, get_provider
from .recipe import default_recipe
from .session import DEMO, FIXED_LINES, REPO, run_live, run_replay
from .store import DB, BrewStore
from .web_server import PORT as WEB_PORT
from .web_server import LiveConsole, Sandbox, WebServer

RUNS = Path("runs")  # git-ignored: audit trails and the outbox
HINTS = {"keyword": "喊“教练”，再说话", "touch": "点这里说话，点上面开始", "none": "点屏幕开始"}


# --- doctor ----------------------------------------------------------------------------------------

def _bluetooth_on() -> bool:
    if not shutil.which("bluetoothctl"):
        return False
    try:
        return "Powered: yes" in subprocess.run(["bluetoothctl", "show"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.TimeoutExpired):
        return False


def _peak_mb() -> float:
    import resource  # not on Windows, where nothing else here needs it

    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1 << 20 if sys.platform == "darwin" else 1 << 10)


def _checks():
    """(what, usable, note). Opens no device and sends nothing."""
    def module(name: str) -> bool:
        return find_spec(name) is not None

    board_here, mac = module("maix"), sys.platform == "darwin"
    yield "Python 3.10 以上", sys.version_info >= (3, 10), platform.python_version()
    yield "松果 CAM (MaixPy)", board_here, "" if board_here else "不影响回放、评测和电脑外设"
    yield "HTTPS 证书", bool(net.tls_context().get_ca_certs()), str(net.CA_FILE) if net.CA_FILE.exists() else "系统默认"
    yield "bleak（蓝牙直连秤）", module("bleak"), "" if module("bleak") else "pip install bleak"
    if not mac:
        powered = _bluetooth_on()
        yield "蓝牙已打开", powered, "" if powered else "bluetoothctl power on"
    yield "摄像头", board_here or module("cv2"), "MaixPy" if board_here else "OpenCV"
    sound = player() or say_command()
    yield "扬声器", bool(sound), " ".join(sound) if sound else "需要 aplay；macOS 自带"
    yield "麦克风", board_here or module("sounddevice") or bool(shutil.which("arecord")), "MaixPy、sounddevice 或 arecord"
    font = find_font()
    if module("PIL") and font:
        yield "HUD 字体", True, f"Pillow + {font}"
    else:
        yield "HUD 字体", True, "自带点阵字（未启用 Pillow 或中文字体，无需额外安装）"
    yield "MAP_API_KEY", bool(os.environ.get("MAP_API_KEY")), "" if os.environ.get("MAP_API_KEY") else "真实模型要用个人 MAP Key"
    speaker = Speaker(silent=True)
    cached = sum(speaker.path(*line).exists() for line in FIXED_LINES)
    yield "预存的提示语音", cached == len(FIXED_LINES), f"{cached}/{len(FIXED_LINES)} 句，在 {speaker.folder}；第一次联网 live 时自动补齐"


def doctor(args: argparse.Namespace) -> int:
    print(f"shared-pour-coach {__version__}，{platform.system()} {platform.machine()}")
    for what, usable, note in _checks():
        print(f"[{'有' if usable else '无'}] {what}" + (f"：{note}" if note else ""))
    began = time.monotonic()
    render(layout(HudView(Phase.IDLE, HINTS["none"])))
    print(f"画一帧 HUD {1000 * (time.monotonic() - began):.0f} ms，本进程内存峰值 {_peak_mb():.0f} MB")
    return _check_models() if args.check_models else 0


def _check_models() -> int:
    """Compare the configured model ids with what the server really offers."""
    try:
        provider = get_provider("map")
        offered = provider.list_models()
    except ProviderError as e:
        print(f"模型检查失败：{e}")
        return 1
    print(f"{provider.base_url}/models 列出 {len(offered)} 个模型")
    missing = []
    for role, model in provider.models.items():
        found = model in offered
        realtime = role == "omni" and not found  # reached over WebSocket, so the list may leave it out
        if not found and not realtime and model != "none":
            missing.append(role)
        print(f"[{'有' if found else '？' if realtime else '无'}] {role}：{model}" + ("，实时模型可能不在这个列表里，要实际说一句话才知道" if realtime else ""))
    if missing:
        print("服务器提供：" + "、".join(offered))
        print("换成其中一个：" + " ".join(f"SHARED_POUR_MODEL_{role.upper()}=…" for role in missing))
    return 1 if missing else 0


# --- offline ---------------------------------------------------------------------------------------

def replay(args: argparse.Namespace) -> int:
    shots = 0

    def show(now: int, engine, cues: list) -> None:
        nonlocal shots
        for cue in cues:
            timer = f"{engine.brew.timer_ms(now) / 1000:6.1f}s" if engine.phase is Phase.BREWING else " " * 7
            print(f"{timer}  {engine.phase.value:16}  {cue.text}{'' if cue.spoken else '（只显示）'}")
            if args.hud:
                shots += 1
                (args.hud / f"{shots:03d}-{cue.code}.png").write_bytes(render(layout(engine.view(now))).png())

    if args.hud:
        args.hud.mkdir(parents=True, exist_ok=True)
    engine = run_replay(load_replay(args.file), get_provider(args.provider), session=args.file.stem, folder=args.file.parent, on_tick=show)
    if not engine.completed:
        print("这段记录里没有完整的一杯")
        return 1
    for audit in engine.completed:
        marks = audit["score"]
        print(f"\n闷蒸 {marks['bloom']}，稳流 {marks['flow']}，收尾 {marks['finish']}（满分 5）。{'；'.join(marks['reasons'])}\n{audit['next_cup']}")
        if write := sync.plan(audit):
            print(f"[同步 dry-run] 没有发送：POST {write.path}，{write.note}")
    if args.audit:
        args.audit.parent.mkdir(parents=True, exist_ok=True)
        args.audit.write_text(json.dumps(engine.completed, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
        print(f"审计记录写入 {args.audit}")
    return 0


def evaluate(args: argparse.Namespace) -> int:
    script = REPO / "eval/benchmark.py"
    if not script.exists():
        raise RuntimeError("评测场景只在源码仓库里，git clone 之后再运行")
    options = [f"--{name}={value}" for name in ("only", "output") if (value := getattr(args, name))]
    return subprocess.call([sys.executable, str(script), *options])


def screens(records: list[dict], folder: Path, *, measure=None) -> dict[str, list]:
    """One telling moment of each phase in a replayed cup, as display lists."""
    wanted = {
        "1-idle": lambda engine, view: view.phase is Phase.IDLE,
        "2-bean-scan": lambda engine, view: view.phase is Phase.BEAN_SCAN and view.bean,
        "3-prep-dose": lambda engine, view: view.phase is Phase.PREP_DOSE and view.dose_g,
        "4-brewing": lambda engine, view: view.phase is Phase.BREWING and view.state == "pour" and view.level == "warn",
        "5-review": lambda engine, view: view.phase is Phase.POST_BREW_REVIEW and engine.taste and engine.end.get("told"),
    }
    found: dict[str, list] = {}

    def watch(now: int, engine, cues: list) -> None:
        view = engine.view(now)
        for name, fits in wanted.items():
            if name not in found and fits(engine, view):
                found[name] = layout(view, measure=measure)

    active = BeanCard("示例豆", "哥伦比亚 慧兰", "水洗", freshness="黄金赏味峰 · 还能冲 4 杯", recipe=default_recipe())  # as the bar would name one
    run_replay(records, get_provider("offline"), bean=active, folder=folder, on_tick=watch)
    return found


def render_hud(args: argparse.Namespace) -> int:
    args.out.mkdir(parents=True, exist_ok=True)
    found = screens(load_replay(args.replay), args.replay.parent)
    draw = {"svg": lambda ops: to_svg(ops).encode(), "ppm": lambda ops: to_raster(ops).ppm(), "png": lambda ops: render(ops).png()}
    for name, ops in found.items():
        for kind in args.format:
            (args.out / f"{name}.{kind}").write_bytes(draw[kind](ops))
    (args.out / "index.html").write_text(to_html(found), encoding="utf-8")
    print(f"{len(found)} 个界面写入 {args.out}，用浏览器打开 {args.out / 'index.html'}")
    return 0


# --- live ------------------------------------------------------------------------------------------

def fetch_status(args: argparse.Namespace) -> int:
    print(json.dumps(describe_status(StatusPoller(args.url).fetch()), ensure_ascii=False, indent=2))
    return 0


def _keyboard() -> queue.SimpleQueue[str]:
    lines: queue.SimpleQueue[str] = queue.SimpleQueue()

    def read() -> None:
        for line in sys.stdin:
            if line.strip():
                lines.put(line.strip())

    threading.Thread(target=read, name="keyboard", daemon=True).start()
    return lines


def _open(args: argparse.Namespace):
    """The scale, and the source that knows the bar's active bean: the same poller, or one of its own while Bluetooth has the scale."""
    scale = open_scale(args.scale, args.dry_run)
    if isinstance(scale, StatusPoller):
        return scale, scale
    return scale, StatusPoller(interval_s=60) if scale and scale.mode == "ble_direct" else None


def _mode(args: argparse.Namespace) -> str:
    if args.dry_run:
        return f"秤 {args.scale}，dry-run，不控制秤，不写线上笔记"
    writing = f"会写线上笔记（已设 {sync.SWITCH}=1）" if os.environ.get(sync.SWITCH) == "1" else f"不写线上笔记（未设 {sync.SWITCH}=1）"
    return f"秤 {args.scale}，会控制秤，{writing}"


def _recorder(dry_run: bool):
    """Keeps every finished cup's audit trail, and hands the cup to the notebook's own two switches."""
    def finished(audit: dict, brew_id: int | None) -> None:
        file = RUNS / f"{time.strftime('%Y%m%d-%H%M%S')}.json"
        write = sync.plan(audit, brew_id)
        try:
            RUNS.mkdir(exist_ok=True)
            file.write_text(json.dumps(audit, ensure_ascii=False, indent=1) + "\n", encoding="utf-8")
            state = sync.send(write, dry_run=dry_run) if write else "没有要写的"
        except OSError as e:  # a full disk must not stop the next cup
            state = f"没存下来，{e}"
        print(f"[复盘] {audit['next_cup']}；审计 {file}，同步 {state}")

    return finished


def live(args: argparse.Namespace) -> int:
    if args.mic != "none" and args.provider != "map":
        raise RuntimeError("--mic 要配合 --provider map，离线规则听不懂录音")
    provider = get_provider(args.provider)
    memory = ":memory:" if args.scale.startswith("replay") else DB  # a recording is not a cup somebody drank
    with board.BusyLock(), ExitStack() as opened:
        scale, bar = _open(args)
        speaker = Speaker(provider, silent=args.speaker == "log")
        mic = None
        if args.mic != "none":
            mic = Microphone(open_recorder(), speaker.floor, chime=speaker.chime, spotter=KeywordSpotter() if args.mic == "keyword" else None)
        store = opened.enter_context(closing(BrewStore(memory)))  # after the devices, so that a failed start leaves no empty file
        typed = _keyboard() if args.keys else None
        console = None
        if args.web is not None:
            console = LiveConsole(store, RUNS, dry_run=args.dry_run, typed=typed, can_listen=mic is not None)
            server = WebServer(console, port=args.web).start()
            opened.callback(server.close)
            typed = console.typed
            print(f"控制台 {server.url}")
        print(f"{_mode(args)}；模型 {args.provider}。Ctrl-C 或板上按键退出")
        run_live(provider, stop=board.exit_button(), scale=scale, camera=open_camera(args.camera, args.roi), display=open_display(args.display),
                 speaker=speaker, mic=mic, touch=board.open_touch(), typed=typed, bar=bar, hint=HINTS[args.mic], store=store, on_brew=_recorder(args.dry_run),
                 on_view=console.publish if console else None)
    return 0


def serve_web(args: argparse.Namespace) -> int:
    """The console by itself: a sandbox, or the bar's scale followed through its website, which can only be read."""
    with board.BusyLock(), closing(BrewStore(":memory:" if args.sandbox else DB)) as store, ExitStack() as web:
        console = Sandbox() if args.sandbox else LiveConsole(store, RUNS)
        server = WebServer(console, args.host, args.port).start()
        web.callback(server.close)
        print(f"{server.url}，{'沙盒：合成的一杯，离线规则代答，关掉就忘' if args.sandbox else '只读跟随吧台的秤，dry-run'}。Ctrl-C 退出", flush=True)
        if args.host not in ("127.0.0.1", "localhost"):
            print("注意：没有登录，同一个网络里的人都能看和点")
        if args.sandbox:
            threading.Event().wait()  # until BusyLock turns a signal into the exit
        scale = StatusPoller()
        run_live(get_provider("map" if os.environ.get("MAP_API_KEY") else "none"), stop=lambda: False, scale=scale, bar=scale, typed=console.typed,
                 store=store, on_brew=_recorder(True), on_view=console.publish)
    return 0


def export_submission(args: argparse.Namespace) -> int:
    with closing(BrewStore(DB if DB.exists() else ":memory:")) as store:
        found = submission.build(store)
    text = json.dumps(found, ensure_ascii=False, indent=2) + "\n" if args.out and args.out.suffix == ".json" else found["markdown"]
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(text, encoding="utf-8")
        print(f"写入 {args.out}。提交前还缺：{'；'.join(found['missing'])}")
    else:
        print(text, end="")
    return 0


def warm_tts(args: argparse.Namespace) -> int:
    speaker = Speaker(None if args.dry_run else get_provider("map"), silent=True)
    ready = 0
    for text, level in FIXED_LINES:
        kept = speaker.fetch(text, level)  # without a provider it only looks
        ready += kept
        print(f"[{'有' if kept else '无'}] {text}")
    print(f"{ready}/{len(FIXED_LINES)} 句在 {speaker.folder}" + ("，dry-run 只看缓存，没有联网" if args.dry_run else ""))
    return 0 if args.dry_run or ready == len(FIXED_LINES) else 1


def serve_tools(args: argparse.Namespace) -> int:
    if args.merge_config:
        print(json.dumps(o5_config(json.loads(args.merge_config.read_text(encoding="utf-8")), args.port), ensure_ascii=False, indent=2))
        return 0
    signal.signal(signal.SIGTERM, lambda number, _: sys.exit(128 + number))  # dying at once would leave the scale's only Bluetooth link taken
    scale, bar = _open(args)
    sources = {id(source): source for source in (scale, bar) if source}.values()
    try:
        with closing(BrewStore(DB)) as store, ToolServer(Toolbox(scale=scale, bar=bar, dry_run=args.dry_run, store=store), args.port) as server:
            if store.error:
                print(f"[冲煮记忆] {store.error}")
            for source in sources:
                source.start()
            print(f"http://127.0.0.1:{server.server_port}，{_mode(args)}。Ctrl-C 退出", flush=True)
            server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        for source in sources:
            source.close()
    return 0


# --- arguments -------------------------------------------------------------------------------------

def _roi(text: str) -> tuple:
    try:
        return parse_roi(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="shared-pour-coach", description="分杯 · AI 陪同手冲教练")
    parser.add_argument("--version", action="version", version=__version__)
    commands = parser.add_subparsers(dest="command", required=True)

    def command(name: str, run, text: str) -> argparse.ArgumentParser:
        sub = commands.add_parser(name, help=text, description=text)
        sub.set_defaults(run=run)
        return sub

    def scale_options(sub: argparse.ArgumentParser, default: str) -> None:
        sub.add_argument("--scale", default=default, metavar="ble[:地址]|poll[:URL]|replay:文件|none")
        sub.add_argument("--dry-run", action=argparse.BooleanOptionalAction, default=True,
                         help=f"默认只记录。--no-dry-run 允许停表和去皮；写线上笔记还要再设环境变量 {sync.SWITCH}=1")

    sub = command("doctor", doctor, "看这台机器有哪些硬件和模型可用")
    sub.add_argument("--check-models", action="store_true", help="联网核对配置的模型 ID，需要 MAP_API_KEY")

    sub = command("replay", replay, "离线回放一杯，打印教练说了什么")
    sub.add_argument("file", type=Path, nargs="?", default=DEMO, help="默认是仓库里的示例")
    sub.add_argument("--provider", choices=("offline", "map", "none"), default="offline", help="none 是只有秤和计时器的对照组")
    sub.add_argument("--audit", type=Path, metavar="文件", help="把审计记录存成 JSON")
    sub.add_argument("--hud", type=Path, metavar="目录", help="每句提示存一张 640×480 截图")

    sub = command("eval", evaluate, "跑合成场景评测，更新 eval/benchmark_result.json")
    sub.add_argument("--only", metavar="场景", help="只跑一个，打印时间线，不写文件")
    sub.add_argument("--output", type=Path, metavar="文件")

    sub = command("render-hud", render_hud, "画出五个阶段的 640×480 界面")
    sub.add_argument("--out", type=Path, default=RUNS / "hud", metavar="目录")
    sub.add_argument("--replay", type=Path, default=DEMO, metavar="文件")
    sub.add_argument("--format", nargs="+", choices=("svg", "ppm", "png"), default=["svg", "ppm", "png"])

    sub = command("fetch-status", fetch_status, "读一次吧台状态接口（只读）")
    sub.add_argument("--url", default=None)

    sub = command("live", live, "真实冲煮")
    scale_options(sub, "poll")
    sub.add_argument("--provider", choices=("map", "offline", "none"), default="map", help="offline 只认合成画面；none 只看秤和时间")
    sub.add_argument("--camera", default="auto", metavar="auto|maix|/dev/video0|0|replay:文件|none")
    sub.add_argument("--roi", type=_roi, default="0,0,1,1", metavar="x,y,w,h", help="滤杯在画面里的位置，用 0 到 1 的比例")
    sub.add_argument("--display", default="auto", metavar="auto|none|fb|目录")
    sub.add_argument("--speaker", choices=("auto", "log"), default="auto")
    sub.add_argument("--mic", choices=("none", "touch", "keyword"), default="none")
    sub.add_argument("--keys", action="store_true", help="开发用：在终端里打 start、scan、next、cancel、listen（对着麦克风说）或一句话")
    sub.add_argument("--web", type=int, nargs="?", const=WEB_PORT, metavar="端口", help=f"同时开本机网页控制台，默认端口 {WEB_PORT}，只听 127.0.0.1")

    sub = command("serve-web", serve_web, "本机网页控制台。不加 --sandbox 就只读跟随吧台的秤，和 live 二选一")
    sub.add_argument("--host", default="127.0.0.1")
    sub.add_argument("--port", type=int, default=WEB_PORT)
    sub.add_argument("--sandbox", action="store_true", help="没有硬件也能点着玩：合成的一杯，离线规则代答")

    sub = command("export-submission", export_submission, "导出火种计划 S2 提交材料的四段文字，不含 Key 和个人信息")
    sub.add_argument("--out", type=Path, metavar="文件", help="默认打印 Markdown；文件名以 .json 结尾就存成 JSON")

    sub = command("warm-tts", warm_tts, f"用 VoxCPM2 提前合成 {len(FIXED_LINES)} 句固定提示，冲煮时直接播放")
    sub.add_argument("--dry-run", action="store_true", help="只看缓存里有哪几句，不联网")

    sub = command("serve-tools", serve_tools, "给 O5 Harness 用的本机工具服务")
    scale_options(sub, "ble")
    sub.add_argument("--port", type=int, default=PORT)
    sub.add_argument("--merge-config", type=Path, metavar="文件", help="把工具和人设并进这份 Harness 配置，打印后退出")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    with suppress(AttributeError):  # a test may have put something simpler in its place
        sys.stdout.reconfigure(line_buffering=True)  # a log file then shows what happens now, not 8 KB later
    try:
        return args.run(args)
    except RuntimeError as e:
        raise SystemExit(str(e)) from None
    except (OSError, ValueError) as e:
        raise SystemExit(f"{type(e).__name__}: {e}") from None
