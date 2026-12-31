"""MiniCPM over an OpenAI-compatible endpoint: OpenBMB's MAP cloud, or your own vLLM server.

The key and the address come from the environment only:
    MAP_API_KEY               required, a personal MAP key; the board's own O5 credential is not for other apps
    SHARED_POUR_MAP_BASE_URL  default https://api.modelbest.cn
    SHARED_POUR_MODEL_<ROLE>  another model for one role; `doctor --check-models` lists what the server offers
"""
from __future__ import annotations

import base64
import http.client
import json
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace

from ..engine.fusion import MIN_CONFIDENCE
from ..hal.pixels import read_ppm
from ..models import Action, BeanCard, BedReport, BrewObservation, FramePacket, TasteNote
from ..net import NoRedirect, opener
from . import Answer, Provider, ProviderError, parse, realtime

BASE_URL = "https://api.modelbest.cn"
MODELS = {
    "ocr": "MiniCPM-OCR-1.0",
    "ocr_assist": "MiniCPM-V-4.7-1B",  # reads a label again when the OCR model was unsure; "none" turns it off
    "vision": "MiniCPM-V-4.7-1B",
    "bed": "MiniCPM-V-4.7-35B-A3B",
    "omni": "minicpm-o5-realtime",
    "router": "MiniCPM5-2B",
    "tts": "VoxCPM2",
}
# A live observation older than a few seconds is useless, so the live roles give up early.
TIMEOUT_S = {"ocr": 20, "ocr_assist": 10, "vision": 6, "bed": 25, "router": 6, "tts": 4}
MAX_REPLY = 8_000_000
PAUSE_S = 30.0  # after "no credit" or "too many requests", asking again at once only makes it worse

OCR_PROMPT = """识别图里的咖啡豆袋或烘焙卡片，只输出一个 JSON：
{"name":"豆名","origin":"产地","process":"处理法","variety":"品种","roast_date":"YYYY-MM-DD","notes":"风味描述","confidence":0到1}
图上没写的字段留空字符串，不要猜，不要补全。字迹不清时降低 confidence。"""

VISION_PROMPT = """这是从斜上方拍的手冲咖啡滤杯。只根据画面判断，看不清就降低 confidence，不要猜。只输出一个 JSON：
{"view":"clear|steam|blocked|dark","pour":"none|center|ring|wall","slurry":"low|ok|high","bloom":"none|active|weak|dry_patch","channeling":"none|suspected|clear","confidence":0到1,"note":"不超过20字"}
view：steam 是蒸汽浓到看不清粉床，只有一点蒸汽就写 clear；blocked 是手或壶挡住粉床，dark 是太暗。
pour：水柱落点；wall 是直接冲在滤纸或滤杯壁上；没有水柱写 none。
slurry：液面高低；high 是接近滤纸上沿。
bloom：只在闷蒸时判断；active 是鼓泡明显，weak 是几乎不鼓泡，dry_patch 是还有干粉；其他时候写 none。
channeling：粉床被冲出坑洞或明显水道。"""

BED_PROMPT = """这是手冲结束后从斜上方拍的滤杯，里面是湿粉床。只根据画面判断，看不清就降低 confidence。只输出一个 JSON：
{"flatness":"flat|tilted|crater","wall":"low|medium|high","fines":"none|some|clogged","grind":"finer|same|coarser","pour_fix":"下一杯注水怎么改，不超过14字","confidence":0到1}
wall：滤纸壁上挂粉多少。fines：细粉在表面糊成泥、积水不下写 clogged。grind：下一杯研磨该怎么调。"""

ANSWER_PROMPT = """你是手冲咖啡的吧台教练，对方正双手冲煮，只能听。用一句口语中文回答，不超过 16 个字，先说现在该做什么。
依据画面和下面的秤读数；看不清或不知道就直说，不要编。"""

LISTEN_PROMPT = ANSWER_PROMPT + """
对方要改水量、段数、水温、粉量，要开始、取消、进入下一步，或在描述咖啡味道时，调用 coach_action，不要口头答应。"""

ROUTE_PROMPT = """把用户对手冲教练说的话归类成一个动作，只输出一个 JSON：{"action":"...","value":数字或null}
set_water 改总水量（克）；set_stages 改段数；set_temp 改水温（摄氏度）；set_dose 改粉量（克）；
start 开始冲煮；cancel 取消；next 完成当前步骤；taste 描述咖啡喝起来的味道；ask 提问或其他任何话。拿不准就用 ask。"""

TASTE_PROMPT = """把这句咖啡品尝反馈整理成一个 JSON：
{"taste":"sour_weak|balanced|bitter_astringent 或空字符串","sensory":{"aroma":1到5,"acidity":1到5,"sweetness":1到5,"body":1到5,"aftertaste":1到5}}
sensory 只写用户提到的项目，没提到的不要写。"""


class MiniCPMProvider(Provider):
    name = "map"

    def __init__(self) -> None:
        self._key = os.environ.get("MAP_API_KEY", "").strip()
        if not self._key:
            raise ProviderError("没有设置 MAP_API_KEY；离线运行请用 --provider offline")
        if not re.fullmatch("[!-~]+", self._key):  # http.client would quote the whole key in its complaint, and that ends up in the audit trail
            raise ProviderError("MAP_API_KEY 里有空格、换行或中文，请重新复制")
        base = (os.environ.get("SHARED_POUR_MAP_BASE_URL") or BASE_URL).rstrip("/")
        self.base_url = base if re.search(r"/v\d+$", base) else base + "/v1"
        self.models = {role: os.environ.get(f"SHARED_POUR_MODEL_{role.upper()}") or model for role, model in MODELS.items()}
        self._opener = opener(NoRedirect)
        self._paused: dict[str, float] = {}

    # --- transport

    def _check_pause(self, model: str) -> None:
        if (left := self._paused.get(model, 0.0) - time.monotonic()) > 0:
            raise ProviderError(f"{model} 额度用尽或限流，{left:.0f} 秒后再试", 429)

    def _failed(self, model: str, status: int) -> None:
        if status in (402, 429):
            self._paused[model] = time.monotonic() + PAUSE_S

    @contextmanager
    def _open(self, path: str, body: dict | None, timeout_s: float) -> Iterator[http.client.HTTPResponse]:
        """One request. Whatever goes wrong comes out as ProviderError, without the key in it."""
        model = body["model"] if body else ""
        self._check_pause(model)
        request = urllib.request.Request(self.base_url + path, None if body is None else json.dumps(body).encode(),
                                         {"Authorization": f"Bearer {self._key}", "Content-Type": "application/json"})
        try:
            with self._opener.open(request, timeout=timeout_s) as response:
                yield response
        except urllib.error.HTTPError as e:
            self._failed(model, e.code)
            with e:
                detail = e.read(300).decode("utf-8", "replace")
            raise ProviderError(f"HTTP {e.code}: {detail.replace(self._key, '***')}", e.code) from None
        except (OSError, http.client.HTTPException) as e:
            raise ProviderError(f"连接失败: {type(e).__name__}") from None

    def list_models(self) -> list[str]:
        with self._open("/models", None, 10) as response:
            reply = response.read(MAX_REPLY)
        try:
            return sorted(str(m["id"]) for m in json.loads(reply)["data"])
        except (ValueError, KeyError, TypeError) as e:
            raise ProviderError("模型列表格式不对") from e

    def _chat(self, role: str, system: str, content: list[dict] | str, max_tokens: int) -> str:
        body = {"model": self.models[role], "temperature": 0, "max_tokens": max_tokens,
                "chat_template_kwargs": {"enable_thinking": False},
                "messages": [{"role": "system", "content": system}, {"role": "user", "content": content}]}
        with self._open("/chat/completions", body, TIMEOUT_S[role]) as response:
            reply = response.read(MAX_REPLY)
        try:
            text = json.loads(reply)["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError):
            raise ProviderError("模型回复格式不对") from None
        if not isinstance(text, str) or not text.strip():
            raise ProviderError("模型回复是空的")
        return text

    # --- roles

    def scan_bean(self, frame: FramePacket) -> BeanCard:
        cards, error = [], None
        for role in ("ocr", "ocr_assist"):
            if self.models[role] == "none":
                continue
            try:
                card = parse.bean_text(self._chat(role, OCR_PROMPT, [_image(frame)], 400))
            except ProviderError as e:
                error = error or e
                continue
            cards.append(card if role == "ocr" else replace(card, by=self.models[role]))
            if card.confidence >= MIN_CONFIDENCE:
                break
        if not cards:
            raise error or ProviderError("没有配置识别豆袋的模型")
        return max(cards, key=lambda c: c.confidence)

    def observe(self, frame: FramePacket, context: dict) -> BrewObservation:
        # Flow and weight stay out of the prompt: the picture has to be independent evidence for the fusion guard.
        moment = f"冲煮第 {context.get('timer_s', 0):.0f} 秒，{'闷蒸中' if context.get('bloom') else '闷蒸已结束'}。"
        return parse.observation(self._chat("vision", VISION_PROMPT, [_image(frame), _text(moment)], 200))

    def review_bed(self, frame: FramePacket, context: dict) -> BedReport:
        facts = f"总水量 {context.get('weight_g', 0):.0f} 克，用时 {context.get('timer_s', 0):.0f} 秒，目标 {context.get('total_s', 0):.0f} 秒。"
        return parse.bed_report(self._chat("bed", BED_PROMPT, [_image(frame), _text(facts)], 250))

    def answer(self, question: str, frame: FramePacket | None, context: dict, audio: Iterable[bytes] | None = None) -> Answer:
        """Speech goes to MiniCPM-o. Text, and speech it could not take, go to the fast vision model."""
        facts, why, lead = "秤读数：" + json.dumps(context, ensure_ascii=False), "文字提问", ""
        if audio is not None:
            model = self.models["omni"]
            try:
                self._check_pause(model)
                reply = realtime.ask(self.base_url.replace("http", "ws", 1) + "/realtime", self._key, model, f"{LISTEN_PROMPT}\n{facts}",
                                     audio, frame.data if frame and frame.mime == "image/jpeg" else None)
                return replace(reply, text=_spoken(reply.text))
            except ProviderError as e:
                self._failed(model, e.status)
                question, why, lead = "现在最该做什么？", str(e).replace(self._key, "***"), "没听清。"
        content = ([_image(frame)] if frame else []) + [_text(f"{facts}\n问题：{question}")]
        text = _spoken(lead + self._chat("vision", ANSWER_PROMPT, content, 120))
        return Answer(text, "" if lead else question, by=self.models["vision"], fallback=why)

    def route(self, text: str, context: dict) -> Action:
        return parse.action(self._chat("router", ROUTE_PROMPT, f"当前阶段 {context.get('phase', '')}。用户说：{text[:200]}", 60))

    def taste(self, text: str) -> TasteNote:
        return parse.taste(self._chat("router", TASTE_PROMPT, text[:200], 160), text)

    def speak(self, text: str, mood: str = "") -> bytes:
        body = {"model": self.models["tts"], "input": f"({mood}){text}" if mood else text, "voice": "default", "response_format": "wav"}
        with self._open("/audio/speech", body, TIMEOUT_S["tts"]) as response:
            stream = response.headers.get_content_type() == "text/event-stream"
            return repair_wav(speech_from(response) if stream else response.read(MAX_REPLY))


def _text(text: str) -> dict:
    return {"type": "text", "text": text}


def _image(frame: FramePacket) -> dict:
    data, mime = frame.data, frame.mime
    if mime == "image/x-portable-pixmap":
        data, mime = read_ppm(data).png(), "image/png"
    return {"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode()}"}}


def _spoken(text: str, limit: int = 16) -> str:
    """One short sentence for the ear, whatever the model wrote."""
    text = " ".join(text.replace("*", "").split())
    if len(text) <= limit:
        return text
    end = max((i for i, ch in enumerate(text[:limit]) if ch in "。！？"), default=-1)
    mid = max((i for i, ch in enumerate(text[:limit - 1]) if ch in "，；、,; "), default=-1)
    if end > mid and end > 0:
        return text[:end + 1]
    if mid > 0:
        return text[:mid].rstrip("，；、,; ") + "。"
    return text[:limit - 1] + "。"


def speech_from(lines: Iterable[bytes]) -> bytes:
    """Join MAP's `speech.audio.delta` events. Without the closing event the sentence was cut off, so it is refused."""
    audio = bytearray()
    for line in lines:
        if not line.startswith(b"data:"):
            continue  # event names, comments and the blank lines between events
        if line[5:].strip() == b"[DONE]":
            return bytes(audio)
        try:
            event = json.loads(line[5:])
            if event["type"] == "speech.audio.delta":
                audio += base64.b64decode(event.get("audio") or event["delta"], validate=True)
            elif event["type"] == "speech.audio.done":
                return bytes(audio)
            elif event["type"] == "error":
                raise ProviderError(f"语音合成失败: {str(event.get('error'))[:120]}")
        except (ValueError, KeyError, AttributeError, TypeError):
            raise ProviderError("语音流格式不对") from None
        if len(audio) > MAX_REPLY:
            raise ProviderError("语音太长")
    raise ProviderError("语音流中途断了")


def repair_wav(wav: bytes) -> bytes:
    """Streamed WAVs carry 0xFFFFFFFF as their sizes, which makes `aplay` and `wave` fail; write the real ones."""
    if wav[:4] != b"RIFF" or wav[8:12] != b"WAVE":
        raise ProviderError("语音接口没有返回 WAV")
    at = 12
    while at + 8 <= len(wav) and wav[at:at + 4] != b"data":
        size = int.from_bytes(wav[at + 4:at + 8], "little")
        at += 8 + size + size % 2  # chunks are padded to an even length
    if at + 8 >= len(wav):
        raise ProviderError("WAV 里没有音频")
    fixed = bytearray(wav)
    fixed[4:8] = (len(wav) - 8).to_bytes(4, "little")
    fixed[at + 4:at + 8] = (len(wav) - at - 8).to_bytes(4, "little")
    return bytes(fixed)
