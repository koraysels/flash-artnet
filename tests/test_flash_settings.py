import json
import os
import tempfile
import unittest
from dataclasses import asdict

import flash_settings as fs

CURRENT = asdict(fs.Settings())


class ParseTest(unittest.TestCase):
    def test_accepts_defaults(self):
        self.assertEqual(fs.parse({**CURRENT, "rev": 1}), fs.Settings())

    def test_rejects_unsafe_or_invalid(self):
        for key, value in [("flashSpeed", 231), ("flashSpeed", 1.5), ("flashLevel", 256),
                           ("flashDuration", 0.51), ("cooldown", 0.99),
                           ("cooldown", float("nan")), ("cooldown", float("inf")),
                           ("dedupWindow", "10"), ("flashLevel", True), ("cooldown", None)]:
            with self.subTest(key=key, value=value), self.assertRaises(ValueError):
                fs.parse({**CURRENT, key: value})

    def test_flash_switch(self):
        self.assertFalse(fs.parse({**CURRENT, "flashEnabled": False}).flashEnabled)
        without = {k: v for k, v in CURRENT.items() if k != "flashEnabled"}
        self.assertTrue(fs.parse(without).flashEnabled)   # oudere website: blijft aan
        for value in ("false", 0, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                fs.parse({**CURRENT, "flashEnabled": value})

    def test_rejects_non_object(self):
        for data in (None, [], 1):
            with self.assertRaises(ValueError):
                fs.parse(data)


class CacheTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = os.path.join(self.dir.name, "s.json")

    def test_missing_gives_defaults(self):
        self.assertEqual(fs.load(self.path), fs.Settings())

    def test_roundtrip(self):
        fs.save(fs.Settings(flashSpeed=100), self.path)
        self.assertEqual(fs.load(self.path).flashSpeed, 100)

    def test_corrupt_or_unsafe_gives_defaults(self):
        for content in ("{", json.dumps({**CURRENT, "cooldown": 0})):
            with open(self.path, "w") as f:
                f.write(content)
            self.assertEqual(fs.load(self.path), fs.Settings())


if __name__ == "__main__":
    unittest.main()
