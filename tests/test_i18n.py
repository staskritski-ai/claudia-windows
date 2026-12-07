"""Checks the translation table: no empty entries, no duplicates, same placeholders in every language."""
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
from i18n_data import ENTRIES  # noqa: E402


class I18nTests(unittest.TestCase):
    def test_entries_are_complete(self):
        for ru, en, es in ENTRIES:
            self.assertTrue(ru and en and es, ru)

    def test_no_duplicate_keys(self):
        keys = [ru for ru, _, _ in ENTRIES]
        self.assertEqual(len(keys), len(set(keys)))

    def test_placeholders_match(self):
        def ph(s):
            return sorted(set(re.findall(r"\{\w+\}", s)))
        for ru, en, es in ENTRIES:
            self.assertEqual(ph(ru), ph(en), ru)
            self.assertEqual(ph(ru), ph(es), ru)

    def test_index_block_is_current(self):
        html = (ROOT / "index.html").read_text(encoding="utf-8")
        self.assertIn("/*I18N-START*/", html)
        self.assertIn("Выполняю: {rest}", html)


if __name__ == "__main__":
    unittest.main()
