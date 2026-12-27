"""Apply a source patch safely using tiered direct, three-way, and per-file fallback strategies."""
import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_GIT_ESCAPES = {
    'a': 0x07,
    'b': 0x08,
    'f': 0x0C,
    'n': 0x0A,
    'r': 0x0D,
    't': 0x09,
    'v': 0x0B,
    '\\': ord('\\'),
    '"': ord('"'),
}


def git(repo, *args, check=True, stdout=None):
    return subprocess.run(['git', '-C', str(repo), *map(str, args)], check=check, stdout=stdout)


def _git_bytes(repo, *args):
    return subprocess.check_output(['git', '-C', str(repo), *map(str, args)])


def _unquote_git_path(raw):
    if not (raw.startswith('"') and raw.endswith('"')):
        return raw
    inner = raw[1:-1]
    out = bytearray()
    i = 0
    while i < len(inner):
        ch = inner[i]
        if ch == '\\' and i + 1 < len(inner):
            nxt = inner[i + 1]
            if nxt in '01234567' and i + 3 < len(inner):
                out.append(int(inner[i + 1:i + 4], 8))
                i += 4
                continue
            if nxt in _GIT_ESCAPES:
                out.append(_GIT_ESCAPES[nxt])
                i += 2
                continue
        out.extend(ch.encode('utf-8'))
        i += 1
    return out.decode('utf-8', errors='surrogateescape')


def _strip_diff_prefix(path, prefix):
    if path.startswith(prefix):
        return path[len(prefix):]
    return path


def _parse_diff_git_line(line):
    rest = line[len('diff --git '):]
    tokens = []
    i = 0
    n = len(rest)
    while i < n:
        while i < n and rest[i] == ' ':
            i += 1
        if i >= n:
            break
        if rest[i] == '"':
            j = i + 1
            while j < n:
                if rest[j] == '\\' and j + 1 < n:
                    j += 2
                    continue
                if rest[j] == '"':
                    j += 1
                    break
                j += 1
            tokens.append(_unquote_git_path(rest[i:j]))
            i = j
        else:
            j = rest.find(' ', i)
            if j == -1:
                j = n
            tokens.append(rest[i:j])
            i = j
    if len(tokens) == 2:
        return [
            _strip_diff_prefix(tokens[0], 'a/'),
            _strip_diff_prefix(tokens[1], 'b/'),
        ]
    # Fallback for unquoted paths containing spaces (e.g. "diff --git a/x y b/x y").
    marker = ' b/'
    search = 0
    while True:
        idx = rest.find(marker, search)
        if idx == -1:
            break
        left = _strip_diff_prefix(rest[:idx], 'a/')
        right = rest[idx + len(marker):]
        if left == right:
            return [left, right]
        search = idx + 1
    return []


def split_patch_sections(patch_bytes):
    if not patch_bytes.startswith(b'diff --git '):
        idx = patch_bytes.find(b'\ndiff --git ')
        if idx == -1:
            raise RuntimeError('Patch contains no diff --git sections')
        patch_bytes = patch_bytes[idx + 1:]
    sections = [s for s in re.split(rb'(?m)(?=^diff --git )', patch_bytes) if s]
    if not sections:
        raise RuntimeError('Patch contains no diff --git sections')
    for section in sections:
        if not section.startswith(b'diff --git '):
            raise RuntimeError('Invalid patch section: missing diff --git header')
    return sections


def extract_section_paths(section):
    header_text = section.decode('utf-8', errors='surrogateescape')
    paths = []
    target_label = None
    lines = header_text.splitlines()
    if not lines:
        raise RuntimeError('Empty patch section')
    for line in lines[1:]:
        if line.startswith('@@ ') or line == 'GIT binary patch':
            break
        if line.startswith('--- '):
            p = _unquote_git_path(line[4:])
            if p != '/dev/null':
                paths.append(_strip_diff_prefix(p, 'a/'))
        elif line.startswith('+++ '):
            p = _unquote_git_path(line[4:])
            if p != '/dev/null':
                clean = _strip_diff_prefix(p, 'b/')
                paths.append(clean)
                target_label = clean
        elif line.startswith('rename from '):
            paths.append(_unquote_git_path(line[len('rename from '):]))
        elif line.startswith('rename to '):
            clean = _unquote_git_path(line[len('rename to '):])
            paths.append(clean)
            target_label = clean
        elif line.startswith('copy to '):
            clean = _unquote_git_path(line[len('copy to '):])
            paths.append(clean)
            target_label = clean
    header_paths = _parse_diff_git_line(lines[0])
    if not paths:
        paths.extend(header_paths)
    if target_label is None:
        if len(header_paths) == 2:
            target_label = header_paths[1]
        elif paths:
            target_label = paths[0]
        else:
            target_label = lines[0]
    unique_paths = list(dict.fromkeys(paths))
    return unique_paths, target_label


def get_unmerged(repo):
    raw = _git_bytes(repo, 'diff', '--name-only', '--diff-filter=U', '-z')
    return [entry.decode('utf-8', errors='surrogateescape') for entry in raw.split(b'\0') if entry]


def get_status_paths(repo):
    raw = _git_bytes(repo, 'status', '--porcelain', '-z')
    entries = raw.split(b'\0')
    paths = []
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if not entry:
            continue
        status = entry[:2].decode('ascii', errors='replace')
        path = entry[3:].decode('utf-8', errors='surrogateescape')
        paths.append(path)
        if ('R' in status or 'C' in status) and i < len(entries):
            old_path = entries[i].decode('utf-8', errors='surrogateescape')
            i += 1
            if old_path:
                paths.append(old_path)
    return list(dict.fromkeys(paths))


def find_conflict_markers(repo, rel_paths):
    hits = []
    for rel in rel_paths:
        target = repo / rel
        if target.is_symlink() or not target.is_file():
            continue
        data = target.read_bytes()
        for lineno, line in enumerate(data.splitlines(), start=1):
            if line.startswith(b'<<<<<<< ') or line.startswith(b'>>>>>>> '):
                hits.append(f'{rel}:{lineno}')
    return hits


def reset_repo(repo):
    git(repo, 'reset', '--hard', 'HEAD')
    git(repo, 'clean', '-fd')


def rollback_paths(repo, rel_paths):
    for rel in sorted(rel_paths):
        git(repo, 'reset', '-q', 'HEAD', '--', rel, check=False)
        if git(repo, 'ls-files', '--error-unmatch', '--', rel, check=False, stdout=subprocess.DEVNULL).returncode == 0:
            git(repo, 'checkout', '-q', 'HEAD', '--', rel, check=False)
        else:
            git(repo, 'clean', '-fd', '--', rel, check=False)
            target = repo / rel
            if target.is_file() or target.is_symlink():
                target.unlink()


def verify_clean_apply(repo):
    unmerged = get_unmerged(repo)
    if unmerged:
        reset_repo(repo)
        raise RuntimeError('Unresolved merge conflicts: ' + ', '.join(unmerged))
    markers = find_conflict_markers(repo, get_status_paths(repo))
    if markers:
        reset_repo(repo)
        raise RuntimeError('Conflict markers detected after apply: ' + ', '.join(markers))


def apply_section(repo, section_file, paths):
    # Strict safety order; every failed partial attempt is rolled back cleanly
    # before moving to the next sub-strategy.
    strategies = (
        ('direct', False, ('apply',)),
        ('three-way', True, ('apply', '--3way')),
        # In git 2.54+, --3way's xdl_merge ignores --ignore-space-change, so run
        # space-ignoring direct match first (requires 3 unchanged non-ws context lines).
        ('ignore-space-change', False, ('apply', '--ignore-space-change')),
        ('three-way-ignore-space-change', True, ('apply', '--3way', '--ignore-space-change')),
        ('c1-recount', False, ('apply', '-C1', '--recount')),
    )
    before_paths = set(get_status_paths(repo))
    for name, is_three_way, base_args in strategies:
        if is_three_way:
            result = git(repo, *base_args, section_file, check=False)
            ok = result.returncode == 0
        else:
            check_res = git(repo, *base_args, '--check', section_file, check=False)
            if check_res.returncode != 0:
                ok = False
            else:
                ok = git(repo, *base_args, section_file, check=False).returncode == 0
        after_paths = set(get_status_paths(repo))
        touched = set(paths) | (after_paths - before_paths)
        if ok:
            if not get_unmerged(repo) and not find_conflict_markers(repo, sorted(touched)):
                return name
        rollback_paths(repo, touched)
    return None


def apply(repo, patch, base):
    repo, patch = Path(repo).resolve(), Path(patch).resolve()
    if not re.fullmatch(r'[0-9a-f]{40}', base):
        raise ValueError('Patch base must be a full lowercase commit SHA')

    # Tier 1: Direct apply.
    if git(repo, 'apply', '--check', patch, check=False).returncode == 0:
        git(repo, 'apply', patch)
        verify_clean_apply(repo)
        print('Applied patch directly', flush=True)
        return 'direct'

    # Tier 2: Verified full three-way merge against the pinned base commit.
    print('Direct apply failed; trying a verified three-way merge', flush=True)
    git(repo, 'fetch', '--depth', '1', 'origin', base)
    with tempfile.TemporaryDirectory(prefix='horizon-patch-base-') as tmp:
        worktree = Path(tmp) / 'base'
        git(repo, 'worktree', 'add', '--detach', worktree, base)
        try:
            # Proves patch integrity against the pinned base commit before any fallback.
            git(worktree, 'apply', '--check', patch)
            three_way = git(repo, 'apply', '--3way', patch, check=False)
            unmerged = get_unmerged(repo)
            if three_way.returncode == 0 and not unmerged:
                verify_clean_apply(repo)
                print('Applied patch using a conflict-free three-way merge', flush=True)
                return 'three-way'
        finally:
            git(repo, 'worktree', 'remove', '--force', worktree)

    # Tier 3: Per-file safe fallback (base blobs are already in repo's object store).
    print('Full three-way merge had conflicts; trying per-file safe fallback', flush=True)
    reset_repo(repo)
    sections = split_patch_sections(patch.read_bytes())
    failed_files = []
    with tempfile.TemporaryDirectory(prefix='horizon-patch-sections-') as sec_tmp:
        sec_dir = Path(sec_tmp)
        for index, section in enumerate(sections):
            paths, label = extract_section_paths(section)
            section_file = sec_dir / f'{index:04d}.patch'
            section_file.write_bytes(section)
            strategy = apply_section(repo, section_file, paths)
            if strategy is None:
                failed_files.append(label)
            else:
                print(f'  [{strategy}] {label}', flush=True)

    if failed_files:
        reset_repo(repo)
        detail = 'Conflicting files ({}):\n{}'.format(
            len(failed_files),
            '\n'.join(f'  - {f}' for f in failed_files),
        )
        print(detail, file=sys.stderr, flush=True)
        raise subprocess.CalledProcessError(
            1,
            ['git', '-C', str(repo), 'apply', '--3way', str(patch)],
            stderr=detail,
        )

    verify_clean_apply(repo)
    print('Applied patch using per-file three-way fallback', flush=True)
    return 'three-way-fallback'


def main(argv=None):
    parser = argparse.ArgumentParser(description='Apply a source patch safely.')
    parser.add_argument('repo', help='Path to target git repository')
    parser.add_argument('patch', help='Path to patch file')
    parser.add_argument('base', help='Full 40-char lowercase pinned base commit SHA')
    parser.add_argument(
        '--mode-file',
        dest='mode_file',
        help='Write the winning apply mode (direct, three-way, three-way-fallback) here on success',
    )
    args = parser.parse_args(argv)
    try:
        mode = apply(args.repo, args.patch, args.base)
    except (ValueError, RuntimeError, subprocess.CalledProcessError) as exc:
        raise SystemExit(f'Patch adaptation failed safely: {exc}')
    if args.mode_file:
        mode_path = Path(args.mode_file)
        mode_path.parent.mkdir(parents=True, exist_ok=True)
        mode_path.write_text(mode + '\n', encoding='utf-8', newline='\n')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
