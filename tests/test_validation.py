import io
import json
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dota_patch_sync.__main__ import main
from dota_patch_sync.render import hero_lines
from dota_patch_sync.snapshot import INVENTORY, read_local_snapshot
from dota_patch_sync.sync import sync
from dota_patch_sync.valve import SyncError
from test_publish import contents
from test_sync import FakeValve, special


class ValidationTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(chdir(self.root))
        self.output = self.root / "custom" / "local"
        self.report = self.root / "reports" / "validation.json"
        self.target = self.root / "destination"
        self.target.mkdir()
        self.feed = FakeValve()
        self.http = self.enterContext(patch("dota_patch_sync.valve.urlopen", side_effect=self.feed))
        for row in self.feed.hero["abilities"]:
            for kind in ("scepter", "shard"):
                row.setdefault(f"ability_has_{kind}", False)
                row.setdefault(f"ability_is_granted_by_{kind}", False)
        self.spell, self.innate, self.granted = self.feed.hero["abilities"]
        self.granted["desc_loc"] = "Granted spell."
        self.stale = "<b>Old effect</b> %power% — исключить."
        self.spell["scepter_loc"] = self.stale
        self.spell["special_values"][0]["values_scepter"] = [0]
        self.innate["special_values"] = [special("radius", [], values_shard=[0])]

    def download(self):
        sync(self.output, progress=lambda _: None)

    def data(self):
        return json.loads(self.report.read_text(encoding="utf-8"))

    def test_report_and_manifest_outside_inventory(self):
        with redirect_stdout(io.StringIO()) as stdout:
            self.assertEqual(main(["--output-dir", str(self.output)]), 0)
        report = self.data()
        self.assertEqual(report["patch"], "12.3b")
        self.assertTrue(report["generated_at_utc"].endswith("+00:00"))
        conflict, related = report["issues"]
        self.assertEqual(conflict["code"], "UPGRADE_DESCRIPTION_CONFLICT")
        self.assertEqual(conflict["hero_name"], "Test Hero")
        self.assertEqual(conflict["ability_internal_name"], "test_spell")
        self.assertEqual(conflict["flags"], {"ability_has_scepter": False,
                                             "ability_is_granted_by_scepter": False})
        self.assertEqual(conflict["excluded_description"], self.stale)
        self.assertEqual(conflict["special_values"][0]["values_scepter"], [0])
        self.assertEqual((related["code"], related["severity"]), ("UPGRADE_RELATED_VALUES", "info"))
        self.assertEqual(report["summary"]["affected_heroes"], 1)
        snapshot = read_local_snapshot(self.output)
        manifest = snapshot.manifest.decode()
        self.assertIn("Upgrade validation policy:", manifest)
        for phrase in ("Description conflicts: 1", "Related numeric values: 1", "Unknown upgrade statuses: 0"):
            self.assertIn(phrase, manifest)
            self.assertIn(phrase, stdout.getvalue())
        self.assertIn("Validation completed with warnings.", stdout.getvalue())
        self.assertNotIn("validation.json", manifest)
        self.assertEqual(set(contents(self.output)), {*snapshot.files, "manifest.txt"})
        for body in contents(self.output).values():
            self.assertNotIn(b"Old effect", body)
        self.download()
        self.assertEqual(self.data()["issues"], report["issues"])

    def test_unknown_and_missing_descriptions(self):
        del self.spell["ability_has_scepter"]
        self.innate["ability_is_granted_by_shard"] = "false"
        self.innate["shard_loc"] = "Not verified."
        self.granted["desc_loc"] = ""
        self.spell["shard_loc"] = "  "
        self.download()
        text = (self.output / "heroes/test-hero.txt").read_text(encoding="utf-8")
        self.assertNotIn("Old effect", text)
        self.assertNotIn("Not verified.", text)
        self.assertIn("Related Shard values (unconfirmed direct upgrade): 0", text)
        self.assertIn("Missing or invalid Shard flags", text)
        self.assertIn("Upgrade confirmed by Valve flags.\nDescription unavailable in the source.", text)
        data = self.data()
        self.assertEqual(data["summary"]["unknown_statuses"], 2)
        self.assertEqual(data["summary"]["missing_descriptions"], 2)
        self.assertCountEqual([issue["code"] for issue in data["issues"]], [
            "UPGRADE_FLAGS_MISSING", "UPGRADE_FLAGS_INVALID",
            "UPGRADE_DESCRIPTION_MISSING", "UPGRADE_DESCRIPTION_MISSING",
        ])
        self.assertEqual(data["issues"][0]["excluded_description"], self.stale)

    def test_inconsistent_summary_blocks_replacement(self):
        self.download()
        before = contents(self.output)

        def wrong_list(*args):
            lines = hero_lines(*args)
            lines[lines.index("- Scepter Power")] = "- Séaring Spell"
            return lines

        with patch("dota_patch_sync.sync.hero_lines", wrong_list), self.assertRaisesRegex(
            SyncError, "UPGRADE_RENDER_MISMATCH"
        ):
            self.download()
        self.assertEqual(contents(self.output), before)
        self.assertEqual(self.data()["summary"]["errors"], 1)
        error, = [issue for issue in self.data()["issues"] if issue["severity"] == "error"]
        self.assertEqual(error["code"], "UPGRADE_RENDER_MISMATCH")
        self.assertEqual(error["upgrade_type"], "scepter")

    def test_report_write_failure_preserves_previous_files(self):
        self.download()
        before = contents(self.root)
        with patch.object(Path, "replace", side_effect=PermissionError), self.assertRaises(PermissionError):
            self.download()
        self.assertEqual(contents(self.root), before)

    def test_report_path_conflicts_fail_before_downloading(self):
        with redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(main(["--output-dir", "reports"]), 1)
            self.report.parent.mkdir()
            Path(".env").write_text(f'DOTA_KB_DIR="{self.report.parent}"', encoding="utf-8")
            self.assertEqual(main([]), 1)
            self.assertEqual(main(["--output-dir", str(self.output)]), 1)
        self.assertEqual(stderr.getvalue().count("Validation report must be outside"), 3)
        self.http.assert_not_called()
        self.assertEqual(list(self.report.parent.iterdir()), [])

    def test_existing_snapshot_cannot_contain_another_runs_report(self):
        self.download()
        before = contents(self.output)
        self.http.reset_mock()
        with chdir(self.output / "heroes"), self.assertRaisesRegex(SyncError, "existing snapshot"):
            sync(self.root / "another", progress=lambda _: None)
        self.http.assert_not_called()
        self.assertEqual(contents(self.output), before)

    def test_invalid_upgrade_numbers_are_still_rejected(self):
        self.spell["special_values"][0]["values_shard"] = [False]
        with self.assertRaisesRegex(SyncError, "numeric array"):
            self.download()
        self.assertFalse(self.report.exists())
        self.assertFalse(self.output.exists())

    def test_publish_only_does_not_require_report_or_new_manifest(self):
        self.download()
        manifest = self.output / "manifest.txt"
        old = manifest.read_text(encoding="utf-8")
        head = old.split("Upgrade validation policy:")[0]
        manifest.write_text(head + INVENTORY + old.split(INVENTORY)[1], encoding="utf-8", newline="\n")
        self.report.unlink()
        Path(".env").write_text(f'DOTA_KB_DIR="{self.target}"', encoding="utf-8")
        self.http.reset_mock()
        with redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--publish-only", "--output-dir", str(self.output)]), 0)
        self.http.assert_not_called()
        self.assertFalse(self.report.exists())
        self.assertEqual(contents(self.output), contents(self.target))
