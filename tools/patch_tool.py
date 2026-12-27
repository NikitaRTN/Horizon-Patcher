"""Simple helper for inspecting, editing, and exporting the code-only privacy patch.

Usage:
  python tools/patch_tool.py status
  python tools/patch_tool.py checkout <upstream-dir> [--tag launcher@0.2.142]
  python tools/patch_tool.py export <upstream-dir>

Pipeline:
  1. tests/apply_patch.py        -> patches/privacy.patch (core logic only)
  2. tests/apply_rules.py        -> patches/overlay/ + deterministic semantic rules
  3. tests/apply_translations.py -> patches/translations.json
  4. tests/prune_translations.py -> remove obsolete upstream keys (idempotent)

Documentation and translation tables are excluded from privacy.patch so rebases
stay tiny and conflict-free.
"""
import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'tests'))
import apply_rules  # noqa: E402

PATCH = ROOT / 'patches' / 'privacy.patch'
BASE = ROOT / 'patches' / 'privacy.base'
OVERLAY = ROOT / 'patches' / 'overlay'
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


def git_head_text(upstream: Path, rel: str) -> str:
    raw = subprocess.check_output(['git', '-C', str(upstream), 'show', f'HEAD:{rel}'])
    return raw.decode('utf-8').replace('\r\n', '\n')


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


def overlay_rel_paths() -> list[str]:
    if not OVERLAY.is_dir():
        return []
    return sorted(
        p.relative_to(OVERLAY).as_posix()
        for p in OVERLAY.rglob('*')
        if p.is_file()
    )


def clean_upstream(upstream: Path) -> None:
    run(['git', '-C', str(upstream), 'reset', '--hard', 'HEAD'])
    run(['git', '-C', str(upstream), 'clean', '-fd', 'launcher/'])


def cmd_status(_args: argparse.Namespace) -> None:
    base = BASE.read_text(encoding='utf-8').strip()
    tag = latest_upstream_tag()
    verify_patch_hygiene(PATCH)
    sections = PATCH.read_text(encoding='utf-8').split('diff --git ')[1:]
    overlays = overlay_rel_paths()
    print(f'privacy.base : {base}')
    print(f'latest tag   : {tag}')
    print(f'privacy.patch: {PATCH.stat().st_size} bytes, {len(sections)} code files')
    print(f'overlay      : {len(overlays)} files in patches/overlay/')
    print(
        f'apply_rules  : {len(apply_rules.ALL_RULES)} rules '
        f'({len(apply_rules.RULE_ONLY_FILES)} rule-only files, {len(apply_rules.HYBRID_FILES)} hybrid files)'
    )


def cmd_checkout(args: argparse.Namespace) -> None:
    upstream = Path(args.dir).resolve()
    base = BASE.read_text(encoding='utf-8').strip()
    target = args.tag or latest_upstream_tag() if args.latest else (args.tag or base)
    if not upstream.exists():
        run(['git', '-c', 'core.autocrlf=false', '-c', 'core.longpaths=true', 'clone',
             '--depth', '1', '--branch', target, 'https://github.com/horizon-rust/horizon.git', str(upstream)])
    else:
        clean_upstream(upstream)
        if args.tag or args.latest:
            run(['git', '-C', str(upstream), 'fetch', '--depth', '1', 'origin', 'tag', target])
            run(['git', '-C', str(upstream), 'checkout', '--detach', target])
    run([sys.executable, str(ROOT / 'tests' / 'apply_patch.py'), str(upstream), str(PATCH), base])
    run([sys.executable, str(ROOT / 'tests' / 'apply_rules.py'), str(upstream), str(OVERLAY)])
    run([sys.executable, str(ROOT / 'tests' / 'apply_translations.py'), str(upstream / 'launcher' / 'lang'), str(TRANSLATIONS)])
    run([sys.executable, str(ROOT / 'tests' / 'prune_translations.py'), str(upstream / 'launcher' / 'lang')])
    print(f'Ready to edit code in {upstream} (base {target}).')
    print(f'After editing, run: python tools/patch_tool.py export "{upstream}"')


def sync_overlay_from_upstream(upstream: Path, rel_paths: list[str]) -> None:
    for rel in rel_paths:
        src = upstream / rel
        if not src.is_file():
            continue
        text = src.read_bytes().replace(b'\r\n', b'\n').decode('utf-8')
        dst = OVERLAY / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text(text, encoding='utf-8', newline='\n')
        verify_patch_hygiene(dst)


def verify_rule_only_files_unchanged(upstream: Path) -> None:
    diverged: list[str] = []
    for rel in apply_rules.RULE_ONLY_FILES:
        path = upstream / rel
        if not path.is_file():
            diverged.append(f'{rel} (missing in upstream)')
            continue
        expected = apply_rules.apply_rules_to_map(
            {rel: git_head_text(upstream, rel)},
            tuple(r for r in apply_rules.ALL_RULES if r.file == rel),
        )[rel]
        actual = path.read_bytes().replace(b'\r\n', b'\n').decode('utf-8')
        if actual != expected:
            diverged.append(rel)
    if diverged:
        raise RuntimeError(
            'Rule-only file(s) diverged from tests/apply_rules.py output: '
            + ', '.join(diverged)
            + '. Update tests/apply_rules.py before exporting.'
        )


def cmd_export(args: argparse.Namespace) -> None:
    upstream = Path(args.dir).resolve()
    new_base = run(['git', '-C', str(upstream), 'rev-parse', 'HEAD'], capture=True).stdout.strip()
    overlays = overlay_rel_paths()

    # 1. Sync overlay files back to patches/overlay/ as pure-LF UTF-8.
    sync_overlay_from_upstream(upstream, overlays)

    # 2. Ensure rule-only files match deterministic apply_rules.py output.
    verify_rule_only_files_unchanged(upstream)

    # 3. Revert hybrid rules (and restore removed blocks from HEAD) before diffing.
    head_contents = {rel: git_head_text(upstream, rel) for rel in apply_rules.HYBRID_FILES}
    apply_rules.revert_hybrid_rules(upstream, head_contents=head_contents)

    # 4. Export code-only privacy.patch excluding overlay, rule-only, docs, and lang files.
    exclusions = list(EXCLUDED_PREFIXES)
    exclusions.extend(f':(exclude){rel}' for rel in overlays)
    exclusions.extend(f':(exclude){rel}' for rel in apply_rules.RULE_ONLY_FILES)
    # Normalize modified code files to pure LF before staging so Windows core.autocrlf
    # settings never emit spurious CRLF hunks into privacy.patch.
    changed = run(
        ['git', '-C', str(upstream), '-c', 'core.autocrlf=false', 'diff', '--name-only', 'HEAD', '--', '.', *exclusions],
        capture=True,
    ).stdout.splitlines()
    for rel in changed:
        target = upstream / rel
        if target.is_file():
            data = target.read_bytes()
            if b'\r\n' in data:
                target.write_bytes(data.replace(b'\r\n', b'\n'))
    run(['git', '-C', str(upstream), '-c', 'core.autocrlf=false', 'add', '-A'])
    diff_cmd = [
        'git', '-C', str(upstream), '-c', 'core.autocrlf=false',
        'diff', '--cached', '--binary', '--full-index',
        f'--output={PATCH}', 'HEAD', '--', '.', *exclusions,
    ]
    run(diff_cmd)
    verify_patch_hygiene(PATCH)
    BASE.write_text(f'{new_base}\n', encoding='utf-8', newline='\n')

    # 5. Verify clean direct apply -> apply_rules -> translations -> pruning -> guards.
    clean_upstream(upstream)
    run([sys.executable, str(ROOT / 'tests' / 'apply_patch.py'), str(upstream), str(PATCH), new_base])
    run([sys.executable, str(ROOT / 'tests' / 'apply_rules.py'), str(upstream), str(OVERLAY)])
    run([sys.executable, str(ROOT / 'tests' / 'apply_translations.py'), str(upstream / 'launcher' / 'lang'), str(TRANSLATIONS)])
    run([sys.executable, str(ROOT / 'tests' / 'prune_translations.py'), str(upstream / 'launcher' / 'lang')])
    run(['pwsh', '-NoProfile', '-File', str(ROOT / 'tests' / 'no-launcher-patcher-ui.ps1'), '-Source', str(upstream / 'launcher' / 'src')])
    run(['pwsh', '-NoProfile', '-File', str(ROOT / 'tests' / 'no-partner.ps1'), '-Source', str(upstream / 'launcher' / 'src')])
    clean_upstream(upstream)

    sections = PATCH.read_text(encoding='utf-8').split('diff --git ')[1:]
    print(
        f'Exported clean code-only patch: {PATCH.stat().st_size} bytes, {len(sections)} files, '
        f'{len(overlays)} overlay files, {len(apply_rules.ALL_RULES)} rules, base {new_base}'
    )


def main() -> None:
    parser = argparse.ArgumentParser(description='Manage the Horizon-Patcher code-only patch.')
    sub = parser.add_subparsers(dest='command', required=True)

    p_status = sub.add_parser('status', help='Show base commit, latest tag, patch, overlay, and rule stats.')
    p_status.set_defaults(func=cmd_status)

    p_checkout = sub.add_parser('checkout', help='Prepare an upstream workspace with patches and rules applied.')
    p_checkout.add_argument('dir', help='Path to upstream checkout directory')
    p_checkout.add_argument('--tag', help='Specific upstream tag (e.g. launcher@0.2.142)')
    p_checkout.add_argument('--latest', action='store_true', help='Use the latest official upstream tag')
    p_checkout.set_defaults(func=cmd_checkout)

    p_export = sub.add_parser('export', help='Export code-only privacy.patch and verify the full pipeline.')
    p_export.add_argument('dir', help='Path to edited upstream checkout directory')
    p_export.set_defaults(func=cmd_export)

    args = parser.parse_args()
    args.func(args)


if __name__ == '__main__':
    main()
