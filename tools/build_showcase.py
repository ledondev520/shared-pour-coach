"""Write docs/sample/index.html and docs/hud/*.svg from the replayed demo cup and the stored benchmark.

    python3 tools/build_showcase.py

Nothing on the page is typed in by hand except the sentences that explain a rule, so it changes only when
the code, the demo recording or the benchmark does. tests/ and tools/check_demo.py fail when it is out of date.
"""
from __future__ import annotations

import base64
import hashlib
import json
import re
import sys
import zlib
from collections import Counter
from html import escape
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "eval")]

from benchmark import RESULT, SYSTEMS, faults, rows  # noqa: E402

from shared_pour_coach import __version__  # noqa: E402
from shared_pour_coach.cli import DEMO, screens  # noqa: E402
from shared_pour_coach.evidence import REASONS, explain, looked, summary  # noqa: E402
from shared_pour_coach.hal.board import gesture  # noqa: E402
from shared_pour_coach.hal.camera import replay_frame  # noqa: E402
from shared_pour_coach.hal.display import FLOW_BAND, bed_line, clock, layout, stdlib_measure, to_svg, touch_buttons  # noqa: E402
from shared_pour_coach.hal.pixels import read_ppm  # noqa: E402
from shared_pour_coach.hal.scale import load_replay  # noqa: E402
from shared_pour_coach.models import BedReport, Phase  # noqa: E402
from shared_pour_coach.providers.minicpm_openai import MODELS  # noqa: E402
from shared_pour_coach.providers.offline import OfflineProvider  # noqa: E402
from shared_pour_coach.recipe import default_recipe  # noqa: E402
from shared_pour_coach.session import FIXED_LINES, run_replay  # noqa: E402
from shared_pour_coach.store import BrewStore  # noqa: E402

PAGE, HUD = ROOT / "docs/sample/index.html", ROOT / "docs/hud"
OPEN_AT = "wall_pour"  # the moment the page shows first: only the camera could have caught it
PHASES = {Phase.IDLE: "待机", Phase.BEAN_SCAN: "扫豆袋", Phase.PREP_DOSE: "称粉", Phase.BREWING: "冲煮", Phase.POST_BREW_REVIEW: "复盘"}

# Per cue: which model role was behind it, and the rule that let it through.
RULES = {
    "scan_start": ("", "点了屏幕上的“扫豆袋”。"),
    "scan_retry": ("ocr", "图太糊。置信度低于 0.6 就不采用，请对方靠近。"),
    "bean": ("ocr", "豆名和处理法都认出来了。日晒豆的默认水温从 92 度改成 90 度。"),
    "dose": ("", "读数稳住 1.2 秒就锁定粉量，水量按 1:16 算。"),
    "stage": ("", "下一段快到了，按配方和秤上的计时提前说。"),
    "near": ("", "照现在的流速，2 秒后就到目标。"),
    "answer": ("omni", "问的是画面里的事，所以连同当时的画面一起问模型。"),
    "wall_pour": ("vision", "连续两张图都看到水流冲到滤纸，秤也确认正在注水，才开口。光看秤，这一段完全正常。"),
    "adjusted": ("router", "听懂了是改水量。新水量在允许的范围内，才改配方。"),
    "hold": ("vision", "按计时该注下一段了，但刚看到的液面还高，所以往后推。"),
    "drain": ("", "总水量到了，水流也停了。"),
    "drained": ("vision", "连续两张图都看到液面很低。秤分不出滴完没有。"),
    "review": ("", "秤上的计时停了。"),
    "ask_taste": ("bed", "粉床已经看过。接下来问口感，因为画面尝不出味道。"),
    "result": ("router", "口感偏酸，加上冲过滤纸，合成一条建议：研磨和注水各最多改一处。"),
}
MISTAKES = {"flow_fast": "流速过快", "overpour": "注多了", "late": "注晚了", "scale_lost": "秤断开", "wall_pour": "水流冲到滤纸", "slurry_high": "液面太高",
            "channeling": "粉床冲出坑", "bloom_dry": "有干粉", "bloom_weak": "鼓泡弱"}
IMAGE_ROLES = ("ocr", "vision", "omni", "bed")
SKILLS = {"advice": "下一杯建议", "answer": "画面问答", "bed": "粉床观察", "command": "语音指令",
          "decision": "推迟决策", "fallback": "异常兜底", "ocr": "豆袋识别", "review": "复盘评分", "taste": "口感收集"}
GROUPS = {"normal": "常规冲煮", "flow": "流速与注水", "wall": "冲壁与高液面", "hard": "困难视觉",
          "bloom": "闷蒸状态", "view": "遮挡与故障", "scale": "秤异常", "label": "豆袋识别",
          "bed": "粉床复盘", "voice": "语音交互"}
LEVELS = {"high": 442, "ok": 468, "low": 494}  # y of the three slurry levels in the chart
WIDTH, LEFT, RIGHT, SPAN_S = 960, 64, 944, 140


def table(head: tuple, body: list, kind: str, caption: str = "") -> str:
    """Cells are HTML already; the first one of each row names it."""
    lines = [f'<table class="{kind}">'] + ([f"<caption>{caption}</caption>"] if caption else [])
    lines.append("<thead><tr>" + "".join(f'<th scope="col">{cell}</th>' for cell in head) + "</tr></thead><tbody>")
    lines += [f'<tr><th scope="row">{row[0]}</th>' + "".join(f"<td>{cell}</td>" for cell in row[1:]) + "</tr>" for row in body]
    return "\n".join(lines + ["</tbody></table>"])


def reason_html(reason: str) -> str:
    label = REASONS.get(reason, reason)
    return f"{escape(label)}（<code>{escape(reason)}</code>）" if label != reason else f"<code>{escape(reason)}</code>"


class Cup:
    """The demo cup, replayed with the full coach and with the scale-only baseline."""

    def __init__(self) -> None:
        self.records, self.moments, self.baseline_moments = load_replay(DEMO), [], []

        def watch(now: int, engine, cues: list) -> None:
            for cue in cues:
                self.moments.append((cue, engine.phase, layout(engine.view(now), measure=stdlib_measure)))

        def watch_baseline(now: int, engine, cues: list) -> None:
            for cue in cues:
                self.baseline_moments.append((cue, engine.phase))

        def watch_again(now: int, engine, cues: list) -> None:
            for cue in cues:
                if cue.code == "bean":
                    self.again = (cue, layout(engine.view(now), measure=stdlib_measure))

        memory = BrewStore(clock=lambda: 0.0)
        self.audit = run_replay(self.records, OfflineProvider(), session="demo", folder=DEMO.parent, store=memory, on_tick=watch).completed[0]
        run_replay(self.records, OfflineProvider(), session="demo", folder=DEMO.parent, store=memory, on_tick=watch_again)
        memory.close()
        self.baseline_audit = run_replay(self.records, None, session="demo-baseline", folder=DEMO.parent, on_tick=watch_baseline).completed[0]
        self.baseline_by_t: dict[int, list] = {}
        for cue, phase in self.baseline_moments:
            self.baseline_by_t.setdefault(cue.t_ms, []).append((cue, phase))
        self.said = {v["t_ms"]: v["text"] for v in self.audit["voice"]}
        first = next(c for c in self.audit["cues"] if c["code"] == "stage")
        self.start_ms = first["t_ms"] - first["timer_ms"]
        self.end_s = self.audit["brew"]["timer_ms"] / 1000

    def brew_s(self, t_ms: int) -> float | None:
        s = (t_ms - self.start_ms) / 1000
        return round(s, 1) if 0 <= s < self.end_s else None

    def number(self, code: str) -> int:
        """The first moment with this cue."""
        return next(i for i, (cue, *_) in enumerate(self.moments) if cue.code == code)

    def call_behind(self, cue) -> dict | None:
        role = RULES[cue.code][0]
        return next((c for c in reversed(self.audit["model_calls"]) if c["role"] == role and c["t_ms"] + c["latency_ms"] <= cue.t_ms), None)

    def picture(self, t_ms: int) -> str:
        """The synthetic picture that was newest at that moment."""
        record = next(r for r in reversed(self.records) if "frame" in r and r["t"] <= t_ms)
        png = read_ppm(replay_frame(record["frame"], t_ms, DEMO.parent).data).png()
        return f'<img alt="当时送给模型的合成画面" src="data:image/png;base64,{base64.b64encode(png).decode()}">'

    # --- parts of the page

    def jump(self, code: str, label: str) -> str:
        return f'<a href="#hud" data-show="{self.number(code)}">{escape(label)}</a>'

    def matrix(self, result: dict) -> str:
        """The organisers' own words, and for each what this page can show for it."""
        calls, coach, gate = explain(self.audit), result["summary"]["coach"], self.audit["vision_gate"]
        checks = [sum(skill[key] for skill in coach["skills"].values()) for key in ("passed", "total")]
        offline, device = '<span class="proof">离线可查</span> ', '<span class="proof todo">还要真机</span> '

        def see(*links: str) -> str:
            return " · ".join(links)

        def to(section: str, label: str) -> str:
            return f'<a href="#{section}">{label}</a>'

        head = ("评审条目", "这里怎么做", "点开看", "证明到哪一步")
        return table(head, [
            ("硬件参与<br><q>硬件参与，模型贡献明确</q>", "松果 CAM 看、听、说，屏幕还能点。BOOKOO 秤给出重量和流速。秤和画面对得上，教练才开口。",
             see(to("gallery", "五个界面和触摸区"), to("curves", "秤和画面的曲线")), device + "驱动代码写好了，只对过模拟接口"),
            ("模型实质改变动作<br><q>模型的输出须参与后续行动或结果判断</q>",
             f"{len(calls)} 次模型调用里，{sum(bool(c['changed']) for c in calls)} 次改变了教练的动作：叫回水流、推迟注水、改水量、给收尾扣分。",
             see(self.jump("wall_pour", "叫回水流"), self.jump("hold", "推迟注水"), self.jump("adjusted", "改水量"), self.jump("ask_taste", "看粉床")), offline + "模型由固定规则代答"),
            ("场景可验证<br><q>场景具体，任务结果可验证</q>", f"一杯手冲，从扫豆袋到下一杯怎么改，每一步都有秤的读数。同一支豆子再扫一次，教练先说“{escape(self.again[0].text)}”。",
             see(self.jump("result", "这一杯的结论"), to("again", "下一杯的开场"), to("curves", "每秒的读数")), offline + "秤和画面是合成的"),
            ("过程可复现<br><q>过程可查，材料可复现</q>", "一条命令重跑单元测试、这一杯、全部评测，再核对这一页。每句话是哪次调用引起的，都有记录。",
             see(to("check", "自己跑一遍"), to("numbers", "全部模型调用"), to("benchmark", "评测")), offline + "不用 Key，不用联网"),
            ("实机边界声明<br><q>作品数据请确保真实、原创或已获得合法授权</q>", "合成的数据写明是合成的，规则代答的地方写明是代答。没指出来的错误也列出来。",
             see(to("limits", "这一页不能证明什么"), to("faults", "没做到的")), device + "实机视频和真实模型的审计记录还没有"),
        ], "wide matrix", "基础验收") + table(head, [
            ("模型相关性", f"{len(set(MODELS.values()))} 个模型各管一件事，从认豆袋到开口说话。", to("models", "哪一步用哪个模型"), offline + "实机上换成真实模型"),
            ("案例成熟度与质量", f"{result['scenario_count']} 个合成场景，功能检查 {checks[0]}/{checks[1]}，{coach['problem_cues']} 次纠错里误报 {coach['false_alarms']} 次。",
             see(to("benchmark", "和只有秤的教练比"), to("faults", "没做到的")), offline + "不是识别准确率"),
            ("传播价值", "这一页打开就能点。装了 Python，还能在本机网页里自己冲一杯。", see(to("cup", "点一杯看看"), to("check", "打开网页沙盒")), device + "实机视频还没拍"),
            ("案例创新性", f"{gate['frames']} 帧画面只送出 {sum(gate['calls'].values())} 帧，该看的时候才看。上一杯的口感和粉床，会改下一杯的开场。",
             see(to("curves", "什么时候看画面"), to("again", "跨杯记忆")), offline + "两杯都是回放"),
        ], "wide matrix", "正式评审的四个维度")

    def gallery(self, found: dict[str, list]) -> str:
        """The files in docs/hud/, with what a finger does on each. Dashed lines mark the buttons and are not on the real screen."""
        taps = {"start": "开始", "next": "下一步", "": "没有反应"}
        holds = {"scan": "扫豆袋", "next": "提前结束，进入复盘", "cancel": "取消"}
        notes = {Phase.BREWING: "上方的标记说明画面这一刻起了什么作用。注水时没有按钮，免得溅水误触。", Phase.POST_BREW_REVIEW: "点一下口感，当场重算下一杯的建议，并存进本机。"}

        def figure(title: str, phase: Phase, ops: list, note: str, name: str = "") -> str:
            buttons = touch_buttons(phase)
            zones = "".join(f'<rect class="zone" x="{b.x - 5}" y="{b.y - 5}" width="{b.w + 10}" height="{b.h + 10}" rx="16"/>' for b in buttons)
            touch = (f"按钮：{'、'.join(b.text for b in buttons)}。" if buttons else "") + f"别处点一下：{taps[gesture(phase, 0, False, False)]}。长按：{holds[gesture(phase, 0, True, False)]}。"
            return (f'<figure{name}><div role="img" aria-label="屏幕：{title}">{to_svg(ops).replace("</svg>", zones + "</svg>")}</div>'
                    f'<figcaption><strong>{title}</strong>{touch}{note}</figcaption></figure>')

        return "\n".join([figure(f"{i} {PHASES[phase]}", phase, ops, notes.get(phase, "")) for i, (phase, ops) in enumerate(zip(Phase, found.values()), 1)]
                         + [figure("同一支豆子，下一杯", Phase.BEAN_SCAN, self.again[1], "扫完豆袋，先说上次该改什么。", ' id="again"')])

    def screens(self) -> str:
        opened = self.number(OPEN_AT)
        return "\n".join(f'<div role="img" aria-label="屏幕：{escape(cue.text)}" data-moment="{i}"{"" if i == opened else " hidden"}>{to_svg(ops)}</div>'
                         for i, (cue, _, ops) in enumerate(self.moments))

    def answered(self, call: dict) -> list[tuple[str, str]]:
        role, result = call["role"], call["result"]
        sure = f"，置信度 {result.get('confidence', 0):.2f}"
        if role == "ocr":
            return [("认出", (f"{result['name']}，{result['process']}" if result.get("name") else "什么都没认出来") + sure)]
        if role == "vision":
            return [("看到", looked(result) + sure)]
        if role == "bed":
            return [("看到", bed_line(BedReport(**result)) + sure)]
        if role == "omni":
            return [("听到", f"“{result['said']}”"), ("回答", result["text"])]
        return [("听到", f"“{result.get('raw') or self.said[call['t_ms']]}”")]

    def baseline_diff_for(self, cue) -> tuple[str, bool, str]:
        """What the scale-only baseline (provider=None) did at or near this coach moment."""
        base = self.baseline_audit
        same_t = self.baseline_by_t.get(cue.t_ms, [])
        if same_t:
            b_cue, _ = same_t[0]
            if b_cue.code == cue.code and b_cue.text == cue.text:
                return "一致", False, f"同一时刻给出相同提示：“{b_cue.text}”。"
            if cue.code == "hold":
                held_s = self.audit["brew"]["held_ms"] / 1000
                b_held_s = base["brew"]["held_ms"] / 1000
                return "分歧", True, (f"同一时刻（{cue.t_ms} ms）直接播报：“{b_cue.text}”，推迟 {b_held_s:.1f} 秒；"
                                      f"多模态教练因液面高推迟了 {held_s:.1f} 秒。")
            if cue.code == "review":
                return "分歧", True, f"同一时刻仅提示：“{b_cue.text}”，不检查粉床。"
            if cue.code == "ask_taste":
                return "分歧", True, f"同一时刻直接结束复盘：“{b_cue.text}”，既不看粉床也不问口感。"
            return "分歧", True, f"同一时刻提示：“{b_cue.text}”。"

        b_water, c_water = base["recipe"]["water_g"], self.audit["recipe"]["water_g"]
        if cue.code in ("scan_start", "scan_retry"):
            return "分歧", True, f"无动作：仅秤基线不扫豆袋，沿用默认水温 {base['recipe']['temp_c']}。"
        if cue.code == "bean":
            return "分歧", True, f"无动作：未识别豆袋，水温保持默认 {base['recipe']['temp_c']}（教练按日晒豆改为 {self.audit['recipe']['temp_c']}）。"
        if cue.code == "answer":
            return "分歧", True, "无动作：没有语音问答，也看不到粉床鼓泡。"
        if cue.code == "wall_pour":
            return "漏报", True, f"无提示：秤上流速每秒 {cue.evidence['flow_gps']:.1f} 克看似正常，没有画面就发现不了水流冲到滤纸。"
        if cue.code == "adjusted":
            return "分歧", True, f"无动作：听不见语音指令，目标水量保持 {b_water:.1f} 克（教练已改为 {c_water:.0f} 克）。"
        if cue.code == "stage":
            b_stage = next((c for c, _ in reversed(self.baseline_moments) if c.code == "stage"), None)
            at = f" {clock(self.brew_s(b_stage.t_ms))}（{b_stage.t_ms} ms）" if b_stage else ""
            return "分歧", True, f"无动作：基线早在{at}就按 {b_water:.1f} 克播报了“{b_stage.text}”（0.0 秒推迟）。"
        if cue.code in ("near", "drain"):
            return "分歧", True, f"无动作：基线目标水量仍为 {b_water:.1f} 克，此时未触达它的收水阈值。"
        if cue.code == "drained":
            return "漏报", True, "无提示：仅靠秤分不出是否滴完（未记录滴干时间）。"
        if cue.code == "result":
            b_res = next((c for c, _ in self.baseline_moments if c.code == "result"), None)
            earlier = f"早在 {b_res.t_ms / 1000:.1f} 秒给出结论：" if b_res else "最终结论："
            return "分歧", True, f"{earlier}“{base['next_cup']}”（未发现冲壁与口感偏酸，仅按 {base['brew']['water_g']:.1f} 克 vs {b_water:.1f} 克扣分）。"
        return "分歧", True, "无动作：该提示依赖画面或语音。"

    def baseline_summary(self) -> str:
        """Compact side-by-side summary of the 19-moment coach vs 8-moment scale-only baseline."""
        coach, base = self.audit, self.baseline_audit
        wall_i, jump = self.number("wall_pour"), self.jump
        b_stage3 = next(c for c, _ in reversed(self.baseline_moments) if c.code == "stage")

        rows_data = [
            ("总提示数", f"{len(self.moments)} 句", f"{len(self.baseline_moments)} 句", "多出扫豆袋、画面纠错、语音交互与复盘"),
            ("豆袋与水温", f"{coach['bean']['name']}（{coach['bean']['process']}），{coach['recipe']['temp_c']}", f"未扫豆袋，默认 {base['recipe']['temp_c']}", jump("bean", "看扫豆袋")),
            ("目标水量", f"{coach['recipe']['water_g']:.0f} g（语音修改）", f"{base['recipe']['water_g']:.1f} g（未响应语音）", jump("adjusted", "看改水量")),
            ("冲壁检测", f"{clock(self.brew_s(self.moments[wall_i][0].t_ms))} 指出水流冲壁", "漏报（无提示）", jump("wall_pour", "看冲壁")),
            ("第 3 段推迟", f"推迟 {coach['brew']['held_ms'] / 1000:.1f} 秒（液面还高）",
             f"{base['brew']['held_ms'] / 1000:.1f} 秒（{clock(self.brew_s(b_stage3.t_ms))} / {b_stage3.t_ms} ms 直接催注）", jump("hold", "看推迟")),
            ("滴干判断", f"{clock(coach['brew']['drained_s'])} 识别滴完", "未检测", jump("drained", "看滴干")),
            ("下一杯建议", coach["next_cup"], base["next_cup"], jump("result", "看建议")),
        ]
        body = [(escape(k), escape(c), escape(b), note) for k, c, b, note in rows_data]
        return ('<div class="card baseline-summary base-only">'
                '<h3>同一杯回放对照：多模态教练 vs 仅秤基线（provider=None）</h3>'
                '<div class="scroll">' + table(("关键差异", "多模态教练", "仅秤基线", "定位"), body, "diff-table") + '</div></div>')

    def why(self) -> str:
        opened, out = self.number(OPEN_AT), []
        for i, (cue, *_) in enumerate(self.moments):
            facts, call = [], self.call_behind(cue)
            if "weight_g" in cue.evidence:
                facts.append(("秤", f"{cue.evidence['weight_g']:.0f} 克，每秒 {max(0.0, cue.evidence['flow_gps']):.1f} 克"))
            if call:
                facts += self.answered(call) + [
                    ("触发原因", reason_html(call["reason"])),
                    ("模拟延迟", f"{call['latency_ms']} ms（离线模拟值）"),
                    ("真机上由", f"<code>{MODELS[call['role']]}</code> 判断，这里由规则代答"),
                ]
            image = self.picture(call["t_ms"]) if call and call["role"] in IMAGE_ROLES else ""
            listed = "".join(f"<dt>{name}</dt><dd>{text if '<code>' in text else escape(text)}</dd>" for name, text in facts)
            badge, diverged, detail = self.baseline_diff_for(cue)
            diff_box = (f'<div class="baseline-diff base-only{" diverged" if diverged else ""}">'
                        f'<span class="diff-tag">{escape(badge)}</span>'
                        f'<strong>仅秤基线：</strong>{escape(detail)}</div>')
            out.append(f'<div data-moment="{i}"{"" if i == opened else " hidden"}>{image}<p>{RULES[cue.code][1]}</p>'
                       + (f"<dl>{listed}</dl>" if facts else "") + diff_box + "</div>")
        return "\n".join(out)

    def cues(self) -> str:
        opened, out, last = self.number(OPEN_AT), [], None
        for i, (cue, phase, _) in enumerate(self.moments):
            if phase is not last:
                out.append(("</ol>" if last else "") + f"<h3>{PHASES[phase]}</h3><ol>")
                last = phase
            s = self.brew_s(cue.t_ms)
            _, diverged, _ = self.baseline_diff_for(cue)
            tags = ('<span class="warn">提醒</span>' if cue.level != "info" else "") + ('<span class="diff-dot base-only" title="与仅秤基线不同">差异</span>' if diverged else "")
            out.append(f'<li><button type="button" data-show="{i}" aria-pressed="{"true" if i == opened else "false"}"><time>{clock(s) if s is not None else ""}</time>'
                       f'<span>{escape(cue.text)}</span><span class="tags">{tags}</span></button></li>')
        return "\n".join(out + ["</ol>"])

    def points(self) -> list[tuple[float, float, float]]:
        return [(t / 1000, w / 100, max(0, f) / 100) for t, w, f in self.audit["brew"]["points"]]

    def looks(self) -> list[tuple[float, str, dict]]:
        return [(self.brew_s(c["t_ms"]), c["reason"], c["result"]) for c in self.audit["model_calls"] if c["role"] == "vision"]

    def chart(self) -> str:
        """Four lanes on one time axis: what was said, water, flow, and the slurry as the camera saw it."""
        def x(s: float) -> float:
            return LEFT + (RIGHT - LEFT) * s / SPAN_S

        def text(at_x: float, y: float, words: str, anchor: str = "start", kind: str = "") -> str:
            return f'<text x="{at_x:.0f}" y="{y:.0f}" text-anchor="{anchor}"' + (f' class="{kind}"' if kind else "") + f">{escape(words)}</text>"

        def line(y: float, kind: str) -> str:
            return f'<line class="{kind}" x1="{LEFT}" x2="{RIGHT}" y1="{y:.1f}" y2="{y:.1f}"/>'

        def grams(g: float) -> float:
            return 258 - 170 * g / 250

        def flow(f: float) -> float:
            return 390 - 80 * f / 7

        def trace(index: int, y) -> str:
            return " ".join(f"{x(p[0]):.1f},{y(p[index]):.1f}" for p in points)

        points, low, high = self.points(), *FLOW_BAND
        out = [f'<svg id="plot" viewBox="0 0 {WIDTH} 546" role="group" aria-label="冲煮曲线与提示时间轴">',
               f'<rect id="plot-scrubber" class="scrubber" x="{LEFT}" y="26" width="{RIGHT - LEFT}" height="486" tabindex="0" role="slider" '
               f'aria-label="冲煮时间，用左右方向键移动" aria-valuemin="0" aria-valuemax="{points[-1][0]:.1f}" aria-valuenow="0" aria-valuetext="{clock(0)}"/>']
        out += [text(LEFT, 14, "教练开口", kind="name"), text(RIGHT, 14, "● 多模态教练  ◆ 仅秤基线", "end", kind="base-only"),
                text(LEFT, 76, "注水量（克）", kind="name"), text(LEFT, 298, "流速（克/秒）", kind="name"),
                text(LEFT, 428, "画面里的液面", kind="name")]
        for ticks, y in (((0, 100, 200), grams), ((0, 3, 6), flow)):
            for value in ticks:
                out += [line(y(value), "grid"), text(LEFT - 10, y(value) + 4, str(value), "end")]
        out.append(f'<rect class="band" x="{LEFT}" width="{RIGHT - LEFT}" y="{flow(high):.1f}" height="{flow(low) - flow(high):.1f}"/>')
        out.append(text(RIGHT, flow(high) + 16, f"每秒 {low:g} 到 {high:g} 克最稳", "end"))
        for level, y in LEVELS.items():
            out += [line(y, "grid"), text(LEFT - 10, y + 4, {"high": "高", "ok": "正常", "low": "低"}[level], "end")]
        for stage in self.audit["recipe"]["stages"]:
            out += [line(grams(stage["target_g"]), "target"), text(RIGHT, grams(stage["target_g"]) - 7, f"{stage['label']} {stage['target_g']:.0f} 克", "end")]
        out += [text(x(s), 532, clock(s), "middle") for s in range(0, SPAN_S + 1, 20)]
        out.append(f'<polygon class="wash" points="{x(points[0][0]):.1f},{grams(0):.1f} {trace(1, grams)} {x(points[-1][0]):.1f},{grams(0):.1f}"/>')
        out += [f'<polyline class="water" points="{trace(index, y)}"/>' for index, y in ((1, grams), (2, flow))]
        out.append(f'<line id="cursor" y1="26" y2="512" transform="translate({x(self.brew_s(self.moments[self.number(OPEN_AT)][0].t_ms)):.1f} 0)"/>')
        out.append('<line id="hair" y1="26" y2="512" style="display: none"/>')
        for s, _, seen in self.looks():
            out.append(f'<circle class="saw" cx="{x(s):.1f}" cy="{LEVELS[seen["slurry"]]}" r="5"/>')
            if seen["pour"] == "wall":
                out.append(f'<circle class="wall" cx="{x(s):.1f}" cy="{LEVELS[seen["slurry"]]}" r="9"/>')
        wall_s = [s for s, _, seen in self.looks() if seen["pour"] == "wall"]
        high_s = [s for s, _, seen in self.looks() if seen["slurry"] == "high"]
        out.append(text(x(wall_s[-1]) + 14, LEVELS["ok"] - 8, "带圈：水流冲到滤纸", kind="note"))
        out.append(text(x(high_s[-1]) + 12, LEVELS["high"] + 4, f"液面还高，第 3 段推迟 {self.audit['brew']['held_ms'] / 1000:.1f} 秒", kind="note"))
        for i, (cue, phase, _) in enumerate(self.moments):
            s = self.brew_s(cue.t_ms)
            if s is not None:
                label = f"{clock(s)} {cue.text}"
                out.append(f'<circle class="cue{"" if cue.level == "info" else " alert"}" cx="{x(s):.1f}" cy="36" r="5"/>')
                out.append(f'<circle class="hit" cx="{x(s):.1f}" cy="36" r="12" data-show="{i}" tabindex="0" role="button" aria-label="{escape(label)}"/>')
        for cue, _ in self.baseline_moments:
            s = self.brew_s(cue.t_ms)
            if s is not None:
                cx = x(s)
                out.append(f'<polygon class="base-cue base-only" points="{cx:.1f},49 {cx + 5:.1f},54 {cx:.1f},59 {cx - 5:.1f},54"><title>仅秤基线 {clock(s)}：{escape(cue.text)}</title></polygon>')
        b_stage3 = next(c for c, _ in reversed(self.baseline_moments) if c.code == "stage")
        bs3 = self.brew_s(b_stage3.t_ms)
        if bs3 is not None:
            out.append(text(x(bs3) + 10, 58, f"基线 {clock(bs3)} 直接催第 3 段（0 秒推迟）", kind="note base-only"))
        return "\n".join(out + ["</svg>"])

    def call_when(self, call: dict) -> str:
        s = self.brew_s(call["t_ms"])
        if s is not None:
            return clock(s)
        phase = "扫豆袋" if call["t_ms"] < self.start_ms else "复盘"
        return f"{phase} {call['t_ms'] / 1000:.1f}s"

    def numbers(self) -> str:
        gate, suppressed, all_calls = self.audit["vision_gate"], self.audit.get("suppressed", {}), self.audit["model_calls"]
        sent_vision, rejected_total = sum(gate["calls"].values()), sum(gate["rejected"].values())
        rejected_parts = "，".join(f"<code>{escape(k)}: {v}</code>" for k, v in gate["rejected"].items())
        suppressed_parts = "，".join(f"<code>{escape(k)}: {v}</code>" for k, v in suppressed.items()) or "无"
        role_counts = Counter(c["role"] for c in all_calls)
        role_parts = "，".join(f"<code>{escape(r)}: {role_counts[r]}</code>" for r in ("vision", "router", "ocr", "omni", "bed") if role_counts[r])
        telemetry = (
            '<dl class="telemetry">'
            f'<dt>相机画面</dt><dd>共 {gate["frames"]} 帧，视觉闸门送出 {sent_vision} 帧，拦截 {rejected_total} 帧（{rejected_parts}）</dd>'
            f'<dt>抑制提示</dt><dd>共 {sum(suppressed.values())} 次（{suppressed_parts}）</dd>'
            f'<dt>模型调用</dt><dd>共 {len(all_calls)} 次（{role_parts}；表中延迟均为离线模拟值）</dd>'
            '</dl>'
        )
        trace = [(clock(s), f"{g:.1f}", f"{f:.1f}") for s, g, f in self.points()]
        calls = [(
            escape(self.call_when(c)),
            f"<code>{escape(c['role'])}</code>",
            reason_html(c["reason"]),
            escape(summary(c, self.said)),
            f"{c['result']['confidence']:.2f}" if "confidence" in c["result"] else "—",
            f"{c['latency_ms']} ms",
        ) for c in all_calls]
        return (telemetry
                + '<div class="numbers"><div tabindex="0">' + table(("时间", "注水量，克", "流速，克/秒"), trace, "", "秤，每秒一行")
                + '</div><div tabindex="0">' + table(("时间/阶段", "角色", "触发原因", "输出摘要", "置信度", "模拟延迟"), calls, "calls",
                                                    f"全部 {len(calls)} 次模型调用（延迟均为离线模拟值）") + "</div></div>")

    def story(self) -> str:
        cue = self.moments[self.number(OPEN_AT)][0]
        return (f"{clock(self.brew_s(cue.t_ms))} 秤上的水流是每秒 {cue.evidence['flow_gps']:.1f} 克，挑不出毛病，画面里水却冲到了滤纸上。"
                f"后来第 3 段该注时，画面里的液面还高，教练让它等了 {self.audit['brew']['held_ms'] / 1000:.1f} 秒。")

    def models(self) -> str:
        audit, gate = self.audit, self.audit["vision_gate"]
        said = [f"“{text}”" for text in self.said.values()]
        before = default_recipe().water_g / default_recipe().dose_g * audit["dose"]["g"]

        def row(task: str, role: str, given: str, changed: str, code: str = "") -> tuple:
            if code:
                i = self.number(code)
                s = self.brew_s(self.moments[i][0].t_ms)
                link = f'<a href="#hud" data-show="{i}">看 {clock(s) if s is not None else PHASES[self.moments[i][1]]}</a>'
            return task, f"<code>{MODELS[role]}</code>", escape(given), escape(changed), link if code else ""

        return table(("要做的事", "真机上的模型", "它拿到什么，看出什么", "因此改变了什么", "那一刻"), [
            row("认豆袋", "ocr", f"前两张太糊，第三张认出{audit['bean']['name']}，{audit['bean']['process']}", "不用手填豆子，水温按日晒豆改成 90 度", "bean"),
            row("冲煮中看水流", "vision", f"{gate['frames']} 帧里只送出 {sum(gate['calls'].values())} 帧，连续两张看到水流冲到滤纸", "提醒收回中心，稳流扣一分", "wall_pour"),
            row("冲煮中看液面", "vision", "该注第 3 段时，液面还高", f"第 3 段推迟 {audit['brew']['held_ms'] / 1000:.1f} 秒", "hold"),
            row("判断滴完没有", "vision", "连续两张液面很低", f"总时长按 {clock(audit['brew']['drained_s'])} 算，不等人按停", "drained"),
            row("回答提问", "omni", f"{said[0]}，加上当时的画面", self.moments[self.number("answer")][0].text, "answer"),
            row("听懂要求", "router", said[1], f"总水量从 {before:.0f} 克改成 {audit['recipe']['water_g']:.0f} 克", "adjusted"),
            row("冲完看粉床", "bed", bed_line(BedReport(**audit["bed"])), "收尾扣一分", "ask_taste"),
            row("整理口感", "router", said[2], audit["next_cup"], "result"),
            row("说话", "tts", f"{len(FIXED_LINES)} 句固定提示，加上每一段的播报", "提前合成好存在本机，冲煮时不等网络"),
        ], "models")


def shown(item: dict, system: str) -> str:
    """One scenario, one system, in words."""
    result = item[system]
    parts = [f"{c['delay_s']:.1f} 秒后指出{MISTAKES[c['mistake']]}" for c in result["caught"] if c["delay_s"] is not None]
    parts += [f"没指出{MISTAKES[c['mistake']]}" for c in result["caught"] if c["delay_s"] is None]
    if result["false_alarms"]:
        parts.append(f"误报 {len(result['false_alarms'])} 次")
    if drift := result.get("voice_drift"):
        parts.append(f"未听见语音改配方，触发提示 {len(drift)} 次（不计误报）")
    if checks := result.get("checks"):
        parts.append(f"功能检查 {sum(c['ok'] for c in checks)}/{len(checks)}")
    return "，".join(parts) or ("没测" if item["coach"].get("checks") else "没有误报")


def _sensor_kind(item: dict) -> str:
    seen = {c["seen_by"] for c in item["coach"]["caught"]}
    if seen == {"camera", "scale"}:
        return "both"
    if "camera" in seen:
        return "camera"
    if "scale" in seen:
        return "scale"
    return "none"


def _vision_cell(item: dict) -> str:
    vision = item["coach"].get("vision")
    if not vision:
        return "—"
    return f"{sum(vision['calls'].values())} / {vision['frames']}"


def benchmark_parts(result: dict) -> dict[str, str]:
    coach = result["summary"]["coach"]
    gate, skills_map = coach["vision_gate"], coach["skills"]
    missed = [f"{item['title']}（{title}）：{shown(item, system)}" for item in result["scenarios"] for system, title in SYSTEMS.items() if faults(item, system)]
    skill_cards = "".join(
        f'<li><span class="skill-name">{escape(SKILLS.get(name, name))} <code>{escape(name)}</code></span>'
        f'<strong class="skill-score">{v["passed"]}/{v["total"]}</strong></li>'
        for name, v in skills_map.items()
    )
    group_counts: dict[str, int] = {}
    for item in result["scenarios"]:
        group_counts[item["group"]] = group_counts.get(item["group"], 0) + 1
    group_options = ['<option value="all">全部分组（' + str(result["scenario_count"]) + '）</option>'] + [
        f'<option value="{escape(g)}">{escape(GROUPS.get(g, g))} · {escape(g)}（{n}）</option>'
        for g, n in group_counts.items()
    ]
    scenario_rows = []
    for item in result["scenarios"]:
        group = item["group"]
        sensor = _sensor_kind(item)
        has_fault = "1" if (faults(item, "baseline") or faults(item, "coach")) else "0"
        badge = f'<span class="badge group-{escape(group)}">{escape(GROUPS.get(group, group))} <code>{escape(group)}</code></span>'
        scenario_rows.append(
            f'<tr data-group="{escape(group)}" data-sensor="{sensor}" data-fault="{has_fault}">'
            f'<th scope="row">{escape(item["title"])}</th>'
            f'<td>{badge}</td>'
            f'<td class="num">{escape(_vision_cell(item))}</td>'
            f'<td>{escape(shown(item, "baseline"))}</td>'
            f'<td>{escape(shown(item, "coach"))}</td></tr>'
        )
    scenarios_html = (
        '<table class="wide" id="scenario-table">'
        '<thead><tr><th scope="col">场景</th><th scope="col">分组</th><th scope="col">视觉调用（次/帧）</th>'
        + "".join(f'<th scope="col">{escape(title)}</th>' for title in SYSTEMS.values())
        + '</tr></thead><tbody>\n'
        + "\n".join(scenario_rows)
        + '\n</tbody></table>'
    )
    return {
        "result": table(("指标", *SYSTEMS.values()), [tuple(map(escape, row)) for row in rows(result)], "result"),
        "gate": f"{gate['frames']} 帧画面里只送出 {gate['calls']} 帧，占 {gate['share']:.0%}。{len(skills_map)} 项功能检查合计通过 "
                f"{sum(v['passed'] for v in skills_map.values())}/{sum(v['total'] for v in skills_map.values())} 项：",
        "skills": f'<ul class="skills" aria-label="{len(skills_map)} 项功能检查分项结果">{skill_cards}</ul>',
        "faults": "<ul>" + "".join(f"<li>{escape(line)}</li>" for line in missed) + "</ul>",
        "total": str(result["scenario_count"]),
        "group_options": "\n".join(group_options),
        "scenarios": scenarios_html,
    }


def build() -> dict[Path, str]:
    """Every generated file and what it should hold."""
    cup, result = Cup(), json.loads(RESULT.read_text(encoding="utf-8"))
    found = screens(cup.records, DEMO.parent, measure=stdlib_measure)
    opened = cup.number(OPEN_AT)
    moment_meta = []
    for cue, phase, _ in cup.moments:
        s = cup.brew_s(cue.t_ms)
        call = cup.call_behind(cue)
        moment_meta.append({
            "time": clock(s) if s is not None else PHASES[phase],
            "phase": PHASES[phase],
            "text": cue.text,
            "rule": RULES[cue.code][1],
            "model": MODELS[call["role"]] if call else "",
            "hasImage": bool(call and call["role"] in IMAGE_ROLES),
            "alert": cue.level != "info",
        })
    data = {"width": WIDTH, "left": LEFT, "right": RIGHT, "span": SPAN_S, "opened": opened,
            "cues": [cup.brew_s(cue.t_ms) for cue, *_ in cup.moments], "moments": moment_meta,
            "baseline_cues": [{"t_ms": cue.t_ms, "s": cup.brew_s(cue.t_ms), "code": cue.code, "text": cue.text} for cue, _ in cup.baseline_moments],
            "points": [(s, f"{g:.1f}", f"{f:.1f}", clock(s)) for s, g, f in cup.points()], "seen": [(s, f"{clock(s)} 看到{looked(seen)}") for s, _, seen in cup.looks()]}
    parts = {"count": str(len(cup.moments)), "opened_pos": f"{opened + 1} / {len(cup.moments)}",
             "baseline_count": str(len(cup.baseline_moments)), "baseline_summary": cup.baseline_summary(),
             "screens": cup.screens(), "why": cup.why(), "cues": cup.cues(), "story": cup.story(), "chart": cup.chart(),
             "numbers": cup.numbers(), "models": cup.models(), "gallery": cup.gallery(found), "matrix": cup.matrix(result), "version": __version__, "data": json.dumps(data, ensure_ascii=False).replace("<", "\\u003c")}
    parts |= benchmark_parts(result)
    page = Path(__file__).with_name("showcase.html").read_text(encoding="utf-8")
    page = re.sub(r"\{\{(\w+)\}\}", lambda slot: parts[slot[1]], page)
    return {PAGE: page} | {HUD / f"{name}.svg": to_svg(ops) + "\n" for name, ops in found.items()}


def _unpacked(text: str) -> str:
    """Compare pictures by their pixels: two machines may compress the same PNG differently."""
    def digest(found: re.Match) -> str:
        png = base64.b64decode(found[1])  # written by Raster.png: IDAT is always the second chunk
        return hashlib.sha256(zlib.decompress(png[41:41 + int.from_bytes(png[33:37], "big")])).hexdigest()

    return re.sub(r'data:image/png;base64,([^"]+)', digest, text)


def stale() -> list[str]:
    """Generated files that are missing or no longer match the code."""
    return [str(path.relative_to(ROOT)) for path, text in build().items()
            if not path.exists() or _unpacked(path.read_text(encoding="utf-8")) != _unpacked(text)]


if __name__ == "__main__":
    for path, text in build().items():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"{path.relative_to(ROOT)}  {len(text.encode()) / 1024:.0f} KB")
