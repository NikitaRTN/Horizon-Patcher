"""Merge privacy-patch translation entries into upstream JSON catalogs without text diffs.

Adds entries from patches/translations.json (per-locale overrides falling back to
the English default catalog) as JSON dictionary keys so upstream changes to
existing translations or new keys at the end of a file never cause merge conflicts.
"""
import json
import sys
from pathlib import Path


def apply_translations(lang_dir: Path, spec_path: Path) -> int:
    spec = json.loads(spec_path.read_text(encoding='utf-8'))
    if not isinstance(spec, dict):
        raise ValueError(f'{spec_path}: expected a JSON object')
    defaults = spec.get('default')
    locales = spec.get('locales', {})
    if not isinstance(defaults, dict) or not defaults:
        raise ValueError(f'{spec_path}: expected a non-empty "default" object')
    if not isinstance(locales, dict):
        raise ValueError(f'{spec_path}: expected "locales" to be an object')
    for locale, entries in locales.items():
        if not isinstance(entries, dict):
            raise ValueError(f'{spec_path}: locale {locale!r} must map to an object')

    files = sorted(lang_dir.glob('*.json'))
    if not files:
        raise ValueError(f'No translation tables found in {lang_dir}')

    # Validate and build every output before modifying any file.
    prepared = []
    for path in files:
        table = json.loads(path.read_text(encoding='utf-8'))
        if not isinstance(table, dict):
            raise ValueError(f'{path}: expected a translation object')
        merged = dict(defaults)
        merged.update(locales.get(path.name, {}))
        for key, value in merged.items():
            table.setdefault(key, value)
        prepared.append((path, json.dumps(table, ensure_ascii=False, indent=2) + '\n'))

    for path, data in prepared:
        path.write_text(data, encoding='utf-8', newline='\n')
    return len(prepared)


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('Usage: python tests/apply_translations.py <launcher/lang> <patches/translations.json>')
    count = apply_translations(Path(sys.argv[1]), Path(sys.argv[2]))
    print(f'Applied privacy translations to {count} translation tables')
