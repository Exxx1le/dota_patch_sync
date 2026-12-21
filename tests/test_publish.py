import io
import os
import shutil
import tempfile
import unittest
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from dota_patch_sync.__main__ import main
from dota_patch_sync.config import drive_directory
from dota_patch_sync.publish import RecoveryError, install_file, publish_local
from dota_patch_sync.snapshot import INVENTORY, read_local_snapshot
from dota_patch_sync.sync import sync
from dota_patch_sync.valve import SyncError
from test_sync import FakeValve


@contextmanager
def working_directory(path):
    previous = Path.cwd()
    os.chdir(path)
    try:
        yield
    finally:
        os.chdir(previous)


def contents(folder):
    return {p.relative_to(folder).as_posix(): p.read_bytes() for p in folder.rglob("*") if p.is_file()}


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(working_directory(self.root))
        self.source = self.root / "data"
        self.target = self.root / "Drive knowledge base"
        self.target.mkdir()
        self.temp = self.root / "external temp"
        self.temp.mkdir()
        self.enterContext(patch("dota_patch_sync.publish.tempfile.gettempdir", return_value=str(self.temp)))
        self.feed = FakeValve()
        self.http = self.enterContext(patch("dota_patch_sync.valve.urlopen", side_effect=self.feed))

    def download(self):
        sync(self.source, progress=lambda _: None)

    def publish(self):
        return publish_local(self.source, self.target, progress=lambda _: None)

    def configure(self):
        (self.root / ".env").write_text(f'DOTA_KB_DIR="{self.target}"\n', encoding="utf-8")

    def change_snapshot(self):
        self.feed.items[0]["desc_loc"] = "New effect and values."
        self.feed.items.pop()
        self.download()

    def test_publish_only_has_no_http_calls_and_keeps_root_and_other_documents(self):
        self.download()
        self.configure()
        self.target.joinpath("notes.docx").write_bytes(b"unrelated")
        items_folder = self.target / "items"
        items_folder.mkdir()
        custom = items_folder / "custom.txt"
        custom.write_text("personal note", encoding="utf-8")
        root_id = self.target.stat().st_ino
        folder_id = items_folder.stat().st_ino
        self.http.reset_mock()
        with working_directory(self.root), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--publish-only"]), 0)
        self.http.assert_not_called()
        self.assertEqual(self.target.stat().st_ino, root_id)
        self.assertEqual(items_folder.stat().st_ino, folder_id)
        self.assertEqual(custom.read_text(encoding="utf-8"), "personal note")
        self.assertEqual(self.target.joinpath("notes.docx").read_bytes(), b"unrelated")
        source_files = contents(self.source)
        self.assertEqual(contents(self.target), dict(source_files, **{
            "notes.docx": b"unrelated", "items/custom.txt": b"personal note",
        }))
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_no_arguments_downloads_and_publishes_local_snapshot(self):
        self.configure()
        with working_directory(self.root), redirect_stdout(io.StringIO()) as output:
            self.assertEqual(main([]), 0)
        self.assertEqual(self.feed.patch_list_requests, 2)
        self.assertIn("Local publication complete", output.getvalue())
        self.assertEqual(contents(self.target), contents(self.source))

    def test_explicit_output_directory_does_not_read_env_or_publish(self):
        with working_directory(self.root), redirect_stdout(io.StringIO()):
            self.assertEqual(main(["--output-dir", str(self.source)]), 0)
        self.assertTrue((self.source / "manifest.txt").is_file())
        self.assertEqual(list(self.target.iterdir()), [])

    def test_removes_only_stale_owned_files_and_installs_manifest_last(self):
        self.download()
        self.publish()
        self.target.joinpath("items/custom.txt").write_text("leave", encoding="utf-8")
        self.change_snapshot()
        writes = []

        def observe(source, destination, created):
            self.assertFalse((self.target / "manifest.txt").exists())
            self.assertTrue(source.is_relative_to(self.temp))
            writes.append(destination.name)
            install_file(source, destination, created)

        with patch("dota_patch_sync.publish.install_file", side_effect=observe):
            self.publish()
        self.assertEqual(writes, ["test-item.txt", "manifest.txt"])
        self.assertFalse(self.target.joinpath("items/test-item-21.txt").exists())
        self.assertEqual(self.target.joinpath("items/custom.txt").read_text(encoding="utf-8"), "leave")
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_failed_final_write_restores_previous_tree_and_manifest_last(self):
        self.download()
        self.publish()
        self.target.joinpath("notes.txt").write_text("keep", encoding="utf-8")
        previous = contents(self.target)
        self.change_snapshot()
        restored = []

        def fail_final(source, destination, created):
            install_file(source, destination, created)
            if source.parent.name == "stage" and destination.name == "manifest.txt":
                raise OSError("simulated drive write failure")
            if source.is_relative_to(self.temp) and "previous" in source.parts:
                restored.append(destination.name)

        with patch("dota_patch_sync.publish.install_file", side_effect=fail_final):
            with self.assertRaisesRegex(OSError, "drive write failure"):
                self.publish()
        self.assertEqual(restored[-1], "manifest.txt")
        self.assertEqual(contents(self.target), previous)
        self.assertEqual(list(self.temp.iterdir()), [])

    def test_failed_rollback_keeps_its_copy_outside_destination(self):
        self.download()
        self.publish()
        old = (self.target / "manifest.txt").read_bytes()
        self.change_snapshot()

        def fail_install(source, destination, created):
            if destination.name == "test-item.txt":
                raise OSError("persistent drive failure")
            install_file(source, destination, created)

        with (patch("dota_patch_sync.publish.install_file", side_effect=fail_install),
              self.assertRaisesRegex(RecoveryError, "recovery files are at")):
            self.publish()
        self.assertFalse((self.target / "manifest.txt").exists())
        transaction, = self.temp.iterdir()
        self.assertEqual((transaction / "previous" / "manifest.txt").read_bytes(), old)
        self.assertTrue((transaction / "previous" / "items" / "test-item.txt").is_file())

    def test_unmanaged_name_collision_changes_nothing(self):
        self.download()
        file = self.target / "items" / "test-item.txt"
        file.parent.mkdir()
        file.write_text("user document", encoding="utf-8")
        before = contents(self.target)
        with self.assertRaisesRegex(SyncError, "unmanaged document"):
            self.publish()
        self.assertEqual(contents(self.target), before)

    def test_incomplete_or_tampered_local_data_is_not_published(self):
        self.download()
        self.publish()
        before = contents(self.target)
        file = self.source / "items" / "test-item.txt"
        file.write_bytes(file.read_bytes().replace(b"50 damage", b"51 damage"))
        self.assertIn(b"51 damage", file.read_bytes())
        with self.assertRaisesRegex(SyncError, "SHA-256"):
            self.publish()
        self.assertEqual(contents(self.target), before)
        file.unlink()
        with self.assertRaisesRegex(SyncError, "counts"):
            self.publish()
        self.assertEqual(contents(self.target), before)

    def test_legacy_local_snapshot_with_multiline_title_gets_inventory(self):
        self.feed.items[0]["name_loc"] = "Test<br>Item"
        self.download()
        manifest = self.source / "manifest.txt"
        legacy = manifest.read_text(encoding="utf-8").split(INVENTORY)[0].rstrip() + "\n"
        manifest.write_text(legacy, encoding="utf-8", newline="\n")
        self.publish()
        published = read_local_snapshot(self.target)
        self.assertIn(INVENTORY.encode(), published.manifest)
        self.assertNotIn(INVENTORY, manifest.read_text(encoding="utf-8"))

    def test_matching_manually_copied_legacy_destination_can_be_adopted(self):
        self.download()
        manifest = self.source / "manifest.txt"
        legacy = manifest.read_text(encoding="utf-8").split(INVENTORY)[0].rstrip() + "\n"
        manifest.write_text(legacy, encoding="utf-8", newline="\n")
        shutil.copytree(self.source, self.target, dirs_exist_ok=True)
        self.target.joinpath("notes.txt").write_bytes(b"user file")
        self.publish()
        self.assertIn(INVENTORY.encode(), self.target.joinpath("manifest.txt").read_bytes())
        self.assertEqual(self.target.joinpath("notes.txt").read_bytes(), b"user file")

    def test_legacy_destination_with_missing_owned_file_is_left_untouched(self):
        self.download()
        manifest = self.source / "manifest.txt"
        legacy = manifest.read_text(encoding="utf-8").split(INVENTORY)[0].rstrip() + "\n"
        manifest.write_text(legacy, encoding="utf-8", newline="\n")
        shutil.copytree(self.source, self.target, dirs_exist_ok=True)
        self.target.joinpath("items/test-item.txt").unlink()
        previous = contents(self.target)
        with self.assertRaisesRegex(SyncError, "ordinary file"):
            self.publish()
        self.assertEqual(contents(self.target), previous)

    def test_foreign_manifest_is_preserved(self):
        self.download()
        marker = self.target / "manifest.txt"
        marker.write_text("for another project", encoding="utf-8")
        before = contents(self.target)
        with self.assertRaisesRegex(SyncError, "Unrecognized"):
            self.publish()
        self.assertEqual(contents(self.target), before)

    def test_unsafe_inventory_path_is_rejected(self):
        self.download()
        manifest = self.source / "manifest.txt"
        raw = manifest.read_bytes().replace(b"items/test-item.txt", b"items/../test-item.txt")
        manifest.write_bytes(raw)
        with self.assertRaisesRegex(SyncError, "Unsafe inventory path"):
            self.publish()
        self.assertEqual(list(self.target.iterdir()), [])

    def test_overlapping_destination_fails_before_valve(self):
        (self.root / ".env").write_text(f'DOTA_KB_DIR="{self.root}"\n', encoding="utf-8")
        with working_directory(self.root), redirect_stderr(io.StringIO()) as stderr:
            self.assertEqual(main([]), 1)
        self.assertIn("non-overlapping", stderr.getvalue())
        self.http.assert_not_called()


class ConfigTests(unittest.TestCase):
    def test_utf8_bom_quoted_windows_path_and_comments(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / ".env"
            expected = r"G:\Мой диск\Dota"
            config.write_text(f'# comment\nUNRELATED=1\nDOTA_KB_DIR = "{expected}" # note\n',
                              encoding="utf-8-sig")
            self.assertEqual(drive_directory(config), Path(expected))

    def test_unset_duplicate_and_invalid_configuration(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / ".env"
            for text in ("", "DOTA_KB_DIR=", "DOTA_KB_DIR=a\nDOTA_KB_DIR=b", 'DOTA_KB_DIR="open'):
                config.write_text(text, encoding="utf-8")
                with self.subTest(text=text), self.assertRaises(SyncError):
                    drive_directory(config)


if __name__ == "__main__":
    unittest.main()
