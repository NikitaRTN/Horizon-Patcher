import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from apply_patch import apply

SCRIPT = Path(__file__).resolve().parent / 'apply_patch.py'


def run(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *map(str, args)], stderr=subprocess.STDOUT)


def has_conflict_markers(repo):
    status = subprocess.check_output(
        ['git', '-C', str(repo), 'status', '--porcelain', '-z'],
    )
    for entry in status.split(b'\0'):
        if not entry:
            continue
        path = Path(repo) / entry[3:].decode('utf-8', errors='surrogateescape')
        if path.is_file() and not path.is_symlink():
            for line in path.read_bytes().splitlines():
                if line.startswith((b'<<<<<<< ', b'>>>>>>> ')):
                    return True
    return False


class AdaptationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix='adapt-test-')
        self.addCleanup(self.temp.cleanup)
        root = Path(self.temp.name)
        self.root = root
        self.origin = root / 'origin'
        self.origin.mkdir()
        run(self.origin, 'init', '-q')
        run(self.origin, 'config', 'user.name', 'Test')
        run(self.origin, 'config', 'user.email', 'test@example.invalid')
        run(self.origin, 'config', 'core.autocrlf', 'false')
        self.original = [f'line-{i}' for i in range(20)]
        f = self.origin / 'example.txt'
        f.write_text('\n'.join(self.original) + '\n', encoding='utf-8', newline='\n')
        run(self.origin, 'add', '.')
        run(self.origin, 'commit', '-qm', 'base')
        self.base = run(self.origin, 'rev-parse', 'HEAD').decode().strip()
        edited = self.original.copy()
        edited[10] = 'patched-10'
        f.write_text('\n'.join(edited) + '\n', encoding='utf-8', newline='\n')
        self.patch = root / 'privacy.patch'
        self.patch.write_bytes(run(self.origin, 'diff', '--binary'))
        run(self.origin, 'checkout', '--', 'example.txt')
        self.clone = root / 'target'

    def clone_with_upstream_change(self, index=None):
        if index is not None:
            edited = self.original.copy()
            edited[index] = f'upstream-{index}'
            (self.origin / 'example.txt').write_text('\n'.join(edited) + '\n', encoding='utf-8', newline='\n')
            run(self.origin, 'add', '.')
            run(self.origin, 'commit', '-qm', 'upstream change')
        subprocess.run(['git', '-c', 'core.autocrlf=false', 'clone', '-q', str(self.origin), str(self.clone)], check=True)

    def test_direct_application(self):
        self.clone_with_upstream_change()
        self.assertEqual(apply(self.clone, self.patch, self.base), 'direct')
        self.assertIn('patched-10', (self.clone / 'example.txt').read_text())

    def test_three_way_keeps_both_nonconflicting_changes(self):
        self.clone_with_upstream_change(7)
        self.assertEqual(apply(self.clone, self.patch, self.base), 'three-way')
        text = (self.clone / 'example.txt').read_text()
        self.assertIn('upstream-7', text)
        self.assertIn('patched-10', text)

    def test_conflicts_stop_the_adaptation(self):
        self.clone_with_upstream_change(10)
        with self.assertRaises(subprocess.CalledProcessError):
            apply(self.clone, self.patch, self.base)

    def test_base_must_be_a_full_commit(self):
        self.clone_with_upstream_change()
        with self.assertRaises(ValueError):
            apply(self.clone, self.patch, 'main')

    def test_whitespace_reformat_resolves_via_fallback(self):
        origin = self.root / 'ws-origin'
        origin.mkdir()
        run(origin, 'init', '-q')
        run(origin, 'config', 'user.name', 'Test')
        run(origin, 'config', 'user.email', 'test@example.invalid')
        run(origin, 'config', 'core.autocrlf', 'false')
        lines = [f'    line-{i}' for i in range(20)]
        f = origin / 'sample.rs'
        f.write_text('\n'.join(lines) + '\n', encoding='utf-8', newline='\n')
        run(origin, 'add', '.')
        run(origin, 'commit', '-qm', 'base')
        base = run(origin, 'rev-parse', 'HEAD').decode().strip()

        patched = lines.copy()
        patched[10] = '    patched-10'
        f.write_text('\n'.join(patched) + '\n', encoding='utf-8', newline='\n')
        patch = self.root / 'ws.patch'
        patch.write_bytes(run(origin, 'diff', '--binary'))
        run(origin, 'checkout', '--', 'sample.rs')

        # Upstream re-indents adjacent context lines (lines 9 and 11).
        upstream = lines.copy()
        upstream[9] = '        line-9'
        upstream[11] = '        line-11'
        f.write_text('\n'.join(upstream) + '\n', encoding='utf-8', newline='\n')
        run(origin, 'add', '.')
        run(origin, 'commit', '-qm', 'rustfmt reindent')

        target = self.root / 'ws-target'
        subprocess.run(['git', '-c', 'core.autocrlf=false', 'clone', '-q', str(origin), str(target)], check=True)
        self.assertEqual(apply(target, patch, base), 'three-way-fallback')
        result = (target / 'sample.rs').read_text(encoding='utf-8')
        self.assertIn('patched-10', result)
        self.assertIn('        line-9', result)
        self.assertIn('        line-11', result)
        self.assertFalse(has_conflict_markers(target))

    def test_nearby_line_edit_resolves_via_c1_fallback(self):
        # Strip index blob SHAs so Tier 2 (--3way) cannot resolve via base blobs,
        # exercising Tier 3's -C1 --recount sub-strategy on an edit 2 lines away.
        raw_patch = self.patch.read_bytes()
        no_index_patch = self.root / 'no-index.patch'
        no_index_patch.write_bytes(
            re.sub(rb'(?m)^index [0-9a-f]+\.\.[0-9a-f]+.*\n', b'', raw_patch)
        )
        self.clone_with_upstream_change(8)
        self.assertEqual(apply(self.clone, no_index_patch, self.base), 'three-way-fallback')
        text = (self.clone / 'example.txt').read_text(encoding='utf-8')
        self.assertIn('upstream-8', text)
        self.assertIn('patched-10', text)
        self.assertFalse(has_conflict_markers(self.clone))

    def test_same_line_conflict_rolls_back_cleanly_with_no_markers(self):
        origin = self.root / 'multi-origin'
        origin.mkdir()
        run(origin, 'init', '-q')
        run(origin, 'config', 'user.name', 'Test')
        run(origin, 'config', 'user.email', 'test@example.invalid')
        run(origin, 'config', 'core.autocrlf', 'false')

        names = ('file_a.txt', 'file_b.txt', 'file_c.txt')
        for name in names:
            (origin / name).write_text('\n'.join(self.original) + '\n', encoding='utf-8', newline='\n')
        run(origin, 'add', '.')
        run(origin, 'commit', '-qm', 'base')
        base = run(origin, 'rev-parse', 'HEAD').decode().strip()

        for name in names:
            patched = self.original.copy()
            patched[10] = f'patched-{name}-10'
            (origin / name).write_text('\n'.join(patched) + '\n', encoding='utf-8', newline='\n')
        patch = self.root / 'multi.patch'
        patch.write_bytes(run(origin, 'diff', '--binary'))
        run(origin, 'checkout', '--', *names)

        # file_a and file_c have true same-line conflicts; file_b is non-conflicting.
        for name, idx in (('file_a.txt', 10), ('file_b.txt', 7), ('file_c.txt', 10)):
            upstream = self.original.copy()
            upstream[idx] = f'upstream-{name}-{idx}'
            (origin / name).write_text('\n'.join(upstream) + '\n', encoding='utf-8', newline='\n')
        run(origin, 'add', '.')
        run(origin, 'commit', '-qm', 'upstream multi changes')

        target = self.root / 'multi-target'
        subprocess.run(['git', '-c', 'core.autocrlf=false', 'clone', '-q', str(origin), str(target)], check=True)
        with self.assertRaises(subprocess.CalledProcessError) as ctx:
            apply(target, patch, base)

        err_text = ctx.exception.stderr or ''
        self.assertIn('file_a.txt', err_text)
        self.assertIn('file_c.txt', err_text)
        self.assertNotIn('file_b.txt', err_text)
        status = run(target, 'status', '--porcelain').decode('utf-8')
        self.assertEqual(status, '')
        self.assertFalse(has_conflict_markers(target))

    def test_mode_file_records_apply_mode(self):
        cases = (
            ('direct', None, self.patch),
            ('three-way', 7, self.patch),
        )
        for idx, (expected_mode, upstream_line, patch_file) in enumerate(cases):
            with self.subTest(mode=expected_mode):
                origin = self.root / f'mode-origin-{idx}'
                origin.mkdir()
                run(origin, 'init', '-q')
                run(origin, 'config', 'user.name', 'Test')
                run(origin, 'config', 'user.email', 'test@example.invalid')
                run(origin, 'config', 'core.autocrlf', 'false')
                (origin / 'example.txt').write_text('\n'.join(self.original) + '\n', encoding='utf-8', newline='\n')
                run(origin, 'add', '.')
                run(origin, 'commit', '-qm', 'base')
                base = run(origin, 'rev-parse', 'HEAD').decode().strip()
                if upstream_line is not None:
                    edited = self.original.copy()
                    edited[upstream_line] = f'upstream-{upstream_line}'
                    (origin / 'example.txt').write_text('\n'.join(edited) + '\n', encoding='utf-8', newline='\n')
                    run(origin, 'add', '.')
                    run(origin, 'commit', '-qm', 'upstream')
                target = self.root / f'mode-target-{idx}'
                subprocess.run(['git', '-c', 'core.autocrlf=false', 'clone', '-q', str(origin), str(target)], check=True)
                mode_file = self.root / f'mode-{idx}.txt'
                proc = subprocess.run(
                    [sys.executable, str(SCRIPT), str(target), str(patch_file), base, '--mode-file', str(mode_file)],
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(proc.returncode, 0, msg=proc.stderr)
                self.assertEqual(mode_file.read_text(encoding='utf-8').strip(), expected_mode)

        with self.subTest(mode='three-way-fallback'):
            origin = self.root / 'mode-origin-fb'
            origin.mkdir()
            run(origin, 'init', '-q')
            run(origin, 'config', 'user.name', 'Test')
            run(origin, 'config', 'user.email', 'test@example.invalid')
            run(origin, 'config', 'core.autocrlf', 'false')
            lines = [f'    line-{i}' for i in range(20)]
            f = origin / 'sample.rs'
            f.write_text('\n'.join(lines) + '\n', encoding='utf-8', newline='\n')
            run(origin, 'add', '.')
            run(origin, 'commit', '-qm', 'base')
            base = run(origin, 'rev-parse', 'HEAD').decode().strip()
            patched = lines.copy()
            patched[10] = '    patched-10'
            f.write_text('\n'.join(patched) + '\n', encoding='utf-8', newline='\n')
            patch = self.root / 'mode-fb.patch'
            patch.write_bytes(run(origin, 'diff', '--binary'))
            run(origin, 'checkout', '--', 'sample.rs')
            upstream = lines.copy()
            upstream[9] = '        line-9'
            upstream[11] = '        line-11'
            f.write_text('\n'.join(upstream) + '\n', encoding='utf-8', newline='\n')
            run(origin, 'add', '.')
            run(origin, 'commit', '-qm', 'reindent')
            target = self.root / 'mode-target-fb'
            subprocess.run(['git', '-c', 'core.autocrlf=false', 'clone', '-q', str(origin), str(target)], check=True)
            mode_file = self.root / 'mode-fb.txt'
            proc = subprocess.run(
                [sys.executable, str(SCRIPT), str(target), str(patch), base, '--mode-file', str(mode_file)],
                capture_output=True,
                text=True,
            )
            self.assertEqual(proc.returncode, 0, msg=proc.stderr)
            self.assertEqual(mode_file.read_text(encoding='utf-8').strip(), 'three-way-fallback')


if __name__ == '__main__':
    unittest.main()
