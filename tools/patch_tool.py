"""Simple helper for inspecting, editing, and exporting the code-only privacy patch.

Usage:
  python tools/patch_tool.py status
  python tools/patch_tool.py checkout <upstream-dir> [--tag launcher@0.2.136]
  python tools/patch_tool.py export <upstream-dir>

Only code files are exported into patches/privacy.patch; translations live in
patches/translations.json and are merged as JSON by tests/apply_translations.py.
Documentation files are excluded so they never create merge conflicts.
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PATCH = ROOT / 'patches' / 'privacy.patch'
BASE = ROOT / 'patches' / 'privacy.base'
TRANSLATIONS = ROOT / 'patches' / 'translations.json'
TAG_RE = re.compile(r'^launcher@[0-9]+\.[0-9]+\.[0-9]+$')

# Non-code paths excluded from privacy.patch to keep rebases tiny and conflict-free.
EXCLUDED_PREFIXES = (
    ':(exclude)launcher/lang/',
    ':(exclude)tools/lang_review/',
    ':(exclude)docs/',
    ':(exclude)launcher/README.md',
)


def run(cmd: list[str], *, check: bool = True, capture: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, check=check, text=True, encoding='utf-8', capture_output=capture)


def latest_upstream_tag() -> str:
    raw = run([
        'gh', 'release', 'list', '--repo', 'horizon-rust/horizon',
        '--limit', '50', '--json', 'tagName,isDraft,isPrerelease',
    ], capture=True).stdout
    for item in json.loads(raw):
        if not item.get('isDraft') and not item.get('isPrerelease') and TAG_RE.match(item.get('tagName', '')):
            return item['tagName']
    raise RuntimeError('No official launcher@* release found')


def verify_patch_hygiene(path: Path) -> None:
    data = path.read_bytes()
    if b'\r' in data:
        raise ValueError(f'{path}: contains CR bytes; expected pure LF')
    text = data.decode('utf-8')
    bad = [i for i, ch in enumerate(text) if (ord(ch) < 32 and ch not in '\n\t') or ord(ch) == 0xFFFD]
    if bad:
        raise ValueError(f'{path}: contains control chars or U+FFFD at {bad[:10]}')


def cmd_status(_args: argparse.Namespace) -> None:
    base = BASE.read_text(encoding='utf-8').strip()
    tag = latest_upstream_tag()
    verify_patch_hygiene(PATCH)
    sections = PATCH.read_text(encoding='utf-8').split('diff --git ')[1:]
    print(f'privacy.base : {base}')
    print(f'latest tag   : {tag}')
    print(f'privacy.patch: {PATCH.stat().st_size} bytes, {len(sections)} code files')


def cmd_checkout(args: argparse.Namespace) -> None:
    upstream = Path(args.dir).resolve()
    base = BASE.read_text(encoding='utf-8').strip()
    target = args.tag or latest_upstream_tag() if args.latest else (args.tag or base)
    if not upstream.exists():
        run(['git', '-c', 'core.autocrlf=false', '-c', 'core.longpaths=true', 'clone',
             '--depth', '1', '--branch', target, 'https://github.com/horizon-rust/horizon.git', str(upstream)])
    else:
        run(['git', '-C', str(upstream), 'reset', '--hard', 'HEAD'])
        run(['git', '-C', str(upstream), 'clean', '-fd', 'launcher/src/'])
        if args.tag or args.latest:
            run(['git', '-C', str(upstream), 'fetch', '--depth', '1', 'origin', 'tag', target])
            run(['git', '-C', str(upstream), 'checkout', '--detach', target])
    run([sys.executable, str(ROOT / 'tests' / 'apply_patch.py'), str(upstream), str(PATCH), base])
    run([sys.executable, str(ROOT / 'tests' / 'apply_translations.py'), str(upstream / 'launcher' / 'lang'), str(TRANSLATIONS)])
    run([sys.executable, str(ROOT / 'tests' / 'prune_translations.py'), str(upstream / 'launcher' / 'lang')])
    print(f'Ready to edit code in {upstream} (base {target}).')
    print(f'After editing, run: python tools/patch_tool.py export "{upstream}"')


def cmd_export(args: argparse.Namespace) -> None:
    upstream = Path(args.dir).resolve()
    new_base = run(['git', '-C', str(upstream), 'rev-parse', 'HEAD'], capture=True).stdout.strip()
    run(['git', '-C', str(upstream), 'add', '-A'])
    diff_cmd = [
        'git', '-C', str(upstream), '-c', 'core.autocrlf=false',
        'diff', '--cached', '--binary', '--full-index',
        f'--output={PATCH}', 'HEAD', '--', '.', *EXCLUDED_PREFIXES,
    ]
    run(diff_cmd)
    verify_patch_hygiene(PATCH)
    BASE.write_text(f'{new_base}\n', encoding='utf-8', newline='\n')

    # Verify clean direct apply + JSON translations + pruning + guards from scratch.
    run(['git', '-C', str(upstream), 'reset', '--hard', 'HEAD'])
    run(['git', '-C', str(upstream), 'clean', '-fd', 'launcher/src/'])
    run([sys.executable, str(ROOT / 'tests' / 'apply_patch.py'), str(upstream), str(PATCH), new_base])
    run([sys.executable, str(ROOT / 'tests' / 'apply_translations.py'), str(upstream / 'launcher' / 'lang'), str(TRANSLATIONS)])
    run([sys.executable, str(ROOT / 'tests' / 'prune_translations.py'), str(upstream / 'launcher' / 'lang')])
    run(['pwsh', '-NoProfile', '-File', str(ROOT / 'tests' / 'no-launcher-patcher-ui.ps1'), '-Source', str(upstream / 'launcher' / 'src')])
    run(['pwsh', '-NoProfile', '-File', str(ROOT / 'tests' / 'no-partner.ps1'), '-Source', str(upstream / 'launcher' / 'src')])
    run(['git', '-C', str(upstream), 'reset', '--hard', 'HEAD'])
    run(['git', '-C', str(upstream), 'clean', '-fd', 'launcher/src/'])

    sections = PATCH.read_text(encoding='utf-8').split('diff --git ')[1:]
    print(f'Exported clean code-only patch: {PATCH.stat().st_size} bytes, {len(sections)} files, base {new_base}')


def main() -> None:
    parser = argparse.ArgumentParser(description='Manage the Horizon-Patcher code-only patch.')
    sub = parser.add_subparsers(dest='command', required=True)

    p_status = sub.add_parser('status', help='Show base commit, latest upstream tag, and patch size.')
    p_status.set_defaults(func=cmd_status)

    p_checkout = sub.add_parser('checkout', help='Prepare an upstream workspace with patches applied.')
    p_checkout.add_argument('dir', help='Path to upstream checkout directory')
    p_checkout.add_argument('--tag', help='Specific upstream tag (e.g. launcher@0.2.136)')
    p_checkout.add_argument('--latest', action='store_true', help='Use the latest official upstream tag')
    p_checkout.set_defaults(func=cmd_checkout)

    p_export = sub.add_parser('export', help='Export code-only privacy.patch and verify all checks.')
    p_export.add_argument('dir', help='Path to edited upstream checkout directory')
    p_export.set_defaults(func=cmd_export)

    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
