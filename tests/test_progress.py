import contextlib
import io
import tempfile
import threading
import unittest
from pathlib import Path
from unittest.mock import patch

from dota_patch_sync.__main__ import main
from dota_patch_sync.progress import Watch, track
from dota_patch_sync.publish import publish_local, verify_files
from dota_patch_sync.snapshot import MANIFEST_TITLE, inventory_for, manifest_with_inventory
from dota_patch_sync.sync import sync
from dota_patch_sync.valve import SyncError
from test_publish import contents
from test_sync import FakeValve


class ProgressTests(unittest.TestCase):
    def test_counts_and_percentages(self):
        for n in (0, 1, 24, 25, 26, 50, 52, 128, 698, 100001):
            with self.subTest(n=n):
                log = []
                self.assertEqual(list(track(log.append, "Stage", range(n))), list(range(n)))
                if not n:
                    self.assertEqual(log, ["Stage: skipped (no files)."])
                    continue
                self.assertEqual([int(line.split()[1].split("/")[0]) for line in log],
                                 [*range(0, n, 25), n])
                self.assertIn(f"{n}/{n} (100%) | ", log[-1])
                self.assertFalse(any("100%" in line for line in log[:-1]))

    def test_no_false_completion(self):
        logs = []
        with patch("dota_patch_sync.publish.sha256_file", side_effect=["ok"] * 25 + ["bad"]):
            with self.assertRaises(SyncError):
                verify_files(Path("."), {str(i): "ok" for i in range(26)}, logs.append, "Verify")
        self.assertIn("25/26", logs[-1])
        self.assertEqual(len(logs), 2)

    def test_waiting_inside_synchronous_read(self):
        for position in (0, 37):
            with self.subTest(position=position):
                log = []
                now = 0
                received = threading.Event()

                def emit(message):
                    log.append(message)
                    if message.startswith("Still working"):
                        received.set()

                def read(path):
                    nonlocal now
                    if path.stem == str(position):
                        for now in (15, 30):
                            received.clear()
                            watch.wakeup.set()
                            self.assertTrue(received.wait(3))
                    return "ok"

                with Watch(emit, clock=lambda: now) as watch:
                    with patch("dota_patch_sync.publish.sha256_file", read):
                        verify_files(Path("."), {f"heroes/{i}.txt": "ok" for i in range(52)},
                                     watch, "Verify")
                self.assertFalse(watch.thread.is_alive())
                self.assertEqual([line for line in log if line.startswith("Still working")], [
                    f"Still working: Verify | {position}/52 | heroes/{position}.txt | 00:{second}"
                    for second in (15, 30)
                ])
                self.assertIn("52/52", log[-1])

    def test_watch_stops_after_interrupt_or_error(self):
        for error in (KeyboardInterrupt, PermissionError):
            with self.assertRaises(error), Watch(lambda _: None) as watch:
                for _ in track(watch, "Apply", ["one"]):
                    raise error
            self.assertFalse(watch.thread.is_alive())


class PublicationProgressTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(contextlib.chdir(self.root))
        self.source = self.root / "snapshot"
        self.target = self.root / "destination"
        self.target.mkdir()
        self.logs = []

    def publish(self):
        return publish_local(self.source, self.target, progress=self.logs.append)

    def test_full_scale_passes(self):
        header = [MANIFEST_TITLE, "Snapshot patch: 7.42a", "Patch series: 7.42, 7.42a",
                  "Heroes: 128", "Items: 566", "Mechanics files: 2", "Patch notes: 2"]
        for folder, count, endpoint in (("heroes", 128, "herodata"), ("items", 566, "itemdata"),
                                        ("patches", 2, "patchnotes"), ("mechanics", 2, "patchnotes")):
            directory = self.source / folder
            directory.mkdir(parents=True)
            for index in range(count):
                name = str(index) if count > 2 else ("7.42", "7.42a")[index]
                (directory / f"{name}.txt").write_text(
                    f"Test\n====\nSnapshot patch: 7.42a\nSource: https://www.dota2.com/datafeed/{endpoint}\n",
                    encoding="utf-8")

        def manifest():
            (self.source / "manifest.txt").write_text(
                manifest_with_inventory("\n".join(header), inventory_for(self.source)),
                encoding="utf-8", newline="\n")

        manifest()
        self.publish()
        self.assertIn("Plan: 698 added, 0 modified, 0 removed, 0 unchanged.", self.logs)
        for file in (self.source / "heroes").iterdir():
            with file.open("a", encoding="utf-8") as stream:
                stream.write("New hero text\n")
        manifest()
        self.logs.clear()
        self.publish()
        self.assertIn("Plan: 0 added, 128 modified, 0 removed, 570 unchanged.", self.logs)
        for stage, total in (("Hashing local snapshot", 698), ("Checking local snapshot", 698),
                             ("Verifying existing destination files", 698),
                             ("Preparing changes and backups", 128), ("Applying changes", 128),
                             ("Verifying published files", 698)):
            self.assertEqual([s.split(": ")[1].split(" ")[0] for s in self.logs if s.startswith(stage + ":")],
                             [f"{i}/{total}" for i in [*range(0, total, 25), total]])
        self.assertLess(next(i for i, line in enumerate(self.logs) if "25/698" in line and "existing" in line),
                        next(i for i, line in enumerate(self.logs) if "Applying changes" in line))
        self.assertEqual(contents(self.source), contents(self.target))

    def test_manifest_only_unchanged_and_mixed(self):
        feed = FakeValve()
        self.enterContext(patch("dota_patch_sync.valve.urlopen", side_effect=feed))
        sync(self.source, progress=self.logs.append)
        self.publish()
        self.logs.clear()
        self.publish()
        self.assertIn("Destination already has this verified local snapshot.", self.logs)
        self.assertFalse(any("Applying" in line for line in self.logs))
        marker = self.source / "manifest.txt"
        marker.write_bytes(marker.read_bytes().replace(b"Upgrade validation policy:", b"New policy:"))
        self.publish()
        self.assertIn("Only manifest.txt changed.", self.logs)
        self.assertIn("Applying changes: skipped (no files).", self.logs)
        feed.items[1]["name_loc"] = "Other item"
        feed.items[0]["desc_loc"] = "Different"
        sync(self.source, progress=self.logs.append)
        self.publish()
        self.assertIn("Plan: 1 added, 1 modified, 1 removed, 5 unchanged.", self.logs)
        self.assertEqual(contents(self.source), contents(self.target))

    def test_reporting_failure_cannot_prevent_rollback(self):
        with patch("dota_patch_sync.valve.urlopen", side_effect=FakeValve()):
            sync(self.source, progress=lambda _: None)

        def broken_stream(message):
            if message.startswith(("Verifying published", "Starting rollback", "Removing incomplete")):
                raise BrokenPipeError

        with self.assertRaises(BrokenPipeError):
            publish_local(self.source, self.target, progress=broken_stream)
        self.assertEqual(contents(self.target), {})

    def test_cli_interrupt_rolls_back(self):
        with patch("dota_patch_sync.valve.urlopen", side_effect=FakeValve()):
            sync(self.source, progress=lambda _: None)
        self.publish()
        before = contents(self.target)
        Path(".env").write_text(f"DOTA_KB_DIR={self.target}", encoding="utf-8")
        feed = FakeValve()
        feed.items[0]["desc_loc"] = "New"
        with patch("dota_patch_sync.valve.urlopen", side_effect=feed):
            sync(self.source, progress=lambda _: None)
        from dota_patch_sync.publish import install_file

        def interrupt(source, target, created):
            install_file(source, target, created)
            if source.parent.name == "items" and source.parent.parent.name == "stage":
                raise KeyboardInterrupt

        with (patch("dota_patch_sync.publish.install_file", interrupt),
              contextlib.redirect_stdout(io.StringIO()) as stdout, contextlib.redirect_stderr(io.StringIO())):
            self.assertEqual(main(["--publish-only", "--output-dir", str(self.source)]), 130)
        self.assertIn("Starting rollback", stdout.getvalue())
        self.assertIn("Verifying restored files: 7/7", stdout.getvalue())
        self.assertNotIn("Local publication complete", stdout.getvalue())
        self.assertEqual(contents(self.target), before)
        self.assertFalse(any(t.name == "publication-progress" for t in threading.enumerate()))
