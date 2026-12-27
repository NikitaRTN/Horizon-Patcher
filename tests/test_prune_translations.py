import json
import tempfile
import unittest
from pathlib import Path
from prune_translations import ALREADY_ABSENT_IN_EN, REMOVED, prune


class PruneTranslationsTests(unittest.TestCase):
    def test_removes_only_obsolete_entries(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'ru.json'
            table = {key: 'translation' for key in REMOVED}
            table['Settings'] = 'settings translation'
            path.write_text(json.dumps(table), encoding='utf-8')
            self.assertEqual(prune(Path(folder)), 1)
            raw = path.read_bytes()
            self.assertNotIn(b'\r', raw)
            self.assertEqual(json.loads(raw.decode('utf-8')), {'Settings': 'settings translation'})

    def test_idempotent_when_keys_already_removed_upstream(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'ru.json'
            path.write_text(json.dumps({'Settings': 'settings translation'}), encoding='utf-8')
            self.assertEqual(prune(Path(folder)), 1)
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'Settings': 'settings translation'})
            # Second run stays identical.
            first = path.read_bytes()
            self.assertEqual(prune(Path(folder)), 1)
            self.assertEqual(path.read_bytes(), first)

    def test_en_json_allows_keys_already_removed_upstream(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'en.json'
            table = {key: key for key in (REMOVED - ALREADY_ABSENT_IN_EN)}
            table['Settings'] = 'Settings'
            path.write_text(json.dumps(table), encoding='utf-8')
            self.assertEqual(prune(Path(folder)), 1)
            self.assertEqual(json.loads(path.read_text(encoding='utf-8')), {'Settings': 'Settings'})

    def test_invalid_json_or_non_object_does_not_modify_any_file(self):
        with tempfile.TemporaryDirectory() as folder:
            folder = Path(folder)
            good = folder / 'a.json'
            bad = folder / 'z.json'
            data = json.dumps({key: 'translation' for key in REMOVED})
            good.write_text(data, encoding='utf-8')
            bad.write_text('["not", "an", "object"]', encoding='utf-8')
            with self.assertRaises(ValueError):
                prune(folder)
            self.assertEqual(good.read_text(encoding='utf-8'), data)

            bad.write_text('{broken json', encoding='utf-8')
            with self.assertRaises(ValueError):
                prune(folder)
            self.assertEqual(good.read_text(encoding='utf-8'), data)

    def test_missing_tables_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaises(ValueError):
                prune(Path(folder))


if __name__ == '__main__':
    unittest.main()
