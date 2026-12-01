"""Regression tests for the Firestore CollectionReference public API."""
import unittest
from types import SimpleNamespace

from upload_theme_bank_repair_v5 import collection_path


class CollectionPathTests(unittest.TestCase):
    def test_nested_collection_without_path_attribute(self):
        collection = SimpleNamespace(
            parent=SimpleNamespace(path="hakka_lesson/hailu/lessons/lesson2"),
            id="theme_bank",
        )
        self.assertFalse(hasattr(collection, "path"))
        self.assertEqual(collection_path(collection),
                         "hakka_lesson/hailu/lessons/lesson2/theme_bank")

    def test_other_dialect_is_not_confused_with_expected_path(self):
        collection = SimpleNamespace(
            parent=SimpleNamespace(path="hakka_lesson/sixian/lessons/lesson2"),
            id="theme_bank",
        )
        self.assertNotEqual(collection_path(collection),
                            "hakka_lesson/hailu/lessons/lesson2/theme_bank")

    def test_top_level_collection(self):
        self.assertEqual(collection_path(SimpleNamespace(parent=None, id="hakka_lesson")),
                         "hakka_lesson")


if __name__ == "__main__":
    unittest.main()
