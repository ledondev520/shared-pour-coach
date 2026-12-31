"""What each model call changed, and the texts for the S2 submission form."""
import json
import unittest
from unittest import mock

from support import KEY, environment

from scenarios import BEAN3, THREE, brew
from shared_pour_coach import submission
from shared_pour_coach.evidence import explain, summary
from shared_pour_coach.hal.scale import load_replay
from shared_pour_coach.providers import MODELS
from shared_pour_coach.providers.offline import OfflineProvider
from shared_pour_coach.session import DEMO, run_replay
from shared_pour_coach.store import BrewStore


class EvidenceTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.audit = run_replay(load_replay(DEMO), OfflineProvider(), folder=DEMO.parent).completed[0]

    def test_each_change_is_credited_to_the_call_before_it(self):
        calls = explain(self.audit)
        self.assertEqual(len(calls), len(self.audit["model_calls"]))
        changed = [(c["role"], c["changed"]) for c in calls if c["changed"]]
        self.assertEqual(changed, [("ocr", "没看清，靠近一点再试"), ("ocr", "认出来了，水温 90 度"), ("omni", "鼓泡很足，豆子新鲜。"), ("vision", "水流偏外，收回中心"),
                                   ("router", "好，总水量 220 克"), ("vision", "液面还高，先等等"), ("vision", "滴完了，拿起滤杯"), ("bed", "收尾 -1：粉床不平"),
                                   ("router", "下杯研磨细半格，水流收在中心")])
        by_cue = {cue["text"]: cue["t_ms"] for cue in self.audit["cues"]}
        for call in calls:
            if call["changed"] in by_cue:  # an answer cannot change what was said before it arrived
                self.assertLessEqual(call["t_ms"] + call["latency_ms"], by_cue[call["changed"]])

    def test_the_scale_alone_credits_nobody(self):
        self.assertEqual(explain(run_replay(load_replay(DEMO), None).completed[0]), [])

    def test_an_answer_that_was_not_used_changed_nothing(self):
        unused = self.audit | {"model_calls": [c | {"used": False} for c in self.audit["model_calls"]]}
        self.assertEqual([c["changed"] for c in explain(unused) if c["changed"]], [])

    def test_a_failed_call_says_so(self):
        self.assertEqual(summary({"role": "vision", "result": {}, "error": "超时", "t_ms": 0}, {}), "没有答案：超时")
        self.assertEqual(summary({"role": "vision", "result": {"view": "steam"}, "error": "", "t_ms": 0}, {}), "蒸汽挡住了")


class SubmissionTest(unittest.TestCase):
    def test_the_four_fields(self):
        found = submission.build()
        self.assertEqual(list(found["fields"]), ["作品介绍", "MiniCPM 承担角色", "实践过程与结论", "能力边界与失败案例"])
        self.assertEqual(found, submission.build())
        self.assertEqual(json.loads(json.dumps(found)), found)
        for name, text in found["fields"].items():
            self.assertIn(f"## {name}（{found['asked'][name]}）\n\n{text}", found["markdown"])
        roles = found["fields"]["MiniCPM 承担角色"]
        for model in MODELS.values():
            self.assertIn(model, roles)
        self.assertIn("规则代替模型作答", roles)
        result = json.loads(submission.RESULT.read_text(encoding="utf-8"))["summary"]["coach"]["skills"].values()
        checks = f"{sum(s['passed'] for s in result)}/{sum(s['total'] for s in result)}"
        for figures in ("275 帧画面里只送出 36 帧", "57 个合成场景", checks, "上次偏酸，研磨细半格", "不是 MiniCPM 的识别准确率"):
            self.assertIn(figures, found["fields"]["实践过程与结论"])
        self.assertIn("松果 CAM", "".join(submission.UNPROVEN))
        for line in submission.UNPROVEN:
            self.assertIn(line, found["fields"]["能力边界与失败案例"])
        self.assertTrue(any("演示视频" in line for line in found["missing"]))

    def test_cups_of_this_machine_come_without_the_brewers_words(self):
        store = BrewStore()
        self.addCleanup(store.close)
        for verdict in ("sour_weak", "balanced"):
            run_replay(brew(THREE)[0], OfflineProvider(), bean=BEAN3, store=store)
            store.add_taste(verdict, "张三说有点酸", BEAN3)
        found = submission.build(store)
        self.assertEqual(found["evidence"]["local"]["cups"], 2)
        self.assertIn("2 杯", found["fields"]["实践过程与结论"])
        self.assertNotIn("张三", json.dumps(found, ensure_ascii=False))

    def test_private_things_are_taken_out(self):
        with environment(MAP_API_KEY=KEY, SOME_TOKEN="plain-looking-value", OTHER_SECRET="short"):
            for text, clean in ((f"key {KEY}!", "key [密钥]!"), ("plain-looking-value", "[密钥]"), ("a short cup", "a short cup"),
                                ("sk-" + "a1" * 12, "[密钥]"), ("ghp_" + "Z9" * 12, "[密钥]"), ("Authorization: Bearer abc.def-123456", "Authorization: [密钥]"),
                                ("写给 somebody+1@mail.example.com。", "写给 [邮箱]。"), ("/root/projects/x", "~/projects/x"), ("/home/koya/runs", "~/runs"), ("/Users/k/runs", "~/runs"),
                                ("秤 A1:B2:C3:D4:E5:F6", "秤 [设备地址]"), ("电话 13800138000", "电话 [手机号]"),
                                ("15.2 克，0:38，2026-12-18", "15.2 克，0:38，2026-12-18"), (submission.FORM, submission.FORM), (submission.SHOWCASE, submission.SHOWCASE)):
                self.assertEqual(submission.redact(text), clean)
            self.assertEqual(submission.redact({"a": [KEY, 3, None, (KEY,)]}), {"a": ["[密钥]", 3, None, ["[密钥]"]]})

    def test_a_key_that_slipped_into_the_evidence_does_not_get_out(self):
        store = mock.Mock()
        store.progress.return_value = [{"bean": f"豆 {KEY} me@example.com", "cups": [{"score": 9}, {"score": 12}]}]
        with environment(MAP_API_KEY=KEY):
            text = json.dumps(submission.build(store), ensure_ascii=False)
        self.assertNotIn(KEY, text)
        self.assertNotIn("me@example.com", text)
        self.assertIn("豆 [密钥] [邮箱] 9/15 → 12/15", text)

    def test_outside_a_checkout(self):
        with mock.patch.object(submission, "RESULT", submission.REPO / "gone.json"), self.assertRaisesRegex(RuntimeError, "git clone"):
            submission.build()


if __name__ == "__main__":
    unittest.main()
