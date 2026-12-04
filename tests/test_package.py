import importlib
import unittest


class PackageSmokeTest(unittest.TestCase):
    def test_package_is_importable(self):
        package = importlib.import_module("dota_patch_sync")
        self.assertEqual(package.__name__, "dota_patch_sync")
