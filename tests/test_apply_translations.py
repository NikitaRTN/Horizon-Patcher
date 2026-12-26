import json
import tempfile
import unittest
from pathlib import Path

from apply_translations import apply_translations


class ApplyTranslationsTests(unittest.TestCase):
    def _spec(self, folder: Path) -> Path:
        spec_path = folder / 'translations.json'
        spec = {
            'default': {'Key A': 'Default A', 'Key B': 'Default B'},
            'locales': {
                'ru.json': {'Key A': 'Русский A', 'Key B': 'Русский B'},
            },
        }
        spec_path.write_text(json.dumps(spec, ensure_ascii=False), encoding='utf-8')
        return spec_path

    def test_adds_localized_and_fallback_keys_and_keeps_upstream_additions(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            lang = root / 'lang'
            lang.mkdir()
            spec = self._spec(root)
            (lang / 'en.json').write_text(json.dumps({'Existing': '1', 'New upstream': '2'}), encoding='utf-8')
            (lang / 'ru.json').write_text(json.dumps({'Existing': '1', 'Key A': 'Upstream RU'}), encoding='utf-8')
            (lang / 'zz-new.json').write_text(json.dumps({'Existing': '1'}), encoding='utf-8')

            self.assertEqual(apply_translations(lang, spec), 3)

            en = json.loads((lang / 'en.json').read_text(encoding='utf-8'))
            self.assertEqual(en, {'Existing': '1', 'New upstream': '2', 'Key A': 'Default A', 'Key B': 'Default B'})

            ru = json.loads((lang / 'ru.json').read_text(encoding='utf-8'))
            self.assertEqual(ru, {'Existing': '1', 'Key A': 'Upstream RU', 'Key B': 'Русский B'})

            zz = json.loads((lang / 'zz-new.json').read_text(encoding='utf-8'))
            self.assertEqual(zz, {'Existing': '1', 'Key A': 'Default A', 'Key B': 'Default B'})

    def test_invalid_catalog_does_not_modify_any_file(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            lang = root / 'lang'
            lang.mkdir()
            spec = self._spec(root)
            good = lang / 'a.json'
            bad = lang / 'z.json'
            original = json.dumps({'Existing': '1'})
            good.write_text(original, encoding='utf-8')
            bad.write_text('not json', encoding='utf-8')

            with self.assertRaises(ValueError):
                apply_translations(lang, spec)
            self.assertEqual(good.read_text(encoding='utf-8'), original)

    def test_non_object_catalog_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            lang = root / 'lang'
            lang.mkdir()
            spec = self._spec(root)
            (lang / 'bad.json').write_text('[]', encoding='utf-8')
            with self.assertRaises(ValueError):
                apply_translations(lang, spec)

    def test_empty_directory_fails(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            lang = root / 'lang'
            lang.mkdir()
            spec = self._spec(root)
            with self.assertRaises(ValueError):
                apply_translations(lang, spec)


if __name__ == '__main__':
    unittest.main()
