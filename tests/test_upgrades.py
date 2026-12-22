import copy
import json
import unittest
from pathlib import Path

from dota_patch_sync.render import hero_lines, item_lines
from dota_patch_sync.upgrades import UpgradeStatus as Status, classify_upgrade
from dota_patch_sync.validation import Validation
from dota_patch_sync.valve import validate_ability
from test_sync import ability, item, special


class ClassificationTests(unittest.TestCase):
    def test_evidence_precedence(self):
        missing = object()
        cases = [
            (True, False, "effect", [5], Status.UPGRADED),
            (True, False, "", [], Status.UPGRADED),
            (False, True, "", [], Status.GRANTED),
            (True, True, "effect", [5], Status.GRANTED),
            (False, False, "effect", [], Status.CONFLICT),
            (False, False, "effect", [5], Status.CONFLICT),
            (False, False, "", [5], Status.RELATED_VALUES),
            (False, False, "", [], Status.NONE),
            (missing, missing, "effect", [], Status.UNKNOWN),
            (missing, False, "effect", [], Status.UNKNOWN),
            (True, missing, "effect", [], Status.UPGRADED),
            (missing, True, "", [], Status.GRANTED),
            (False, False, "  \t ", [], Status.NONE),
            (False, False, "", [0], Status.RELATED_VALUES),
        ]
        for key in ("scepter", "shard"):
            for has, granted, text, values, expected in cases:
                with self.subTest(key=key, has=has, granted=granted, text=text, values=values):
                    row = {f"{key}_loc": text, "special_values": [{f"values_{key}": values}]}
                    if has is not missing:
                        row[f"ability_has_{key}"] = has
                    if granted is not missing:
                        row[f"ability_is_granted_by_{key}"] = granted
                    before = copy.deepcopy(row)
                    self.assertIs(classify_upgrade(row, key), expected)
                    self.assertEqual(row, before)

    def test_only_boolean_flags_are_valid(self):
        for key in ("scepter", "shard"):
            for invalid in (0, 1, "0", "false", "true", 1.0, None, [], {}):
                for has, granted in ((invalid, False), (False, invalid)):
                    with self.subTest(has=has, granted=granted):
                        row = {f"ability_has_{key}": has, f"ability_is_granted_by_{key}": granted}
                        self.assertIs(classify_upgrade(row, key), Status.UNKNOWN)
                        row[f"ability_has_{key}"] = True
                        self.assertIs(classify_upgrade(row, key), Status.UPGRADED)

    def test_independent_upgrade_types(self):
        row = dict(ability_has_shard=True, ability_has_scepter=False,
                   ability_is_granted_by_scepter=False, scepter_loc="Stale")
        self.assertIs(classify_upgrade(row, "scepter"), Status.CONFLICT)
        self.assertIs(classify_upgrade(row, "shard"), Status.UPGRADED)
        with self.assertRaises(ValueError):
            classify_upgrade(row, "unknown")


class HeroTests(unittest.TestCase):
    def setUp(self):
        path = Path(__file__).with_name("fixtures") / "aghanim.json"
        self.heroes = {h["name_loc"]: h for h in json.loads(path.read_text(encoding="utf-8"))}
        self.validation = Validation("12.3")

    def render(self, name):
        hero = self.heroes[name]
        before = copy.deepcopy(hero)
        for row in hero["abilities"] + hero.get("facet_abilities", []):
            validate_ability(row, name)
        text = "\n".join(hero_lines(hero, "12.3", ["example"]))
        self.validation.check_hero(hero, text)
        self.assertEqual(self.validation.summary()["errors"], 0)
        self.assertEqual(before, hero)
        return text

    def test_mars(self):
        text = self.render("Mars")
        self.assertIn("Source: example\n\n## Verified Aghanim's upgrades", text)
        self.assertEqual(text.count("Aghanim's Scepter\n"), 1)
        self.assertEqual(text.count("Aghanim's Shard\n"), 1)
        summary, cards = text.split("## Hero attributes")
        self.assertIn("Upgraded abilities:\n- Arena Of Blood\n\nGranted abilities:\n- None", summary)
        self.assertIn("Effect — Arena Of Blood:\nLowers cooldown", summary)
        self.assertIn("## Data quality warnings\n\n- Bulwark: Unconfirmed Scepter", summary)
        self.assertNotIn("invulnerable soldiers", text)
        self.assertIn("Ability has scepter: no", cards)
        self.assertIn("Ability is granted by scepter: no", cards)
        self.assertIn("Aghanim's Scepter: Lowers cooldown", cards)

    def test_sand_king(self):
        text = self.render("Sand King")
        scepter, shard = text.split("## Data quality warnings")[0].split("### Aghanim's Shard")
        self.assertIn("- Burrowstrike", scepter)
        self.assertNotIn("Epicenter", scepter)
        self.assertIn("- Epicenter", shard)
        self.assertNotIn("Stinger", shard)
        self.assertNotIn("When the pulses start", text)
        self.assertNotIn("Caustic Finale explosion", text)
        self.assertIn("Every few seconds", text)

    def test_granted_uses_base_description_and_related_values_stay_separate(self):
        text = self.render("Dark Seer")
        verified = text.split("## Data quality warnings")[0]
        self.assertIn("Granted abilities:\n- Normal Punch", verified)
        self.assertIn("Effect — Normal Punch:\nNormal Punch base description.", verified)
        self.assertNotIn("Wall of Replica", verified)
        self.assertIn("Related Scepter values (unconfirmed direct upgrade): 2", text)
        self.assertIn("may refer to another ability", text)
        self.assertEqual(self.validation.summary()["missing_descriptions"], 0)

    def test_slardar_preserves_related_and_conflicting_numbers(self):
        text = self.render("Slardar")
        self.assertNotIn("Corrosive Haze", text.split("## Data quality warnings")[0])
        self.assertNotIn("Increases Slithereen Crush radius", text)
        for number in ("1.8", "5"):
            self.assertIn(f"Related Scepter values (unconfirmed direct upgrade): {number}", text)

    def test_multiple_upgrades_innate_and_granted_facet_abilities(self):
        hero = self.heroes["Dawnbreaker"]
        hero["facet_abilities"] = [
            ability(i, f"facet_{i}", f"Facet {i}", ability_is_granted_by_scepter=True,
                    ability_has_scepter=True, desc_loc="Base description.") for i in (1, 2)
        ]
        text = self.render("Dawnbreaker")
        self.assertIn("Upgraded abilities:\n- Break of Dawn\n- Solar Guardian", text)
        self.assertIn("Granted abilities:\n- Facet 1\n- Facet 2", text)
        self.assertIn("## Innate\n### Break of Dawn", text)
        self.assertIn("## Facet abilities\n### Facet 1", text)
        self.assertEqual(self.validation.summary()["granted_abilities"], 2)

    def test_html_line_break_does_not_split_a_verified_list_entry(self):
        self.heroes["Mars"]["abilities"][1]["name_loc"] = "Arena<br>Of Blood"
        self.assertIn("Upgraded abilities:\n- Arena Of Blood", self.render("Mars"))

    def test_oracle_does_not_infer_absence(self):
        text = self.render("Oracle")
        self.assertIn("### Aghanim's Scepter\n\nNo confirmed upgrade was identified in the Valve feed.", text)
        self.assertIn("Granted abilities:\n- Rain of Destiny", text)

    def test_fixture_totals(self):
        for hero in self.heroes:
            self.render(hero)
        self.assertEqual(self.validation.summary(), {
            "heroes_checked": 6, "affected_heroes": 4, "description_conflicts": 4,
            "related_values": 2, "missing_descriptions": 0, "unknown_statuses": 0,
            "confirmed_scepter": 5, "confirmed_shard": 3, "granted_abilities": 2,
            "warnings": 4, "errors": 0,
            "tokens_found": 0, "tokens_resolved": 0, "bonus_fallbacks": 0,
            "tokens_unresolved": 0, "tokens_ambiguous": 0, "parameters": 0,
            "calculated_finals": 0, "unknown_operations": 0,
        })

    def test_item_ignores_hero_policy(self):
        record = item(1, "item_test", "Item", ability_has_shard=False,
                      ability_is_granted_by_shard=False, shard_loc="Deals %power%.",
                      special_values=[special("power", [10], values_shard=[0])])
        text = "\n".join(item_lines({}, record, "12.3", ["source"]))
        self.assertIn("Aghanim's Shard: Deals [base: 10; Shard values: 0].", text)
        self.assertIn("    Shard values: 0", text)
        self.assertNotIn("unconfirmed", text)
