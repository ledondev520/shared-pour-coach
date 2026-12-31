"""The four texts for the S2 submission form, filled from what this repository can reproduce: the demo cup and the benchmark.

No number here is typed in by hand. The form asks for limits and failures inside its question 12; here they are a text of
their own, to be pasted below the other one.
"""
from __future__ import annotations

import json
import os
import re
from functools import lru_cache
from pathlib import Path

from .engine.fusion import POLICIES
from .evidence import explain
from .hal.scale import load_replay
from .providers import MODELS, get_provider
from .session import DEMO, FIXED_LINES, REPO, run_replay
from .store import FULL, BrewStore

FORM = "https://modelbest.feishu.cn/share/base/form/shrcnmHMTNWMrPKwNVX6mgv4F2b"
SOURCE, SHOWCASE = "https://github.com/ledondev520/shared-pour-coach", "https://ledondev520.github.io/shared-pour-coach/"
RESULT = REPO / "eval/benchmark_result.json"
ROLES = (  # role, what it is given, what its answer changes
    ("ocr", "豆袋照片", "选配方和水温，并翻出这支豆子上一杯的结论"),
    ("vision", "FrameGate 挑出的冲煮画面", "叫停、叫回水流，或者把下一段注水往后推"),
    ("bed", "冲完的粉床照片", "收尾扣不扣分，下一杯改研磨还是改注水"),
    ("omni", "冲煮中的提问，加上当时的画面和秤读数", "当场回答该做什么"),
    ("router", "一句口语", "改水量、段数、水温；把口感整理成下一杯的依据"),
    ("tts", "教练要说的那一句", "双手占着时用耳朵听，不用看屏幕"))
UNPROVEN = ("松果 CAM 的摄像头、触摸屏、录音和播放，只对过模拟的 MaixPy 接口",
            "MiniCPM 的真实接口（MAP）只对过本机的模拟服务器，所以没有真实的识别准确率",
            "BOOKOO 秤的蓝牙直连、停表和去皮，只对过模拟的驱动")
ASKED = {  # our text: where the form wants it, as it read on 2026-12-31
    "作品介绍": "第 6 题“作品名称及介绍”", "MiniCPM 承担角色": "第 7 题“MiniCPM 承担的角色或功能”",
    "实践过程与结论": "第 12 题“实践过程与结论”", "能力边界与失败案例": "第 12 题，接在上一段后面"}
MISSING = ("松果 CAM 实机冲煮的演示视频（第 16 题）", "至少一杯用真实 MAP 模型冲出来的审计记录（runs/*.json）",
           "只有你能填的：名字、联系方式、身份、完成度、经验方向、已发布平台、是否同意收录、个人信息授权书",
           f"第 1 题选智能硬件赛道，第 5 题勾 OCR、V、o、文本、VoxCPM 五个系列。投稿表：{FORM}")

_SECRET = re.compile(r"KEY|TOKEN|SECRET|PASSW|CREDENTIAL|COOKIE", re.I)
_PRIVATE = tuple((re.compile(pattern), shown) for pattern, shown in (
    (r"(?<![A-Za-z0-9])(?:sk-|gh[pousr]_|github_pat_|xox[abprs]-|AIza)[A-Za-z0-9_-]{8,}", "[密钥]"),
    (r"(?i)bearer\s+[\w.~+/=-]{8,}", "[密钥]"),
    (r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+", "[邮箱]"),
    (r"(?:/home|/Users)/[^/\s]+|/root(?![A-Za-z0-9_-])", "~"),
    (r"(?<![0-9A-Fa-f:])(?:[0-9A-Fa-f]{2}:){5}[0-9A-Fa-f]{2}(?![0-9A-Fa-f:])", "[设备地址]"),
    (r"(?<!\d)1[3-9]\d{9}(?!\d)", "[手机号]")))


def redact(value):
    """Keys, mail addresses, phone numbers, home folders and device addresses out of every string, however deep."""
    if isinstance(value, dict):
        return {k: redact(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact(v) for v in value]
    if not isinstance(value, str):
        return value
    for secret in sorted((v for k, v in os.environ.items() if _SECRET.search(k) and len(v) >= 8), key=len, reverse=True):
        value = value.replace(secret, "[密钥]")
    for pattern, shown in _PRIVATE:
        value = pattern.sub(shown, value)
    return value


@lru_cache(1)
def _demo() -> dict:
    """The demo cup with the coach, once more with what it had learned, and with the scale alone."""
    records, store = load_replay(DEMO), BrewStore()

    def cup(provider: str, **options) -> dict:
        return run_replay(records, get_provider(provider), folder=DEMO.parent, **options).completed[0]

    first, second, alone = cup("offline", store=store), cup("offline", store=store), cup("none")
    calls, gate = explain(first), first["vision_gate"]
    store.close()
    return {
        "bean": first["bean"]["name"], "frames": gate["frames"], "frames_sent": sum(gate["calls"].values()), "model_calls": len(calls),
        "cues": len(first["cues"]), "cues_scale_only": len(alone["cues"]), "held_s": first["brew"]["held_ms"] / 1000,
        "held_s_scale_only": alone["brew"]["held_ms"] / 1000, "score": first["score"]["bloom"] + first["score"]["flow"] + first["score"]["finish"],
        "next_cup": first["next_cup"], "next_cup_scale_only": alone["next_cup"],
        "same_bean_again": next(c["text"] for c in second["cues"] if c["code"] == "bean"),
        "roles": {role: {"calls": sum(c["role"] == role for c in calls), "changed": list(dict.fromkeys(c["changed"] for c in calls if c["role"] == role and c["changed"]))}
                  for role, *_ in ROLES if role != "tts"}}


def _local(store: BrewStore | None) -> dict | None:
    """Scores from this machine's own cups. Bean names stay, the brewer's words do not leave."""
    beans = store.progress() if store else []
    return {"cups": sum(len(b["cups"]) for b in beans), "beans": [
        {"bean": b["bean"], "cups": len(b["cups"]), "scores": [c["score"] for c in b["cups"] if c["score"] is not None]} for b in beans]} if beans else None


def _lines(items) -> str:
    return "\n".join(f"- {item}" for item in items)


def build(store: BrewStore | None = None) -> dict:
    """`fields` to paste one by one, `markdown` with all of them, `evidence` with every number they use."""
    if not (DEMO.exists() and RESULT.exists()):
        raise RuntimeError("示例和评测结果只在源码仓库里，git clone 之后再导出")
    demo, result, local = _demo(), json.loads(RESULT.read_text(encoding="utf-8")), _local(store)
    alone, coach = result["summary"]["baseline"], result["summary"]["coach"]
    checks = [sum(s[k] for s in coach["skills"].values()) for k in ("passed", "total")]
    missed = [s["title"] for s in result["scenarios"] if any(c["delay_s"] is None for c in s["coach"]["caught"])]

    def caught(system: dict, kind: str) -> str:
        return f"{system['mistakes'][kind]['caught']}/{system['mistakes'][kind]['total']}"

    def proof(role: str) -> str:
        if role == "tts":
            return f"{len(FIXED_LINES)} 句固定提示可以提前合成，冲煮时不等网络"
        seen = demo["roles"][role]
        return f"{seen['calls']} 次调用，" + "、".join(f"“{text}”" for text in seen["changed"][:3])

    fields = {
        "作品介绍": "\n\n".join((
            "**分杯 · AI 陪同手冲教练**。手冲时双手都占着，眼睛要同时看水流、看秤、看时间。它架在吧台边，看着滤杯，读着电子秤，只在需要的时候说一句不超过 16 个字的话。",
            "**硬件**：松果 CAM（摄像头、2.4 寸 640×480 触摸屏、麦克风、扬声器）和 BOOKOO Themis Ultra 电子秤。",
            "**一杯的过程**：待机 → 扫豆袋 → 称粉 → 冲煮 → 复盘。冲完在屏幕上点一下“偏酸、均衡、偏苦”，这一杯就存进本机。下次扫到同一支豆子，先说上次该改什么。",
            f"**源码**：{SOURCE}\n**演示页**：{SHOWCASE}")),
        "MiniCPM 承担角色": "\n".join((
            "| 角色 | 模型 | 它拿到什么 | 答案改变什么 | 示例那一杯里 |", "|---|---|---|---|---|",
            *(f"| `{role}` | {MODELS[role]} | {given} | {changes} | {proof(role)} |" for role, given, changes in ROLES), "",
            f"秤和画面对得上，教练才开口。同一份记录拿掉模型只留秤，提示从 {demo['cues']} 句变成 {demo['cues_scale_only']} 句，"
            f"第 3 段注水不再推迟（{demo['held_s']:.1f} 秒变成 {demo['held_s_scale_only']:.1f} 秒），也指不出水冲到了滤纸。",
            "表里的次数和原话来自离线回放，由一套固定规则代替模型作答；实机上由表中的模型作答。")),
        "实践过程与结论": "\n\n".join((
            "**怎么复现**：`python3 tools/check_demo.py`。只要 Python 3.10 以上，不用装包、联网或 Key，一次跑完单元测试、示例回放、评测和演示页核对。",
            f"**示例的一杯**：{demo['frames']} 帧画面里只送出 {demo['frames_sent']} 帧，共 {demo['model_calls']} 次模型调用。结论是“{demo['next_cup']}”，"
            f"只有秤时是“{demo['next_cup_scale_only']}”。同一支豆子再冲一次，扫完豆袋教练先说“{demo['same_bean_again']}”。",
            f"**{result['scenario_count']} 个合成场景**：\n\n| 指标 | 只有秤和计时器 | 加上 MiniCPM 的位置 |\n|---|---|---|\n"
            f"| 只有画面看得见的错误，指出 | {caught(alone, 'camera')} | {caught(coach, 'camera')} |\n"
            f"| 秤看得见的错误，指出 | {caught(alone, 'scale')} | {caught(coach, 'scale')} |\n"
            f"| 误报 / 全部纠错提示 | {alone['false_alarms']}/{alone['problem_cues']} | {coach['false_alarms']}/{coach['problem_cues']} |\n"
            f"| 功能检查 | – | {checks[0]}/{checks[1]} |",
            *([f"**本机记录**：{len(local['beans'])} 支豆子，{local['cups']} 杯。" + "；".join(
                f"{b['bean']} {b['scores'][0]}/{FULL} → {b['scores'][-1]}/{FULL}" for b in local["beans"] if len(b["scores"]) > 1)] if local else []),
            "**结论**：秤只知道倒进去多少水。水冲到哪里、液面多高、粉床平不平，要靠看。这些判断直接推迟或叫停下一次注水，并且留到下一杯。"
            "上面的数字证明流程可靠、可重复，不是 MiniCPM 的识别准确率。")),
        "能力边界与失败案例": "\n\n".join((
            f"**没指出来的错误**（{len(missed)} 个场景）：\n" + _lines(missed) + "\n\n画面不够清楚时，教练选择不说。",
            "**看不清时**：不猜，屏幕显示“仅按秤走”，只按秤和时间提醒。网络断开、额度用完也一样。",
            f"**不会做的事**：语音改配方有上下限；没有打开开关，不控制秤，也不写线上笔记；全部 {len(POLICIES)} 条提示规则都写在代码里，模型不能自己加新的提醒。只有回答提问时说的是模型的原话，最多 16 个字。",
            "**还没有证明的**：\n" + _lines(UNPROVEN) + "\n- 评测场景是程序画的，模型由固定规则代答"))}
    text = "\n\n".join(["# 分杯 · AI 陪同手冲教练：MiniCPM 火种计划 S2 作品提交", *(f"## {name}（{ASKED[name]}）\n\n{body}" for name, body in fields.items()),
                        "## 提交前还缺（不用粘贴）\n\n" + _lines(MISSING)]) + "\n"
    return redact({"schema": "shared-pour-coach/submission@1", "synthetic": True, "fields": fields, "asked": ASKED, "missing": MISSING, "markdown": text,
                   "evidence": {"demo": demo, "benchmark": result["summary"], "missed": missed, "local": local}})
