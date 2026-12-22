import json
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from dota_patch_sync.render import hero_lines, upgrade_effect
from dota_patch_sync.sync import sync, write_text
from dota_patch_sync.upgrades import UpgradeStatus
from dota_patch_sync.validation import Validation
from dota_patch_sync.valve import SyncError
from dota_patch_sync.values import resolve_effect
from test_publish import contents
from test_sync import FakeValve, ability, special


def effect(text, *rows, key="scepter"):
    return resolve_effect({"special_values": rows}, key, text)


def cooldown(base, variant):
    return special("AbilityCooldown", base, values_scepter=variant)


class ValueTests(unittest.TestCase):
    def test_mars_and_unproven_duration(self):
        result = effect("Lowers cooldown by %bonus_AbilityCooldown%s and increases duration.",
                        cooldown([105, 95, 85], [10]), special("duration", [5.5], values_scepter=[1]))
        self.assertEqual(result.text, "Lowers cooldown by 10s and increases duration.")
        self.assertEqual(result.lines()[1], "Cooldown | Base: 105 / 95 / 85 s | Change: -10 s | Final: 95 / 85 / 75 s")
        self.assertIn("Final value: unknown", result.lines()[2])
        self.assertNotIn("6.5", result.lines()[2])

    def test_night_stalker_and_pudge(self):
        night = effect("%bonus_bonus_movement_speed_pct_night%%% and %bonus_bonus_attack_speed_night%",
                       special("bonus_movement_speed_pct_night", [24], values_scepter=[15]),
                       special("bonus_attack_speed_night", [38], values_scepter=[70]))
        self.assertEqual(night.text, "15% and 70")
        rot = effect("Radius by %bonus_rot_radius%, damage by %bonus_rot_damage%",
                     special("rot_radius", [250], values_scepter=[200]),
                     special("rot_damage", [30, 60, 90, 120], values_scepter=[90]))
        self.assertEqual(rot.text, "Radius by 200, damage by 90")

    def test_bane_no_cross_ability_or_cross_variant_substitution(self):
        token = "%bonus_AbilityCooldown%"
        grip = cooldown([125, 110, 95], [35])
        sap = special("AbilityCooldown", [17, 15, 13, 11], values_shard=[4], values_scepter=[])
        self.assertEqual(effect(token, grip).text, "35")
        self.assertEqual(effect(token, sap, key="shard").text, "4")
        for result in (effect(token, grip, key="shard"), effect(token, sap), effect(token)):
            self.assertEqual(result.text, token + " [unresolved]")
            self.assertTrue(result.tokens[0]["reason"])

    def test_exact_precedes_one_prefix_and_case_collisions_are_ambiguous(self):
        x = special("x", [80], values_scepter=[0])
        exact = special("BONUS_X", [7])
        self.assertEqual(effect("{s:bonus_x}", x, exact).text, "7")
        self.assertEqual(effect("%bonus_X%", x).text, "0")
        self.assertIn("[unresolved]", effect("%bonus_bonus_x%", x).text)
        duplicate = special("X", [13], values_scepter=[4])
        for token in ("%X%", "%bonus_x%"):
            self.assertEqual(effect(token, x, duplicate).text, token + " [ambiguous]")

    def test_explicit_tooltip_after_by_is_not_a_missing_bonus(self):
        text = effect("Increases radius by %scepter_puddle_radius_tooltip%%%.",
                      special("scepter_puddle_radius_tooltip", [75]))
        self.assertEqual(text.text, "Increases radius by 75%.")
        missing = effect("Reduces cooldown by %AbilityCooldown%s.", cooldown([90], []))
        self.assertIn("[unresolved]", missing.text)

    def test_missing_modifier_is_not_the_base_stat_even_without_seconds(self):
        for key in ("scepter", "shard"):
            for text, field in (
                ("Reduces cooldown by %AbilityCooldown%%%.", "AbilityCooldown"),
                ("Cooldown is reduced by {s:AbilityCooldown}%.", "AbilityCooldown"),
                ("Increases duration by %duration%.", "duration"),
                ("Raises cast range by %AbilityCastRange% units.", "AbilityCastRange"),
                ("Increases radius by %radius%%%.", "radius"),
            ):
                with self.subTest(text=text, key=key):
                    row = special(field, [90], **{f"values_{key}": []})
                    result = effect(text, row, key=key)
                    self.assertNotIn("90", result.text)
                    self.assertIn("[unresolved]", result.text)
                    self.assertEqual(result.tokens[0]["status"], "unresolved")
                    self.assertIn(f"values_{key}", result.tokens[0]["reason"])

    def test_modifier_tooltip_and_ordinary_stat_remain_resolvable(self):
        result = effect("Reduces cooldown by %cooldown_reduction_tooltip%%%. Cooldown: %AbilityCooldown%s.",
                        cooldown([90], []), special("cooldown_reduction_tooltip", [15], is_percentage=True))
        self.assertEqual(result.text, "Reduces cooldown by 15%. Cooldown: 90s.")

    def test_unit_conflicts_block_calculation_in_both_directions(self):
        for suffix, percentage in (("s", True), (" seconds", True), ("%%", False)):
            with self.subTest(suffix=suffix):
                row = dict(cooldown([90], [10]), is_percentage=percentage)
                result = effect(f"Lowers cooldown by %bonus_AbilityCooldown%{suffix}.", row)
                self.assertIn("Final value: unknown", result.lines()[1])
                self.assertIn("is_percentage", result.tokens[0]["reason"])
                self.assertIsNone(result.parameters[0].final)
                self.assertEqual(result.parameters[0].operation, "unknown")
        valid = effect("Lowers cooldown by %bonus_AbilityCooldown%s.",
                       dict(cooldown([90], [10]), is_percentage=False))
        self.assertEqual(valid.parameters[0].final, ["80"])

    def test_unknown_multiplier_or_condition_keeps_only_change(self):
        clause = "Lowers cooldown by %bonus_AbilityCooldown%s"
        for text in (f"{clause} per stack.", f"{clause} per enemy hit.", f"{clause} per charge.",
                     f"{clause} for each ally.", f"When active, {clause}.", f"{clause} if active.",
                     f"{clause}. {clause} per charge."):
            with self.subTest(text=text):
                result = effect(text, cooldown([90], [10]))
                self.assertIn("10s", result.text)
                self.assertIn("Final value: unknown", result.lines()[1])
                self.assertIn("multiplier", result.parameters[0].reason)
                self.assertIsNone(result.parameters[0].final)
        separate = effect(f"Gain damage per stack. {clause}. If active, gain armor.", cooldown([90], [10]))
        self.assertEqual(separate.parameters[0].final, ["80"])

    def test_equal_arrays_do_not_establish_a_final_value(self):
        result = effect("Up to %max_impale_targets% heroes",
                        special("max_impale_targets", [1], values_shard=[1]), key="shard")
        self.assertIn("[ambiguous]", result.text)
        self.assertIn("Base: 1 | values_shard: 1 | Final value: unknown", result.lines()[1])

    def test_add_replace_and_level_alignment(self):
        added = effect("Increases duration by {s:bonus_duration} seconds.",
                       special("duration", [0.1, 5.5], values_scepter=[0.2, 1]))
        self.assertEqual(added.parameters[0].final, ["0.3", "6.5"])
        replaced = effect("Lowers cooldown to %bonus_AbilityCooldown%s", cooldown([90, 85], [55]))
        self.assertEqual(replaced.parameters[0].final, ["55", "55"])
        mismatch = effect("Reduces cooldown by %bonus_AbilityCooldown%s", cooldown([90, 80, 70], [1, 2]))
        self.assertIsNone(mismatch.parameters[0].final)

    def test_insufficient_evidence(self):
        for text, delta in [
            ("Reduces cooldown by %bonus_AbilityCooldown%%%", 5),
            ("Reduces duration by %bonus_AbilityCooldown%s", 5),
            ("Reduces cooldown by %bonus_AbilityCooldown% percentage points", 5),
            ("Reduces cooldown by %bonus_AbilityCooldown%s", -5),
            ("Reduces cooldown by -%bonus_AbilityCooldown%s", -5),
            ("Cooldown: %bonus_AbilityCooldown%s", 5),
        ]:
            with self.subTest(text=text, delta=delta):
                result = effect(text, cooldown([10], [delta]))
                self.assertNotIn("--", result.text)
                self.assertIsNone(result.parameters[0].final)

    def test_html_and_multiline_granted(self):
        row = ability(1, "new", "New", desc_loc="<b>Grants</b><br> %bonus_speed%%% speed.",
                      special_values=[special("speed", [15], values_shard=[-2.5])])
        result = upgrade_effect(row, "shard", UpgradeStatus.GRANTED)
        self.assertEqual(result.text, "Grants\n-2.5% speed.")
        self.assertEqual(len(result.tokens), 1)


class StagedEffectTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.output = self.root / "data"
        self.feed = FakeValve()
        self.enterContext(patch("dota_patch_sync.valve.urlopen", side_effect=self.feed))
        self.hero = self.feed.hero
        self.hero["abilities"] = [
            ability(30, "mars_bulwark", "Bulwark", ability_has_scepter=False,
                    ability_is_granted_by_scepter=False, scepter_loc="Creates soldiers."),
            ability(31, "mars_arena_of_blood", "Arena Of Blood", ability_has_scepter=True,
                    scepter_loc="Lowers cooldown by %bonus_AbilityCooldown%s.",
                    special_values=[cooldown([105, 95, 85], [10])]),
        ]

    def build(self):
        sync(self.output, progress=lambda _: None)

    def test_missing_modifier_and_inconsistent_units_are_diagnosed(self):
        arena = self.hero["abilities"][1]
        for text, row, code, reason in (
            ("Reduces cooldown by %AbilityCooldown%%%.", cooldown([90], []),
             "UPGRADE_VALUE_UNRESOLVED", "Missing values_scepter"),
            ("Lowers cooldown by %bonus_AbilityCooldown%s.", dict(cooldown([90], [10]), is_percentage=True),
             "UPGRADE_VALUE_AMBIGUOUS", "is_percentage"),
        ):
            with self.subTest(text=text):
                arena.update(scepter_loc=text, special_values=[row])
                self.build()
                report = json.loads(Path("reports/validation.json").read_text(encoding="utf-8"))
                warning, = [issue for issue in report["issues"] if issue["code"] == code]
                self.assertEqual(warning["severity"], "warning")
                self.assertIn(reason, warning["reason"])
                self.assertEqual(report["summary"]["calculated_finals"], 0)
                txt = (self.output / "heroes/test-hero.txt").read_text(encoding="utf-8")
                self.assertNotIn("Reduces cooldown by 90%", txt)
                self.assertNotIn("Final: 80 s", txt)
                if "is_percentage" in row:
                    self.assertEqual(txt.count("Final value: unknown"), 2)

    def test_bad_staged_text_blocks_replacement(self):
        self.build()
        before = contents(self.root / "data")
        correct = "Lowers cooldown by 10s."
        for old, new in ((correct, "Creates soldiers."), (correct, ""),
                         ("### Bulwark", "### Bulwark\nAghanim's Scepter: Creates soldiers."),
                         ("95 / 85 / 75 s", "95 / 85 / 65 s"),
                         ("Aghanim's Scepter: " + correct, "Aghanim's Scepter: Incorrect.")):
            def corrupt(path, lines):
                write_text(path, lines)
                if path.parent.name == "heroes":
                    raw = path.read_text(encoding="utf-8")
                    self.assertIn(old, raw)
                    path.write_text(raw.replace(old, new, 1), encoding="utf-8")

            with (self.subTest(old=old, new=new), patch("dota_patch_sync.sync.write_text", corrupt),
                  self.assertRaisesRegex(SyncError, "UPGRADE_RENDER_MISMATCH")):
                self.build()
            self.assertEqual(contents(self.output), before)
            report = json.loads(Path("reports/validation.json").read_text(encoding="utf-8"))
            error, = [issue for issue in report["issues"] if issue["severity"] == "error"]
            self.assertEqual(error["upgrade_type"], "scepter")
            self.assertTrue(error["reason"])
            self.assertEqual(report["summary"]["tokens_found"], 1)
            self.assertEqual(report["summary"]["calculated_finals"], 1)

    def test_same_text_in_other_context_and_duplicate_names(self):
        self.hero["abilities"][0]["desc_loc"] = "Creates soldiers."
        self.hero["abilities"][1]["ability_is_innate"] = True
        self.hero["facet_abilities"] = [
            ability(32, "other_arena", "Arena Of Blood", ability_is_granted_by_scepter=True,
                    desc_loc="Creates soldiers.<br>Second line."),
        ]
        text = "\n".join(hero_lines(self.hero, "12.3", []))
        check = Validation("12.3")
        check.check_hero(self.hero, text)
        self.assertEqual(check.summary()["errors"], 0)
        self.assertIn("Creates soldiers.\nSecond line.", text)
        self.assertEqual(check.summary()["tokens_found"], 1)
