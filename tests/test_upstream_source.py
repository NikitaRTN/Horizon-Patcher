"""Tests for tests/upstream_source.py against a synthetic upstream repository."""

import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from upstream_source import SourceError, classify, resolve  # noqa: E402


def git(repo, *args, env_extra=None):
    env = dict(os.environ, **env_extra) if env_extra else os.environ
    run = subprocess.run(["git", "-C", str(repo), *map(str, args)],
                         capture_output=True, text=True, env=env)
    assert run.returncode == 0, (run.stdout, run.stderr)
    return run.stdout.strip()


def commit(repo, branch, message, when):
    """One commit on `branch` with a fixed committer time (ISO, UTC)."""
    born = subprocess.run(["git", "-C", str(repo), "rev-parse", "-q", "--verify", "HEAD"],
                          capture_output=True).returncode == 0
    if born:
        git(repo, "checkout", "-q", branch)
    # An unborn repository lands its first commit on the current branch as-is.
    target = Path(repo) / f"{branch.replace('/', '-')}.txt"
    target.write_text(f"{branch}: {message}\n", encoding="utf-8")
    git(repo, "add", "-A")
    env = {"GIT_AUTHOR_DATE": when, "GIT_COMMITTER_DATE": when,
           "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
           "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
    run = subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", message],
                         capture_output=True, text=True, env=dict(os.environ, **env))
    assert run.returncode == 0, run.stderr
    full = "refs/heads/" + branch
    if subprocess.run(["git", "-C", str(repo), "rev-parse", "-q", "--verify", full],
                      capture_output=True).returncode == 0:
        return git(repo, "rev-parse", full)
    return git(repo, "rev-parse", "HEAD")


class UpstreamSourceTests(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory(prefix="horizon-upstream-source-")
        self.repo = Path(self.dir.name) / "upstream"
        self.repo.mkdir()
        git(self.repo, "init", "-q", "-b", "main")
        self.origin = Path(self.dir.name) / "origin.git"
        self.origin.mkdir()
        git(self.origin, "init", "-q", "--bare", "-b", "main")
        git(self.repo, "remote", "add", "origin", str(self.origin))
        # The files resolve_mirror refuses to build without, as the first commit's content.
        for required in ("crates/horizon-release-sign/release-keys.txt",
                         "launcher/release-mirror/mirror-launcher-keys.txt"):
            path = self.repo / required
            path.parent.mkdir(parents=True)
            path.write_text("# key\n", encoding="utf-8")
        # Two parallel lines that merge cleanly: mirror/01-... extends main's file.
        self.base = commit(self.repo, "main", "first", "2026-12-06T08:00:00+00:00")
        self.main_tip = commit(self.repo, "main", "second on main", "2026-12-06T09:54:16+00:00")
        git(self.repo, "checkout", "-q", "-b", "mirror/01-download-fallback", self.base)
        self.mirror_tip = commit(self.repo, "mirror/01-download-fallback", "mirror work",
                                 "2026-12-06T10:00:00+00:00")
        git(self.repo, "push", "-q", "origin", "--mirror")
        self.published = "2026-12-06T12:00:36Z"

    def tearDown(self):
        self.dir.cleanup()

    def test_classifies_only_launcher_release_tags(self):
        self.assertEqual(classify("launcher@0.2.108"), "tag")
        self.assertEqual(classify("launcher@0.2.109-mirror.4"), "mirror")
        for bad in ["nightly", "nightly-2026-12-06", "launcher@0.2", "launcher@0.2.109-mirror",
                    "launcher@0.2.109-mirror.4x", "launcher@0.2.109-mirror.x"]:
            with self.assertRaises(SourceError):
                classify(bad)

    def test_tagged_release_uses_the_upstream_tag(self):
        git(self.repo, "tag", "launcher@0.2.108", self.main_tip)
        out = resolve(self.repo, "launcher@0.2.108")
        self.assertEqual(out["kind"], "tag")
        self.assertEqual(out["commit"], self.main_tip)

    def test_pinned_mirror_source_uses_exact_patch_base_without_remerging(self):
        out = resolve(self.repo, "launcher@0.2.109-mirror.4", self.published,
                       expected_base=self.base)
        self.assertEqual(out["kind"], "mirror-pinned")
        self.assertEqual(out["commit"], self.base)
        self.assertIsNone(out["mirror_tip"])
        self.assertIsNone(out["main_tip"])

    def test_pinned_mirror_source_rejects_unknown_or_invalid_base(self):
        with self.assertRaises(SourceError):
            resolve(self.repo, "launcher@0.2.109-mirror.4", self.published,
                    expected_base="f" * 40)
        git(self.repo, "checkout", "-q", "main")
        git(self.repo, "rm", "-q", "launcher/release-mirror/mirror-launcher-keys.txt")
        env = {"GIT_AUTHOR_DATE": "2026-12-06T09:00:00+00:00", "GIT_COMMITTER_DATE": "2026-12-06T09:00:00+00:00",
               "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@t",
               "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@t"}
        run = subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "remove mirror key"],
                             capture_output=True, text=True, env=dict(os.environ, **env))
        assert run.returncode == 0, run.stderr
        without_keys = git(self.repo, "rev-parse", "HEAD")
        with self.assertRaises(SourceError):
            resolve(self.repo, "launcher@0.2.109-mirror.4", self.published,
                    expected_base=without_keys)
        late = commit(self.repo, "main", "after published", "2026-12-06T15:00:00+00:00")
        with self.assertRaises(SourceError):
            resolve(self.repo, "launcher@0.2.109-mirror.4", self.published,
                    expected_base=late)

    def test_pinned_tag_source_must_match_patch_base(self):
        git(self.repo, "tag", "launcher@0.2.108", self.main_tip)
        with self.assertRaises(SourceError):
            resolve(self.repo, "launcher@0.2.108", expected_base=self.base)

    def test_mirror_release_is_the_merged_source(self):
        out = resolve(self.repo, "launcher@0.2.109-mirror.1", self.published)
        self.assertEqual(out["kind"], "mirror")
        self.assertEqual(out["mirror_tip"], self.mirror_tip)
        self.assertEqual(out["main_tip"], self.main_tip)
        parents = git(self.repo, "show", "-s", "--format=%P", out["commit"]).split()
        self.assertEqual(parents, [self.mirror_tip, self.main_tip])
        # The merge committed by the helper holds both sources.
        self.assertIn("second on main", git(self.repo, "show", f'{out["commit"]}:main.txt'))
        self.assertIn("mirror work", git(self.repo, "show", f'{out["commit"]}:mirror-01-download-fallback.txt'))

    def test_main_tip_stops_at_the_release_publish_time(self):
        later = commit(self.repo, "main", "after the release", "2026-12-06T18:00:00+00:00")
        git(self.repo, "push", "-q", "origin", "--mirror")
        out = resolve(self.repo, "launcher@0.2.109-mirror.1", self.published)
        self.assertNotEqual(out["main_tip"], later)
        again = resolve(self.repo, "launcher@0.2.109-mirror.1",
                        "2026-12-06T19:00:00Z")
        self.assertEqual(again["main_tip"], later)

    def test_merge_conflict_fails_closed(self):
        git(self.repo, "checkout", "-q", "mirror/01-download-fallback")
        (Path(self.repo) / "main.txt").write_text("different mirror edit\n", encoding="utf-8")
        git(self.repo, "add", "-A")
        subprocess.run(["git", "-C", str(self.repo), "commit", "-q", "-m", "clashing edit"],
                       check=True)
        conflict_tip = git(self.repo, "rev-parse", "mirror/01-download-fallback")
        subprocess.run(["git", "-C", str(self.repo), "push", "-q", "--mirror", "origin"], check=True)
        with self.assertRaises(SourceError) as caught:
            resolve(self.repo, "launcher@0.2.109-mirror.1", self.published,
                    mirror_tip=conflict_tip)
        self.assertIn("manual review required", str(caught.exception))

    def test_missing_published_time_is_refused(self):
        with self.assertRaises(SourceError):
            resolve(self.repo, "launcher@0.2.109-mirror.1", None)

    def test_bad_published_time_is_refused(self):
        with self.assertRaises(SourceError):
            resolve(self.repo, "launcher@0.2.109-mirror.1", "not-a-time")


if __name__ == "__main__":
    unittest.main()
