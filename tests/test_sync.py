import io
import json
import tempfile
import unittest
from contextlib import chdir, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qs, urlsplit

from dota_patch_sync.__main__ import main
from dota_patch_sync.render import file_name, plain_text, substitute
from dota_patch_sync.sync import sync
from dota_patch_sync.valve import SyncError, ValveClient, patch_series


def ability(number, name, title, **fields):
    return {"id": number, "name": name, "name_loc": title, "desc_loc": "",
            "special_values": [], **fields}


def item(number, name, title, **fields):
    return ability(number, name, title, is_item=True, item_cost=0, **fields)


def special(name, levels, **fields):
    return {"name": name, "values_float": levels, **fields}


def patch_entry(version, timestamp):
    return {"patch_number": version, "patch_name": version, "patch_timestamp": timestamp}


def result_rows(key, values, *, status=True):
    result = {"data": {key: values}}
    if status:
        result["status"] = 1
    return {"result": result}


def response(value):
    return io.BytesIO(json.dumps(value).encode("utf-8"))


class FakeValve:
    """Small synthetic dataset served through a mocked HTTP transport."""

    def __init__(self):
        self.patches = [patch_entry("12.3b", 103), patch_entry("12.2z", 101), patch_entry("12.3", 102)]
        self.patch_list_requests = 0
        self.patch_change = False
        self.bad_item = False
        power = ability(30, "test_spell", "Séaring Spell", desc_loc="<b>Burn</b> %power%%% per hit.",
                        ability_has_shard=True, shard_loc="Burns %power%%%.",
                        special_values=[special("power", [10, 20], values_shard=[5],
                                                bonuses=[{"name": "test_talent", "value": 4, "operation": 0}])])
        innate = ability(31, "test_innate", "Innate Power", ability_is_innate=True)
        upgrade = ability(32, "test_scepter", "Scepter Power", ability_is_granted_by_scepter=True)
        talent = ability(33, "test_talent", "+{s:bonus_power}% Burn")
        self.hero = {"id": 10, "name": "npc_dota_hero_test", "name_loc": "Test Hero",
                     "str_base": 20, "agi_base": 19, "int_base": 23,
                     "max_health": 600, "max_mana": 351, "armor": 0,
                     "abilities": [power, innate, upgrade], "talents": [talent]}
        self.items = [
            item(20, "item_test", "Test Item", desc_loc="<h1>Active: Zap</h1>Deals %power% damage.",
                 special_values=[special("power", [50])]),
            item(21, "item_test_neutral", "Test Item", desc_loc="A neutral drop."),
        ]

    def __call__(self, request, *, timeout):
        url = urlsplit(request.full_url)
        query = parse_qs(url.query)
        assert url.hostname == "www.dota2.com" and query["language"] == ["english"]
        endpoint = url.path.rsplit("/", 1)[-1]
        if endpoint == "patchnoteslist":
            self.patch_list_requests += 1
            patches = self.patches
            if self.patch_change and self.patch_list_requests > 1:
                patches = [*patches, patch_entry("12.3c", 104)]
            return response({"success": True, "patches": patches})
        if endpoint == "patchnotes":
            version = query["version"][0]
            entry = next(row for row in self.patches if row["patch_number"] == version)
            return response({**entry, "success": True, "general_notes": [
                {"title": "Global mechanics", "generic": [{"note": "Range changed.<br>Details", "info": "100 → 125"}]}
            ], "heroes": [{"hero_id": 10, "abilities": [
                {"ability_id": 30, "ability_notes": [{"note": "Power increased by 4."}]}
            ]}]})
        if endpoint == "herolist":
            return response(result_rows("heroes", [{k: self.hero[k] for k in ("id", "name", "name_loc")}]))
        if endpoint == "herodata":
            assert query["hero_id"] == ["10"]
            return response(result_rows("heroes", [self.hero]))
        if endpoint == "itemlist":
            return response(result_rows("itemabilities", [
                {"id": r["id"], "name": r["name"], "name_loc": r["name_loc"], "neutral_item_tier": rank}
                for r, rank in zip(self.items, [-1, 0])
            ], status=False))
        assert endpoint == "itemdata"
        number = int(query["item_id"][0])
        values = [row for row in self.items if row["id"] == number]
        if self.bad_item and number == 21:
            values = []
        return response(result_rows("items", values))


class ValveTests(unittest.TestCase):
    def test_corrupt_ability_numbers_are_rejected(self):
        feed = FakeValve()
        feed.hero["abilities"][0]["cooldowns"] = [12, None]
        with (patch("dota_patch_sync.valve.urlopen", side_effect=feed),
              self.assertRaisesRegex(SyncError, "numeric array")):
            ValveClient().detail("hero", feed.hero)

    def test_wrong_patch_identity_and_malformed_notes_are_rejected(self):
        client = ValveClient()
        requested = patch_series({"success": True, "patches": [patch_entry("12.3", 102)]})[0]
        for data in (
            {**patch_entry("12.4", 102), "success": True, "general_notes": [{"note": "Other patch"}]},
            {**patch_entry("12.3", 102), "success": True, "general_notes": [{"generic": [{"note": 100}]}]},
        ):
            with (self.subTest(data=data), patch("dota_patch_sync.valve.urlopen", return_value=response(data)),
                  self.assertRaises(SyncError)):
                client.notes(requested)

    def test_current_series_uses_timestamps_and_only_matching_versions(self):
        patches = patch_series({"success": True, "patches": [
            patch_entry("7.10a", 103), patch_entry("7.9z", 101),
            patch_entry("7.10", 102), patch_entry("7.100", 100),
        ]})
        self.assertEqual([p.version for p in patches], ["7.10", "7.10a"])

    def test_patch_list_rejects_invalid_versions_duplicates_and_missing_base(self):
        for rows in ([], [patch_entry("12.3a", 103)], [patch_entry("../x", 103)],
                     [patch_entry("12.3", 103)] * 2):
            with self.subTest(rows=rows), self.assertRaises(SyncError):
                patch_series({"success": True, "patches": rows})

    def test_http_passes_timeout_and_retries_transient_and_corrupt_responses(self):
        transient = HTTPError("https://www.dota2.com", 429, "slow", {"Retry-After": "2"}, None)
        with (patch("dota_patch_sync.valve.urlopen", side_effect=[
            transient, io.BytesIO(b"{oops"), response({"success": True}),
        ]) as transport, patch("dota_patch_sync.valve.time.sleep") as pause):
            result = ValveClient(timeout=7).get("patchnoteslist")
        self.assertTrue(result["success"])
        self.assertEqual(transport.call_count, 3)
        self.assertEqual(transport.call_args.kwargs["timeout"], 7)
        self.assertEqual([call.args[0] for call in pause.call_args_list], [2, 2])

    def test_retries_are_bounded_and_permanent_http_error_is_not_retried(self):
        permanent = HTTPError("https://www.dota2.com", 404, "missing", {}, None)
        for error, expected in ((URLError("offline"), 2), (permanent, 1)):
            with (self.subTest(error=error), patch("dota_patch_sync.valve.urlopen", side_effect=error) as transport,
                  patch("dota_patch_sync.valve.time.sleep"), self.assertRaises(SyncError)):
                ValveClient(attempts=2).get("itemlist")
            self.assertEqual(transport.call_count, expected)

    def test_catalog_rejects_duplicate_ids_and_bad_envelope(self):
        feed = FakeValve()
        row = {"id": 10, "name": feed.hero["name"], "name_loc": feed.hero["name_loc"]}
        for data in ({"result": []}, result_rows("heroes", [row, row])):
            with patch("dota_patch_sync.valve.urlopen", return_value=response(data)), self.assertRaises(SyncError):
                ValveClient().catalog("hero")


class RenderingTests(unittest.TestCase):
    def test_html_and_placeholders_preserve_levels_percentages_and_unknown_tokens(self):
        text = "<h1>Active &amp; passive</h1> <b>%damage%%%</b><br>{s:missing}<ul><li>Next</li></ul>"
        self.assertEqual(plain_text("<p>A&nbsp;B</p><script>hidden</script><p>&lt;5</p>"), "A B\n<5")
        self.assertEqual(substitute(text, {"damage": {"values_float": [0, 2.5]}}),
                         "Active & passive\n0% / 2.5%\n{s:missing} [value not published by Valve]\n- Next")

    def test_windows_names_and_collisions(self):
        used = set()
        self.assertEqual(file_name(item(20, "item_test", "CON"), used), "con-20.txt")
        self.assertEqual(file_name(item(21, "item_test", "Shiva's Guard / Test"), used), "shivas-guard-test.txt")
        self.assertEqual(file_name(item(22, "item_test", "Shiva's Guard / Test"), used), "shivas-guard-test-22.txt")
        self.assertEqual(file_name(item(23, "item_test_missing", ""), used), "test-missing.txt")


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.temp = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(chdir(self.temp))
        self.root = Path(self.temp) / "snapshots"
        self.root.mkdir()
        self.output = self.root / "data"
        self.feed = FakeValve()
        self.enterContext(patch("dota_patch_sync.valve.urlopen", side_effect=self.feed))
        self.progress = []

    def run_sync(self):
        return sync(self.output, progress=self.progress.append)

    def contents(self):
        return {p.relative_to(self.output): p.read_bytes() for p in self.output.rglob("*.txt")}

    def test_complete_snapshot_and_subsequent_replacement(self):
        summary = self.run_sync()
        self.assertEqual((summary.patch, summary.heroes, summary.items, summary.neutral_items, summary.patches),
                         ("12.3b", 1, 2, 1, 2))
        manifest = (self.output / "manifest.txt").read_text(encoding="utf-8")
        self.assertIn("Patch series: 12.3, 12.3b", manifest)
        self.assertIn("Download completed (UTC)", manifest)
        self.assertIn("hero_id={id}", manifest)
        hero = (self.output / "heroes" / "test-hero.txt").read_text(encoding="utf-8")
        for phrase in ("Séaring Spell", "Burn 10% / 20%", "+4% Burn", "Innate Power", "Armor: 0",
                       "Granted abilities:\n- Scepter Power", "Shard values: 5", "base: 10%, 20%; Shard values: 5%"):
            self.assertIn(phrase, hero)
        neutral = (self.output / "items" / "test-item-21.txt").read_text(encoding="utf-8")
        self.assertIn("Catalog category: Neutral item", neutral)
        notes = (self.output / "patches" / "12.3.txt").read_text(encoding="utf-8")
        self.assertIn("Test Hero [Valve hero id 10]", notes)
        self.assertIn("100 → 125", notes)
        mechanics = (self.output / "mechanics" / "12.3b.txt").read_text(encoding="utf-8")
        self.assertIn("do not provide", mechanics)
        self.assertIn("Global mechanics", mechanics)
        for filename, record in self.contents().items():
            self.assertIn("Source: https://www.dota2.com/datafeed/", record.decode("utf-8"), filename)
        self.assertEqual(self.feed.patch_list_requests, 2)
        self.assertTrue(any("item: 2/2" in line for line in self.progress))
        self.feed.items.pop()
        # Keep a nonempty list but remove the previous neutral record.
        self.run_sync()
        self.assertFalse((self.output / "items" / "test-item-21.txt").exists())
        self.assertEqual(list(self.root.iterdir()), [self.output])

    def test_partial_fetch_and_patch_change_leave_previous_snapshot_untouched(self):
        self.run_sync()
        before = self.contents()
        self.feed.bad_item = True
        with self.assertRaisesRegex(SyncError, "nonempty"):
            self.run_sync()
        self.assertEqual(self.contents(), before)
        self.feed.bad_item = False
        self.feed.patch_list_requests = 0
        self.feed.patch_change = True
        with self.assertRaisesRegex(SyncError, "changed while downloading"):
            self.run_sync()
        self.assertEqual(self.contents(), before)
        self.assertEqual(list(self.root.iterdir()), [self.output])

    def test_failed_publication_restores_snapshot(self):
        self.run_sync()
        before = self.contents()
        rename = Path.rename

        def reject_stage(path, target):
            if path.name.startswith(".data.stage-"):
                raise PermissionError("simulated publication failure")
            return rename(path, target)

        with patch.object(Path, "rename", reject_stage), self.assertRaises(PermissionError):
            self.run_sync()
        self.assertEqual(self.contents(), before)
        self.assertEqual(list(self.root.iterdir()), [self.output])

    def test_cli_returns_success_and_a_nonzero_code_for_a_failed_download(self):
        stdout, stderr = io.StringIO(), io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            self.assertEqual(main(["--output-dir", str(self.output)]), 0)
            self.feed.bad_item = True
            self.assertEqual(main(["--output-dir", str(self.output)]), 1)
        self.assertIn("Published patch 12.3b", stdout.getvalue())
        self.assertIn("Sync failed:", stderr.getvalue())

    def test_unmanaged_output_is_rejected_before_network(self):
        self.output.mkdir()
        (self.output / "keep.txt").write_text("preserve", encoding="utf-8")
        with self.assertRaisesRegex(SyncError, "dedicated"):
            self.run_sync()
        self.assertEqual(self.feed.patch_list_requests, 0)
        self.assertEqual((self.output / "keep.txt").read_text(encoding="utf-8"), "preserve")


if __name__ == "__main__":
    unittest.main()
