import unittest

import support  # noqa: F401 - sets the import path

from scenarios import TEN
from shared_pour_coach import recipe
from shared_pour_coach.recipe import adjust, default_recipe, from_status, plan, with_dose


def targets(r) -> list[float]:
    return [s.target_g for s in r.stages]


class ReadRecipeTest(unittest.TestCase):
    def test_the_bars_own_ten_stage_prose(self):
        self.assertEqual(targets(TEN), [30, 58, 86, 114, 141.7, 169.3, 197, 224.7, 252.3, 280])
        self.assertEqual((TEN.total_s, TEN.temp_c, TEN.stages[0].label, TEN.stages[9].label), (180, "91-92°C", "闷蒸", "第 10 段"))
        starts = [s.start_s for s in TEN.stages]
        self.assertEqual(starts, sorted(set(starts)))
        self.assertTrue(20 <= starts[1] <= 35 and starts[-1] < 150, starts)

    def test_steps_that_do_not_add_up_fall_back_to_a_plan(self):
        base = {"dose_g": 15, "water_g": 240, "target_time": "2:30"}
        for steps in (None, [], ["随便冲"], ["0:00 注水至 40 克", "0:30 注水至 120 克"], ["0:00 注水至 40 克", "0:30 注水至 30 克", "1:00 注水至 240 克"],
                      ["第 1 至第 99 段累计 240 克"], [None, 5]):
            got = from_status(base | {"steps": steps})
            self.assertEqual((len(got.stages), got.stages[-1].target_g), (3, 240), steps)

    def test_unusable_recipes(self):
        for raw in (None, {}, [], {"dose_g": "x", "water_g": 240}, {"dose_g": 2, "water_g": 30}, {"dose_g": 15, "water_g": 900}, {"dose_g": 15, "water_g": None}):
            self.assertIsNone(from_status(raw), raw)


class PlanTest(unittest.TestCase):
    def test_default(self):
        got = default_recipe()
        self.assertEqual((got.dose_g, got.water_g, targets(got), [s.start_s for s in got.stages]), (15, 240, [37.5, 138.8, 240], [0, 30, 75]))
        self.assertEqual([default_recipe(process=p).temp_c for p in ("水洗", "日晒", "厌氧水洗", "")], ["92°C", "90°C", "90°C", "92°C"])

    def test_every_size_ends_at_the_water(self):
        for dose, water, count in ((5, 60, 1), (15, 240, 3), (45, 600, 12), (12, 180, 5)):
            stages = plan(dose, water, count)
            self.assertEqual((len(stages), stages[-1].target_g), (count, water))

    def test_dose_scales_the_water(self):
        got = with_dose(default_recipe(), 18.0)
        self.assertEqual((got.water_g, got.stages[-1].target_g, got.ratio), (288, 288, 16))
        self.assertEqual([s.start_s for s in got.stages], [0, 30, 75])


class AdjustTest(unittest.TestCase):
    def setUp(self):
        self.plan = default_recipe()

    def test_before_the_brew(self):
        self.assertEqual(targets(adjust(self.plan, "set_water", 300))[-1], 300)
        self.assertEqual(len(adjust(self.plan, "set_stages", 5).stages), 5)
        self.assertEqual(adjust(self.plan, "set_temp", 88).temp_c, "88°C")
        self.assertEqual(adjust(self.plan, "set_dose", 20).water_g, 320)
        for dose in (5, 45):  # the smallest and the largest dose that can be weighed: their usual water has to be allowed
            water = default_recipe(dose).water_g
            self.assertEqual(adjust(self.plan, "set_water", water).water_g, water)

    def test_during_the_brew_what_is_poured_stays(self):
        got = adjust(self.plan, "set_water", 220, poured_g=140, elapsed_s=60)
        self.assertEqual((got.stages[:2], targets(got)[-1], got.water_g), (self.plan.stages[:2], 220, 220))
        more = adjust(self.plan, "set_stages", 4, poured_g=139, elapsed_s=60)
        self.assertEqual((len(more.stages), more.stages[:2], targets(more)[-1]), (4, self.plan.stages[:2], 240))

    def test_refusals_can_be_spoken(self):
        for args, why in ((("set_water", 900), "60 到 800"), (("set_water", None), "60 到 800"), (("set_temp", 20), "80 到 100"), (("set_stages", 0), "1 到 12"),
                          (("set_water", 120, 140), "已经注了 140 克"), (("set_dose", 18, 50), "粉量不能再改"), (("set_water", 300, 240), "水已经注完"),
                          (("set_stages", 1, 139), "改不成 1 段")):
            with self.assertRaisesRegex(ValueError, why):
                adjust(self.plan, *args)


class StepWordsTest(unittest.TestCase):
    def test_flow_and_pause(self):
        got = recipe.parse_steps(["0:00 以每秒 5 克注到 50 克，停顿 20 秒", "再注到 150 克", "1:30 注到 240 g，6 g/s"], 150)
        self.assertEqual([(s.start_s, s.target_g, s.pour_s) for s in got], [(0, 50, 10), (30, 150, 25), (90, 240, 15)])


if __name__ == "__main__":
    unittest.main()
