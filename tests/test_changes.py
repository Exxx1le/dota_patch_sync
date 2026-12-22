import json
import tempfile
import unittest
from contextlib import chdir
from pathlib import Path
from unittest.mock import patch

from dota_patch_sync.changes import SCHEMA, index_name
from dota_patch_sync.sync import sync
from dota_patch_sync.valve import SyncError
from test_publish import contents
from test_sync import FakeValve, ability, patch_entry


class ComparisonTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.output = self.root / "snapshot"
        self.index = self.root / "reports" / index_name(self.output)
        self.report = self.index.with_name("changes.json")
        self.logs = []
        self.feed = FakeValve()
        self.enterContext(patch("dota_patch_sync.valve.urlopen", side_effect=self.feed))
        self.spell = self.feed.hero["abilities"][0]
        self.spell["ability_is_granted_by_shard"] = False

    def build(self, output=None):
        sync(output or self.output, progress=self.logs.append)
        return json.loads(self.report.read_text(encoding="utf-8"))

    def test_first_repeat_and_independent_directories(self):
        first = self.build()
        self.assertEqual(first["status"], {"files": "baseline unavailable", "facts": "baseline unavailable"})
        self.assertEqual(first["summary"], {})
        second = self.build()
        self.assertEqual(second["summary"]["files"], {"added": 0, "removed": 0, "modified": 0, "unchanged": 7})
        self.assertEqual(second["summary"]["facts"], {"added": 0, "removed": 0, "modified": 0})
        self.assertEqual(self.build(self.root / "other")["status"], first["status"])
        self.assertEqual(self.build()["summary"], second["summary"])
        self.assertEqual(len(list(self.index.parent.glob("facts-*.json"))), 2)
        self.assertFalse(any(name.endswith(".json") for name in contents(self.output)))

    def test_no_index_incompatible_schema_stale_or_corrupt_index(self):
        self.build()
        stale = json.dumps({"schema": SCHEMA, "manifest_sha256": "wrong", "facts": {}})
        for contents in (None, '{"schema": 999}', stale, "{"):
            if contents is None:
                self.index.unlink()
            else:
                self.index.write_text(contents, encoding="utf-8")
            comparison = self.build()
            self.assertEqual(comparison["status"], {"files": "available", "facts": "baseline unavailable"})
            self.assertEqual(comparison["summary"]["files"]["unchanged"], 7)

    def test_granted_base_description_is_tracked_only_when_selected(self):
        spell = self.feed.hero["abilities"][2]
        spell.update(ability_is_granted_by_shard=True, shard_loc="Separate Shard text.",
                     scepter_loc="  ", desc_loc="First effect.")
        self.build()
        spell["desc_loc"] = "Second effect."
        report = self.build()
        change, = report["facts"]["modified"]
        self.assertEqual(change["key"], "10/32/scepter")
        self.assertEqual(change["old"]["desc_loc"], "First effect.")
        self.assertEqual(change["new"]["desc_loc"], "Second effect.")
        self.assertEqual(change["new"]["status"], "granted")
        spell["scepter_loc"] = "Dedicated effect."
        change, = self.build()["facts"]["modified"]
        self.assertNotIn("desc_loc", change["new"])
        spell["desc_loc"] = "Only the regular description changed."
        self.assertEqual(self.build()["facts"]["modified"], [])

    def test_granted_facet_description_and_percentage_flag(self):
        facet = ability(48, "facet", "Facet", ability_is_granted_by_shard=True, desc_loc="One.")
        self.feed.hero["facet_abilities"] = [facet]
        self.build()
        facet["desc_loc"] = "Two."
        self.spell["special_values"][0]["is_percentage"] = True
        changes = self.build()["facts"]["modified"]
        self.assertEqual([c["key"] for c in changes], ["10/30/values/power", "10/48/shard"])
        self.assertTrue(changes[0]["new"][0]["is_percentage"])
        self.assertEqual(changes[1]["new"]["desc_loc"], "Two.")

    def test_schema_one_with_matching_manifest_has_no_description_baseline(self):
        self.build()
        old = json.loads(self.index.read_text(encoding="utf-8"))
        old["schema"] = 1
        old["facts"]["10/32/scepter"].pop("desc_loc")
        self.index.write_text(json.dumps(old), encoding="utf-8")
        migrated = self.build()
        self.assertEqual(migrated["status"], {"files": "available", "facts": "baseline unavailable"})
        self.assertEqual(migrated["facts"], {})
        self.assertEqual(migrated["summary"]["files"]["unchanged"], 7)
        self.assertEqual(json.loads(self.index.read_text(encoding="utf-8"))["schema"], SCHEMA)
        self.assertEqual(self.build()["summary"]["facts"]["modified"], 0)

    def test_numbers_conflict_and_ability_lifecycle(self):
        self.build()
        row = self.spell["special_values"][0]
        row["values_shard"] = [0]
        row["values_scepter"] = []
        self.spell["ability_has_shard"] = False
        self.feed.hero["abilities"].append(ability(54, "another", "Another"))
        change = self.build()
        self.assertEqual(change["old_patch"], change["new_patch"])
        self.assertEqual(change["summary"]["files"]["modified"], 1)
        self.assertEqual(change["files"]["heroes"]["modified"][0]["key"], "heroes/test-hero.txt")
        self.assertIn("10/54", [entry["key"] for entry in change["facts"]["added"]])
        status, numbers = change["facts"]["modified"]
        self.assertEqual((status["old"]["status"], status["new"]["status"]), ("upgraded", "conflict"))
        self.assertEqual(numbers["new"][0]["values_shard"], [0])
        self.assertNotIn("values_scepter", numbers["old"][0])
        self.assertEqual(numbers["new"][0]["values_scepter"], [])
        self.spell["ability_has_shard"] = True
        self.feed.hero["abilities"].pop()
        reverse = self.build()["facts"]
        self.assertEqual(reverse["modified"][0]["new"]["status"], "upgraded")
        self.assertIn("10/54", [entry["key"] for entry in reverse["removed"]])

    def test_format_and_patch_changes_are_not_gameplay(self):
        self.build()
        self.feed.hero["abilities"][0] = dict(reversed(self.spell.items()))
        reordered = self.build()
        self.assertEqual(reordered["summary"]["files"]["modified"], 1)
        self.assertEqual(reordered["facts"]["modified"], [])
        self.feed.patches.append(patch_entry("12.3c", 104))
        update = self.build()
        self.assertEqual((update["old_patch"], update["new_patch"]), ("12.3b", "12.3c"))
        self.assertEqual(update["summary"]["files"]["added"], 2)
        self.assertEqual(update["summary"]["files"]["modified"], 7)
        self.assertEqual(update["facts"]["modified"], [])

    def test_failure_does_not_advance_comparison(self):
        self.build()
        original = self.index.read_bytes(), self.report.read_bytes()
        self.spell["ability_has_shard"] = False
        self.feed.patch_change = True
        self.feed.patch_list_requests = 0
        with self.assertRaises(SyncError):
            self.build()
        self.feed.patch_change = False
        with patch("dota_patch_sync.sync.publish", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.build()
        with patch("dota_patch_sync.sync.hero_lines", return_value=["broken"]), self.assertRaises(SyncError):
            self.build()
        self.assertEqual((self.index.read_bytes(), self.report.read_bytes()), original)
        self.assertEqual(self.build()["summary"]["facts"]["modified"], 1)

    def test_report_and_index_write_failures_after_replacement(self):
        self.build()
        self.spell["ability_has_shard"] = False
        with patch("dota_patch_sync.changes.write_json", side_effect=PermissionError("denied")):
            self.build()
        self.assertIn("local snapshot replaced, but changes.json was not updated", "\n".join(self.logs))
        self.assertIn("Unconfirmed Shard", (self.output / "heroes/test-hero.txt").read_text(encoding="utf-8"))
        self.assertEqual(self.build()["status"]["facts"], "baseline unavailable")
        self.assertEqual(self.build()["summary"]["facts"]["modified"], 0)

    def test_all_analytics_paths_are_guarded(self):
        for path in (self.report, self.index):
            with self.assertRaisesRegex(SyncError, "outside"):
                sync(path, progress=self.logs.append)
        self.assertEqual(self.feed.patch_list_requests, 0)
