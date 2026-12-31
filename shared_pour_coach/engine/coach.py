"""The five-phase coach: IDLE, BEAN_SCAN, PREP_DOSE, BREWING, POST_BREW_REVIEW.

Feed it scale frames, camera frames, voice and touch with a millisecond clock, call `tick`, and it
returns cues. It owns no device and starts no thread. The scale's own timer always wins: if the brewer
just starts pouring, the coach jumps to BREWING from wherever it was.
"""
from __future__ import annotations

from collections import deque
from collections.abc import Iterable
from dataclasses import asdict, replace

from .. import recipe as recipes
from ..hal.display import HudView, touch_buttons
from ..models import TASTE_WORDS, Action, BeanCard, BedReport, BrewObservation, Cue, FramePacket, Phase, Recipe, ScaleFrame, Stage, TasteNote
from ..providers import Provider
from ..store import FULL, BrewStore, same_bean
from .brew import LOST_MS, BrewTracker
from .dose import DoseLock
from .fusion import BLIND_MS, MIN_CONFIDENCE, POLICIES, CoachFusionGuard, trusted
from .gate import FrameGate
from .jobs import Job
from .review import Score, next_cup, pours, score

LEAD_S = 2.0  # a stage is announced this early, so the sentence ends when the pour starts
FAST_GPS, FAST_MS = 8.0, 1000
MAX_HOLD_MS = 12_000
STILL_LOOK_MS, LOOK_MS = 1500, 3000  # a steady label or bed is sent sooner than one held in a moving hand
SCAN_TRIES, BED_TRIES, BED_WAIT_MS = 6, 3, 30_000
CARD_MS = 2500  # what was read from the label stays next to its picture this long
TASTE_WAIT_MS, REVIEW_MS, PREP_IDLE_MS = 25_000, 180_000, 600_000
BANNER_MS = 6000
LOOK_LASTS_MS = 12_000  # a calm brew is looked at every 8 s, and an answer takes a few seconds
# What the camera made the coach do, for the badge on the brewing screen: (badge, what the credit line says about it)
EYES = {"wall_pour": ("冲壁纠偏", "看到冲壁，叫你收回"), "slurry_high": ("高液面停", "液面太高，叫停注水"),
        "channeling": ("坑洞纠偏", "看到坑洞，叫你放细"), "bloom_dry": ("干粉纠偏", "看到干粉，叫你补湿")}
LOG_MAX = 500  # the coach may idle for days between two cups
VOICE = -1  # epoch of voice jobs: an answer stays valid when the phase changes


def stage_line(stage: Stage) -> str:
    return f"{stage.label}，注到 {stage.target_g:.0f} 克"


class CoachEngine:
    def __init__(self, provider: Provider | None, jobs, *, bean: BeanCard | None = None, session: str = "session", hint: str = "",
                 store: BrewStore | None = None, can_listen: bool = False) -> None:
        self.provider, self.jobs, self.session, self.store, self.can_listen = provider, jobs, session, store, can_listen
        self.hint = hint or ("说“开始冲煮”" if provider else "点屏幕开始")  # on the idle screen: how to begin
        self.phase, self.bean = Phase.IDLE, bean
        self._base_recipe: Recipe = bean.recipe if bean and bean.recipe else recipes.default_recipe()
        self.recipe: Recipe = self._base_recipe
        self.completed: list[dict] = []  # audit trails of finished brews, for the runner to collect
        self.guard = CoachFusionGuard()
        self._epoch, self._since = 0, 0
        self._busy: set[str] = set()
        self._scale_ms: int | None = None
        self._frame: FramePacket | None = None
        self._timer_ms: int | None = None
        self._battery: int | None = None
        self.reading: tuple[int, ScaleFrame] | None = None  # the newest weight and when it came
        self._timer_must_reset = False
        self._cue: Cue | None = None
        self._begin()
        self._recall()

    def _begin(self) -> None:
        """Forget everything that belongs to one cup."""
        self.dose, self.gate, self.brew = DoseLock(), FrameGate(), None
        self.bed: BedReport | None = None
        self.taste: TasteNote | None = None
        self.seen: set[str] = set()  # confirmed visual issues
        self.end: dict | None = None
        self._log = {key: deque(maxlen=LOG_MAX) for key in ("cues", "calls", "voice")}
        self._level: tuple[str, int] = ("ok", -(10**9))  # last trusted slurry level and its picture time
        self._announced = self._near = self._hold_index = -1
        self._hold_from = 0
        self._holding = self._was_lost = False
        self._fast_since: int | None = None
        self._low_s: float | None = None
        self._drained_s: float | None = None
        self._tries, self._tried_ms = 0, -(10**9)
        self._read_ms: int | None = None  # when the label was read
        self._taste_asked: int | None = None
        self._looked_ms = -(10**9)  # time of the last picture that could be trusted
        self._acted: tuple[str, int] = ("", -(10**9))  # the last cue that came from a picture
        self._read_note = ""  # who read the label, and what that changed
        self._cup_id: int | None = None  # this cup in the store, once it is there

    def _recall(self) -> None:
        """What the store knows about the active bean."""
        self.brief = self.store.brief_for_bean(self.bean.name, self.bean.process) if self.store and self.bean else None

    def _remember(self) -> None:
        if self.store:
            self._cup_id = self.store.save(self.audit(), self._cup_id)

    def _enter(self, phase: Phase, now_ms: int) -> None:
        self.phase, self._since = phase, now_ms
        self._epoch += 1
        self._busy.clear()
        self._tries, self._tried_ms, self._read_ms = 0, -(10**9), None

    # --- inputs --------------------------------------------------------------------------------

    def on_scale(self, frame: ScaleFrame, now_ms: int) -> None:
        self._scale_ms = now_ms
        if frame.battery_pct is not None:
            self._battery = frame.battery_pct
        if frame.kind == "weight":
            self.reading = now_ms, frame
        if self.phase is Phase.BREWING:
            self.brew.feed(frame, now_ms)
            return
        started = frame.kind == "event" and frame.event == 1 and frame.timer_ms < 3000  # later: a paused brew goes on
        if frame.kind == "weight":
            last, self._timer_ms = self._timer_ms, frame.timer_ms
            if frame.timer_ms == 0 or last is not None and frame.timer_ms < last:
                self._timer_must_reset = False
            started = last is not None and frame.timer_ms > last and not self._timer_must_reset
        if started:
            self._start_brew(now_ms, frame.timer_ms)
            self.brew.feed(frame, now_ms)
        elif self.phase is not Phase.POST_BREW_REVIEW:
            before = (self.dose.dose_g, self.dose.source)
            if self.dose.feed(frame, now_ms):
                self._dose_locked(now_ms)
            elif (self.dose.dose_g, self.dose.source) != before:
                self._sync_recipe()
                if not self.dose._locked:
                    self.guard.withdraw("dose")

    def on_frame(self, packet: FramePacket, now_ms: int) -> None:
        self._frame = packet
        if self.provider is None or self.phase in (Phase.IDLE, Phase.PREP_DOSE):
            return
        self.gate.watch(packet)
        if self.phase is Phase.BREWING:
            if self.gate.fault_ms >= BLIND_MS:
                self.guard.offer("view_lost", now_ms, evidence={"picture": self.gate.fault})
            self._watch(packet, now_ms)
        elif not self.gate.fault and not self._busy:
            waited = now_ms - max(self._since, self._tried_ms)
            if waited >= (STILL_LOOK_MS if self.gate.still else LOOK_MS):
                self._look(packet, now_ms)

    def on_voice(self, text: str, now_ms: int, audio: Iterable[bytes] | None = None) -> None:
        """A finished sentence as text, or a question that is just being spoken into our own microphone."""
        if self.provider is None:
            return
        self._log["voice"].append({"t_ms": now_ms, "text": text or "(audio)"})
        if audio is None:
            self._route(text, now_ms)
        else:
            frame, facts = self._frame, self.context(now_ms)
            self._submit("omni", "voice", now_ms, lambda: self.provider.answer("", frame, facts, audio), VOICE)

    def use_bean(self, bean: BeanCard) -> bool:
        """Take over the bar's active bean, unless a cup is already being prepared."""
        if self.phase is not Phase.IDLE:
            return False
        self.bean, self._base_recipe = bean, bean.recipe or recipes.default_recipe(process=bean.process)
        self._sync_recipe()
        self._recall()
        return True

    def on_touch(self, action: str, now_ms: int) -> None:
        """start | scan | next | cancel | taste:VERDICT, from the screen or from a routed voice command."""
        if action.startswith("taste:"):
            verdict = action[6:]
            if verdict in TASTE_WORDS and self.on_taste(TasteNote(verdict, raw=f"屏幕点选：{TASTE_WORDS[verdict]}")):
                self._cue = None  # the question has been answered, so it leaves the screen
            return
        if action == "cancel":
            if self.phase is Phase.IDLE:
                return
            if self.phase is Phase.BREWING and self.brew.began(now_ms):  # the water is poured, so its record is kept
                self._finish_brew("cancelled", now_ms)
            self._timer_must_reset = True
        if self.phase is Phase.POST_BREW_REVIEW and action != "next":
            self._finalize(now_ms)
        if action == "cancel":
            self._reset(now_ms)
            self.guard.offer("cancelled", now_ms)
        elif action == "scan" and self.provider and self.phase is not Phase.BREWING:
            self._enter(Phase.BEAN_SCAN, now_ms)
            self.guard.offer("scan_start", now_ms)
        elif self.phase is Phase.IDLE and action == "start" and self.bean is None and self.provider:
            self.on_touch("scan", now_ms)
        elif self.phase in (Phase.IDLE, Phase.BEAN_SCAN) and action in ("start", "next"):
            self._prepare(now_ms)
        elif self.phase is Phase.PREP_DOSE and action in ("start", "next"):
            if self.dose.dose_g or self._scale_gone(now_ms):
                self._start_brew(now_ms, None)
            else:
                self.guard.offer("prep", now_ms)
        elif self.phase is Phase.BREWING and action == "next":
            self._finish_brew("manual", now_ms)
        elif self.phase is Phase.POST_BREW_REVIEW and action == "next":
            self._finalize(now_ms)

    def on_taste(self, note: TasteNote) -> bool:
        """Works while the bed is still being looked at, and again when the brewer changes their mind."""
        if self.phase is not Phase.POST_BREW_REVIEW:
            return False
        self.taste, self.end["told"] = note, False
        self._remember()  # at once: the machine may be switched off before the next cup
        return True

    def on_observation(self, seen: BrewObservation, taken_ms: int, now_ms: int) -> None:
        """One MiniCPM-V judgement, from our own call or handed in by a Skill caller that has looked for itself."""
        if self.phase is not Phase.BREWING:
            return
        brew = self.brew
        index, state, _ = brew.position(now_ms)
        timer_s = brew.timer_ms(now_ms) / 1000
        evidence = {"timer_s": round(timer_s, 1), "weight_g": round(brew.weight_g, 1), "flow_gps": round(brew.flow_gps, 1),
                    "vision": {k: v for k, v in asdict(seen).items() if v}}
        flow = 0.0 if brew.lost(now_ms) else brew.flow_gps
        for issue in self.guard.judge(seen, taken_ms, now_ms, flow_gps=flow, bloom=self._bloom(now_ms), timer_s=timer_s):
            if issue != "view_lost":
                self.seen.add(issue)
            self.guard.offer(issue, now_ms, evidence=evidence)
        if not trusted(seen):
            return
        self._level, self._looked_ms = (seen.slurry, taken_ms), taken_ms
        if state != "drain" or seen.slurry != "low":
            self._low_s = None
        elif self._low_s is None:
            self._low_s = timer_s
        elif self._drained_s is None:  # seen twice; the first sighting is the better time
            self._drained_s = self._low_s
            self.guard.offer("drained", now_ms, evidence=evidence)

    # --- clock ---------------------------------------------------------------------------------

    def tick(self, now_ms: int) -> list[Cue]:
        """Collect model answers, advance the current phase, and return the cues that may be delivered now."""
        for job in self.jobs.finished(now_ms):
            self._collect(job, now_ms)
        if self.phase is Phase.BREWING:
            self._tick_brew(now_ms)
        elif self.phase is Phase.POST_BREW_REVIEW:
            self._tick_review(now_ms)
        elif self._read_ms is not None:
            if now_ms - self._read_ms >= CARD_MS:
                self._prepare(now_ms, quiet=True)
        elif self.phase is Phase.BEAN_SCAN and self._tries >= SCAN_TRIES and not self._busy:
            self.guard.offer("scan_failed", now_ms)
            self._prepare(now_ms, quiet=True)
        elif self.phase is Phase.PREP_DOSE and now_ms - self._since > PREP_IDLE_MS:
            self._reset(now_ms)
        cues = self.guard.release(now_ms, self._next_stage_ms(now_ms))
        for cue in cues:
            self._cue = cue
            if cue.code in EYES:
                self._acted = cue.code, now_ms
            timer = self.brew.timer_ms(now_ms) if self.brew else None
            self._log["cues"].append({"t_ms": cue.t_ms, "timer_ms": timer, "code": cue.code, "text": cue.text, "level": cue.level,
                                      "spoken": cue.spoken, "evidence": cue.evidence})
        return cues

    def _next_stage_ms(self, now_ms: int) -> int | None:
        if self.phase is Phase.BREWING:
            index, state, wait = self.brew.position(now_ms)
            if state == "rest" and index != self._announced:
                return now_ms + round((wait - LEAD_S) * 1000)
        return None

    def _tick_brew(self, now_ms: int) -> None:
        brew, guard = self.brew, self.guard
        why = brew.finished(now_ms)
        if why == "aborted":  # a timer that goes on from here is the same cup again
            dose, self._timer_ms = self.dose, None
            self._begin()
            self.dose = dose
            guard.new_brew()
            self._enter(Phase.PREP_DOSE, now_ms)
            guard.offer("aborted", now_ms)
            return
        if why:
            self._finish_brew(why, now_ms)
            return
        lost = brew.lost(now_ms)
        if lost != self._was_lost:
            guard.offer("scale_lost" if lost else "scale_back", now_ms)
            self._was_lost = lost
        index, state, wait = brew.position(now_ms)
        held = self._holding
        self._hold(index, state, wait, now_ms)
        index, state, wait = brew.position(now_ms)
        stages, stage = self.recipe.stages, self.recipe.stages[index]
        facts = {"timer_s": round(brew.timer_ms(now_ms) / 1000, 1), "weight_g": round(brew.weight_g, 1), "flow_gps": round(brew.flow_gps, 1)}
        if self._holding:
            if not held:  # once: repeated at the end, it would talk over the call for the next pour
                guard.offer("hold", now_ms, evidence=facts | {"vision": {"slurry": self._level[0]}})
        elif index != self._announced and state != "drain" and (state == "pour" or wait <= LEAD_S):
            self._announced = index
            guard.offer("stage", now_ms, stage_line(stage), facts)
        if state == "pour" and brew.pouring and not lost and index != self._near and stage.target_g - brew.weight_g <= brew.flow_gps * 2:
            self._near = index
            guard.offer("near", now_ms, evidence=facts, spoken=len(stages) <= 4)  # with many short pours the screen is enough
        if extra := brew.overshoot(now_ms):
            guard.offer("overpour", now_ms, evidence=facts | {"extra_g": round(extra, 1)})
        fast = brew.flow_gps > FAST_GPS and not lost
        self._fast_since = (self._fast_since if self._fast_since is not None else now_ms) if fast else None
        if fast and now_ms - self._fast_since >= FAST_MS:
            guard.offer("flow_fast", now_ms, evidence=facts)
        overdue = facts["timer_s"] - stage.start_s - brew.hold_ms / 1000
        if index and state == "pour" and not brew.pouring and not lost and overdue > 8 and brew.weight_g < stages[index - 1].target_g + recipes.OVERSHOOT_G:
            guard.offer("late", now_ms, f"该注{stage.label}了", facts)
        if state == "drain" and not brew.pouring:
            guard.offer("drain", now_ms, evidence=facts)

    def _hold(self, index: int, state: str, wait: float, now_ms: int) -> None:
        """Push the next pour back while the picture says the slurry is still high."""
        level, taken = self._level
        due = index > 0 and state == "rest" and wait <= LEAD_S
        if self._hold_index != index:
            self._hold_index, self._hold_from = index, self.brew.hold_ms
        room = MAX_HOLD_MS - (self.brew.hold_ms - self._hold_from)
        self._holding = due and level == "high" and now_ms - taken <= 5000 and room > 0
        if self._holding:
            self.brew.hold_ms += min(room, round((LEAD_S - wait) * 1000) + 1)

    def _tick_review(self, now_ms: int) -> None:
        waited = now_ms - self._since
        looking = self.provider and self._frame and self.bed is None and self._tries < BED_TRIES and waited < BED_WAIT_MS
        if looking or "bed" in self._busy:
            return
        if self.provider and self._frame and self.bed is None:
            self.guard.offer("bed_unclear", now_ms)
            self.bed = BedReport()
        if self.provider and self._taste_asked is None and not self.taste:
            self._taste_asked = now_ms
            self.guard.offer("ask_taste", now_ms)
        if not self.provider or self.taste or now_ms - self._taste_asked > TASTE_WAIT_MS:
            if not self.end.get("told"):
                self.end["told"] = True
                self.guard.offer("result", now_ms, self.advice()[1])
        if waited > REVIEW_MS:
            self._finalize(now_ms)

    # --- transitions ---------------------------------------------------------------------------

    def _sync_recipe(self) -> None:
        self.recipe = recipes.with_dose(self._base_recipe, self.dose.dose_g) if self.dose.dose_g is not None else self._base_recipe

    def _reset(self, now_ms: int) -> None:
        self._begin()
        self._sync_recipe()
        self._recall()
        self.guard.new_brew()
        self._enter(Phase.IDLE, now_ms)

    def _prepare(self, now_ms: int, quiet: bool = False) -> None:
        self._enter(Phase.PREP_DOSE, now_ms)
        if not quiet:
            self.guard.offer("prep", now_ms, self._lesson())  # before the beans go into the grinder

    def _lesson(self) -> str:
        return self.brief["cue"] if self.brief else ""

    def _dose_locked(self, now_ms: int) -> None:
        planned = self._base_recipe.dose_g
        self._sync_recipe()
        if self.phase is Phase.IDLE:
            self._enter(Phase.PREP_DOSE, now_ms)
        # Both numbers are spoken, so a cup or rinse water mistaken for the dose is heard at once.
        unusual = not 0.6 <= self.dose.dose_g / planned <= 1.6
        text = f"确认：粉{self.dose.dose_g:g}克，水{self.recipe.water_g:.0f}克" if unusual else f"粉 {self.dose.dose_g:g} 克，水 {self.recipe.water_g:.0f} 克"
        if len(text) > 16:
            text = f"粉{self.dose.dose_g:g}克，水{self.recipe.water_g:.0f}克"
        self.guard.offer("dose", now_ms, text)

    def _start_brew(self, now_ms: int, timer_ms: int | None) -> None:
        if self.phase is Phase.POST_BREW_REVIEW:
            self._finalize(now_ms)
        self.guard.new_brew()
        self.gate = FrameGate()
        self.brew = BrewTracker(self.recipe, now_ms, timer_ms)
        self._enter(Phase.BREWING, now_ms)

    def _finish_brew(self, why: str, now_ms: int) -> None:
        brew = self.brew
        brew.stop(why, now_ms)
        self._timer_must_reset, self._timer_ms = why != "reset", brew.timer_ms(now_ms)
        water = brew.peak_g if why == "lift" or brew.weight_g < 0.5 * brew.peak_g else brew.weight_g
        self.end = {"reason": why, "timer_ms": brew.timer_ms(now_ms), "water_g": round(water, 1)}
        self.guard.withdraw(*("stage", "near", "hold", "late", "drain", "drained", "flow_fast", "wall_pour", "slurry_high", "bloom_dry"))
        self._enter(Phase.POST_BREW_REVIEW, now_ms)
        self.guard.offer("review", now_ms, "" if self.provider and self._frame else "冲完了")

    def _finalize(self, now_ms: int) -> None:
        self._remember()
        self.completed.append(self.audit())
        self._reset(now_ms)

    def close(self, now_ms: int) -> None:
        """End of input: keep the trail of a brew that was under way."""
        if self.phase is Phase.BREWING and self.brew.began(now_ms):
            self._finish_brew("closed", now_ms)
        if self.phase is Phase.POST_BREW_REVIEW:
            self._finalize(now_ms)
        self.jobs.close()

    # --- model calls ---------------------------------------------------------------------------

    def _submit(self, role: str, reason: str, now_ms: int, call, epoch: int | None = None, info=None) -> None:
        if epoch is None:
            epoch = self._epoch
            self._busy.add(role)
        self.jobs.submit(Job(role, reason, epoch, now_ms, info), call, self.provider.latency_ms.get(role, 0))

    def _watch(self, packet: FramePacket, now_ms: int) -> None:
        brew = self.brew
        _, state, wait = brew.position(now_ms)
        almost_dry = self._low_s is not None and self._drained_s is None
        flags = {"confirm": self.guard.wants_confirm or almost_dry, "boundary": state == "rest" and wait <= LEAD_S + 2.5 or self._holding,
                 "anomaly": brew.flow_gps >= 7 or brew.overshoot(now_ms) > 0}
        reason = self.gate.decide(packet, now_ms, busy="vision" in self._busy, **flags)
        if reason:
            facts = self.context(now_ms)
            self._submit("vision", reason, now_ms, lambda: self.provider.observe(packet, facts), info=packet.t_ms)

    def _look(self, packet: FramePacket, now_ms: int) -> None:
        """Read the bean label, or inspect the bed after the brew."""
        if self.phase is Phase.BEAN_SCAN and self._read_ms is None and self._tries < SCAN_TRIES:
            self._submit("ocr", "scan", now_ms, lambda: self.provider.scan_bean(packet))
        elif self.phase is Phase.POST_BREW_REVIEW and self.bed is None and self._tries < BED_TRIES:
            facts = self.context(now_ms)
            self._submit("bed", "review", now_ms, lambda: self.provider.review_bed(packet, facts))
        else:
            return
        self._tries, self._tried_ms = self._tries + 1, now_ms

    def _route(self, text: str, now_ms: int) -> None:
        facts = self.context(now_ms)
        self._submit("router", "voice", now_ms, lambda: self.provider.route(text, facts), VOICE, text)

    def _collect(self, job: Job, now_ms: int) -> None:
        current = job.epoch in (self._epoch, VOICE)
        shown = asdict(job.value) if job.value is not None else {}
        shown.pop("recipe", None)
        self._log["calls"].append({
            "role": job.role, "model": shown.pop("by", "") or self.provider.models.get(job.role, ""), "reason": job.reason, "t_ms": job.started_ms,
            "latency_ms": job.ended_ms - job.started_ms, "used": current and not job.error, "error": job.error,
            "result": {k: v for k, v in shown.items() if v not in ("", None, {})}})
        if job.epoch == self._epoch:
            self._busy.discard(job.role)
        if not current:
            return
        if job.error:
            self._failed(job, now_ms)
        elif job.role == "vision":
            self.on_observation(job.value, job.info, now_ms)
        elif job.role == "ocr":
            self._scanned(job.value, now_ms)
        elif job.role == "bed":
            if job.value.confidence >= MIN_CONFIDENCE:
                self.bed = job.value
        elif job.role == "omni":
            if job.value.action:
                self._act(job.value.action, job.value.said, now_ms)
            elif job.value.text:
                self.guard.offer("answer", now_ms, job.value.text)
            else:
                self._failed(job, now_ms)
        elif isinstance(job.value, TasteNote):
            self.on_taste(job.value)
        else:
            self._act(job.value, job.info, now_ms)

    def _failed(self, job: Job, now_ms: int) -> None:
        if job.epoch == VOICE:
            self.guard.offer("answer", now_ms, "没听清，再说一次")
        elif job.role == "vision" and self.guard.blind(True, job.started_ms):
            self.guard.offer("view_lost", now_ms, evidence={"error": job.error})

    def _scanned(self, card: BeanCard, now_ms: int) -> None:
        if card.confidence < MIN_CONFIDENCE:
            self.guard.offer("scan_retry", now_ms, evidence={"confidence": card.confidence})
            return
        old = self.bean
        known = old and same_bean(old.name, old.process, card.name, card.process)
        if known:
            self.bean = replace(card, bean_id=old.bean_id, recipe=old.recipe, freshness=old.freshness)  # keep the tuned recipe
        else:
            self.bean, self._base_recipe = card, recipes.default_recipe(process=card.process)
        self._sync_recipe()
        self._recall()
        self._read_note = f"{card.by or self.provider.credit('ocr')} · {'沿用调好的' if known else '按处理法选'}配方"
        self._read_ms, self._cue = now_ms, None  # "try again" is no longer true
        temp = self.recipe.temp_c.replace("°C", " 度").strip()
        cue = f"认出来了，水温 {temp}" if temp else "认出来了"
        self.guard.offer("bean", now_ms, self._lesson() or (cue if len(cue) <= 16 else f"认出来了，{temp[:11]}"))

    def _act(self, action: Action, said: str, now_ms: int) -> None:
        early = action.name == "next" and self.phase is Phase.BREWING and self.brew.position(now_ms)[1] != "drain"
        if early:  # a misheard word must not end the brew; the screen can
            self.guard.offer("refused", now_ms, "水还没注完，接着来")
        elif action.name in ("start", "cancel", "next"):
            self.on_touch(action.name, now_ms)
        elif action.name == "taste" and self.phase is Phase.POST_BREW_REVIEW:
            self._submit("router", "taste", now_ms, lambda: self.provider.taste(said), VOICE)
        elif action.name.startswith("set_"):
            self._adjust(action, now_ms)
        else:
            frame, facts = self._frame, self.context(now_ms)
            self._submit("omni", "question", now_ms, lambda: self.provider.answer(said, frame, facts), VOICE)

    def _adjust(self, action: Action, now_ms: int) -> None:
        """The router only proposes; the bounds in recipe.adjust decide."""
        if self.phase is Phase.POST_BREW_REVIEW:
            self.guard.offer("refused", now_ms, "这杯已经冲完，下杯再改")
            return
        poured, elapsed = (self.brew.peak_g, self.brew.timer_ms(now_ms) / 1000) if self.brew else (0.0, 0.0)
        try:
            updated = recipes.adjust(self.recipe, action.name, action.value, poured, elapsed)
        except ValueError as e:
            self.guard.offer("refused", now_ms, str(e))
            return
        except Exception:
            self.guard.offer("refused", now_ms, "暂时改不了，继续按原配方")
            return
        confirm = {
            "set_water": f"好，总水量 {updated.water_g:.0f} 克", "set_stages": f"好，改成 {len(updated.stages)} 段",
            "set_temp": f"好，水温 {updated.temp_c}", "set_dose": f"好，粉{updated.dose_g:g}克，水{updated.water_g:.0f}克",
        }.get(action.name)
        if not confirm:
            self.guard.offer("refused", now_ms, "这个参数暂时改不了")
            return
        next_base = self._base_recipe
        if not self.brew:
            try:
                if self.dose.dose_g is None or action.name == "set_dose":
                    next_base = updated
                elif action.name == "set_water":
                    next_base = recipes.with_dose(updated, self._base_recipe.dose_g)
                else:
                    next_base = recipes.adjust(self._base_recipe, action.name, action.value)
            except ValueError as e:
                self.guard.offer("refused", now_ms, str(e))
                return
            except Exception:
                self.guard.offer("refused", now_ms, "暂时改不了，继续按原配方")
                return
        self.recipe = updated
        if self.brew:
            self.brew.recipe, self._announced = self.recipe, -1
        else:
            self._base_recipe = next_base
        self.guard.offer("adjusted", now_ms, confirm)

    # --- outputs -------------------------------------------------------------------------------

    def _scale_gone(self, now_ms: int) -> bool:
        return self._scale_ms is None or now_ms - self._scale_ms > LOST_MS

    def _bloom(self, now_ms: int) -> bool:
        """Between the first and the second pour, when bubbles and dry spots mean something."""
        index, state, _ = self.brew.position(now_ms)
        return len(self.recipe.stages) > 1 and (index == 0 or index == 1 and state == "rest")

    def context(self, now_ms: int) -> dict:
        """Plain facts for model prompts and offline answers."""
        plan = self.recipe
        facts = {"phase": self.phase.value, "dose_g": plan.dose_g, "water_g": plan.water_g, "temp_c": plan.temp_c,
                 "stages": len(plan.stages), "total_s": plan.total_s}
        if self.brew:
            index, state, wait = self.brew.position(now_ms)
            facts |= {"timer_s": round(self.brew.timer_ms(now_ms) / 1000, 1), "weight_g": round(self.brew.weight_g, 1),
                      "flow_gps": round(max(0.0, self.brew.flow_gps), 1), "stage": index + 1, "state": "hold" if self._holding else state,
                      "target_g": plan.stages[index].target_g, "wait_s": round(wait), "bloom": self._bloom(now_ms)}
        if self.end:
            facts["next_cup"] = self.advice()[1]
        if self.brief and self.phase is not Phase.BREWING:  # so that "what did we change last time?" has an answer
            last = self.brief["last"]
            facts["last_cup"] = {"score": last["score"], "of": FULL, "taste": last["taste_word"], "advice": last["next_cup"], "cups": self.brief["cups"]}
        return facts

    def advice(self) -> tuple[Score, str]:
        """Score and the one change for the next cup, from whatever evidence exists so far."""
        end_s = self._drained_s or self.end["timer_ms"] / 1000
        result = score(self.recipe, pours(self.brew.points), self.end["water_g"], end_s, self.bed, self.seen)
        return result, next_cup(self.recipe, end_s, self.bed, self.taste, self.seen, result)

    def _banner(self, now_ms: int) -> tuple[str, str]:
        if self._cue and now_ms - self._cue.t_ms < BANNER_MS:
            return self._cue.text, self._cue.level
        if self.phase is Phase.IDLE:
            return self.hint, "info"
        if self.phase is Phase.BEAN_SCAN:
            return ("把豆袋正面放进框里" if self._read_ms is None else "认出来了"), "info"
        if self.phase is Phase.PREP_DOSE:
            return ("可以开始注水" if self.dose.dose_g else "放好粉，稳住一秒"), "info"
        if self.phase is Phase.POST_BREW_REVIEW:
            if self.end.get("told") or not self.provider:
                return self.advice()[1], "info"
            return ("正在看粉床" if self._taste_asked is None else POLICIES["ask_taste"].text), "info"
        index, state, _ = self.brew.position(now_ms)
        if self._holding:
            return "液面还高，先等等", "warn"
        return {"pour": f"稳稳注到 {self.recipe.stages[index].target_g:.0f} 克", "rest": "停水，等下一段", "drain": "等它滴完"}[state], "info"

    def _eye(self, now_ms: int) -> dict:
        """What the camera is worth right now, and whose judgement it was. By the scale alone unless a recent picture was good."""
        code, acted_ms = self._acted
        model = self.provider.credit("vision") if self.provider else "外部画面"
        if self._holding:
            badge, level, did = "高液面停", "act", f"液面高，推迟 {(self.brew.hold_ms - self._hold_from + 999) // 1000} 秒"
        elif now_ms - acted_ms < BANNER_MS:
            (badge, did), level = EYES[code], "act"
        elif self.gate.fault_ms < BLIND_MS and now_ms - self._looked_ms < LOOK_LASTS_MS:
            badge, level, did = "视觉正常", "ok", f"{(now_ms - self._looked_ms) / 1000:.0f} 秒前看过画面"
        else:
            return {"eye": "仅按秤走"}
        return {"eye": badge, "eye_level": level, "credit": f"{model} · {did}"}

    def view(self, now_ms: int) -> HudView:
        banner, level = self._banner(now_ms)
        gone = self._scale_gone(now_ms)
        status = ("秤断开" if self._scale_ms is not None else "秤未连接") if gone else "秤在线" + (f" {self._battery}%" if self._battery is not None else "")
        common = {"phase": self.phase, "banner": banner, "level": level, "status": status, "bean": self.bean, "recipe": self.recipe,
                  "buttons": touch_buttons(self.phase, can_scan=self.provider is not None, can_listen=self.can_listen),
                  "history": self.brief["line"] if self.brief else ""}
        if self.phase is Phase.BREWING:
            index, state, wait = self.brew.position(now_ms)
            return HudView(**common, weight_g=None if self.brew.lost(now_ms) else self.brew.weight_g, flow_gps=self.brew.flow_gps,
                           timer_s=self.brew.timer_ms(now_ms) / 1000, stage=index, state="hold" if self._holding else state, wait_s=wait,
                           **self._eye(now_ms))
        if self.phase is Phase.POST_BREW_REVIEW:
            result, _ = self.advice()
            return HudView(**common, weight_g=self.end["water_g"], timer_s=self.end["timer_ms"] / 1000, bed=self.bed,
                           scores=(result.bloom, result.flow, result.finish), taste=self.taste.verdict if self.taste else "",
                           credit=f"{self.provider.credit('bed')} · 看过粉床" if self.provider and self.bed and self.bed.confidence else "")
        if self.phase is Phase.BEAN_SCAN:  # the bean from before the scan is not what this label says
            return HudView(**common | {"bean": self.bean if self._read_ms is not None else None}, photo=self._frame,
                           credit=self._read_note.partition(" · ")[0] if self._read_ms is not None else "")
        return HudView(**common, weight_g=self.reading and self.reading[1].weight_cg / 100, lock=self.dose.progress, dose_g=self.dose.dose_g, credit=self._read_note)

    def trail(self) -> dict:
        """What was said, heard and asked of the models since this cup began."""
        return {"cues": list(self._log["cues"]), "model_calls": list(self._log["calls"]), "voice": list(self._log["voice"])}

    def audit(self) -> dict:
        """Everything needed to check why the coach said what it said. No pictures, no audio, no keys."""
        result, change = self.advice()
        plan = asdict(self.recipe)
        bean = {k: v for k, v in asdict(self.bean).items() if k not in ("recipe", "by")} if self.bean else None
        trace, every, trail = [], -1000, self.trail()
        for t, w, f in self.brew.points:
            if t - every >= 1000:
                trace.append([t, w, f])
                every = t
        return {
            "schema": "shared-pour-coach/audit@1", "session": self.session, "provider": self.provider.name if self.provider else "none",
            "bean": bean, "recipe": plan, "dose": {"g": self.dose.dose_g or plan["dose_g"], "source": self.dose.source or "recipe"},
            "brew": {**{k: v for k, v in self.end.items() if k != "told"}, "drained_s": self._drained_s, "held_ms": self.brew.hold_ms,
                     "pours": [asdict(p) for p in pours(self.brew.points)], "points": trace},
            "visual_issues": sorted(self.seen), "bed": asdict(self.bed) if self.bed else None, "taste": asdict(self.taste) if self.taste else None,
            "score": asdict(result), "next_cup": change, "cues": trail["cues"], "suppressed": dict(sorted(self.guard.suppressed.items())),
            "vision_gate": {"frames": self.gate.frames, "calls": dict(self.gate.calls), "rejected": dict(self.gate.rejected)},
            "model_calls": trail["model_calls"], "voice": trail["voice"]}
