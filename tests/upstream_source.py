"""Resolve the upstream source commit a Horizon launcher release was built from.

Upstream moved to GitLab (https://gitlab.com/horizon-rust/horizon) and its releases are served
from the download mirror (https://dl.playhorizon.dev, e.g. tag `launcher@0.2.109-mirror.4`).

- A tagged release (`launcher@X.Y.Z`) is the upstream tag itself.
- A mirror release (`launcher@X.Y.Z-mirror.N`) has no upstream tag: Horizon builds it from a
  merge of its mirror source stack (`mirror/NN-*` branches) into main. CI recreates that merge
  the same way: the newest mirror branch tip merged into the newest main commit committed no
  later than the release's published_at. A merge conflict fails closed for manual review.

Prints the decision as one JSON line. With GITHUB_OUTPUT set, also writes `commit=`.

    python tests/upstream_source.py resolve --repo upstream --tag launcher@0.2.109-mirror.4 \
        --published 2026-12-06T12:00:36Z [--mirror-tip <sha>] [--main-tip <sha>]
"""

import datetime
import json
import os
import re
import subprocess
import sys

TAG_RE = re.compile(r"^launcher@[0-9]+\.[0-9]+\.[0-9]+$")
MIRROR_RE = re.compile(r"^launcher@[0-9]+\.[0-9]+\.[0-9]+-mirror\.[0-9]+$")
MIRROR_BRANCH_RE = re.compile(r"^refs/remotes/origin/mirror/(\d{2})-")
BOT_NAME = os.environ.get("PATCHER_BOT_NAME", "Horizon Patcher release bot")
BOT_EMAIL = os.environ.get("PATCHER_BOT_EMAIL", "horizon-patcher-bot@users.noreply.github.com")


class SourceError(Exception):
    """A release source that cannot be resolved safely."""


def git(repo, *args, check=True, env_extra=None):
    env = None
    if env_extra:
        env = dict(os.environ, **env_extra)
    run = subprocess.run(["git", "-C", str(repo), *map(str, args)],
                         capture_output=True, text=True, env=env)
    if check and run.returncode != 0:
        raise SourceError(
            f"git {' '.join(map(str, args[:4]))} failed: "
            f"{(run.stderr or run.stdout).strip()[:400]}"
        )
    return run


def publish(out):
    print(json.dumps(out))
    github_output = os.environ.get("GITHUB_OUTPUT")
    if github_output:
        with open(github_output, "a", encoding="utf-8") as file:
            file.write(f"commit={out['commit']}\nupstream_kind={out['kind']}\n")
    github_env = os.environ.get("GITHUB_ENV")
    if github_env:
        with open(github_env, "a", encoding="utf-8") as file:
            file.write(f"UPSTREAM_COMMIT={out['commit']}\n")


def classify(tag):
    if MIRROR_RE.match(tag):
        return "mirror"
    if TAG_RE.match(tag):
        return "tag"
    raise SourceError(
        f"{tag!r} is neither a tagged release (launcher@X.Y.Z) "
        f"nor a mirror one (launcher@X.Y.Z-mirror.N)"
    )


def _checked_age(value):
    """The published time a mirror build follows, parsed strictly.

    Returns the time normalized to whole seconds in RFC 3339 `Z` form, so git's
    `--before` and the merge's fixed dates agree with the page's `dateTime`.
    """
    try:
        moment = datetime.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise SourceError(f"--published is not an RFC 3339 time: {exc}") from None
    if moment.tzinfo is None:
        raise SourceError("--published needs a UTC offset")
    return moment.astimezone(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_tag(repo, tag):
    found = git(repo, "rev-parse", "-q", "--verify", f"refs/tags/{tag}", check=False)
    if found.returncode != 0:
        git(repo, "fetch", "--force", "origin", f"refs/tags/{tag}:refs/tags/{tag}")
        found = git(repo, "rev-parse", "-q", "--verify", f"refs/tags/{tag}", check=False)
        if found.returncode != 0:
            raise SourceError(f"Upstream has no tag {tag}")
    return {"tag": tag, "kind": "tag", "commit": found.stdout.strip()}


def mirror_branches(repo):
    listed = git(repo, "for-each-ref", "refs/remotes/origin/mirror/*",
                 "--format=%(refname) %(committerdate:unix)")
    branches = [(int(m.group(1)), name) for name in listed.stdout.split()
                if (m := MIRROR_BRANCH_RE.match(name))]
    if not branches:
        raise SourceError("Upstream has no mirror/* branches to rebuild a mirror release from")
    return sorted(branches)


def mirror_tip_for(repo, published):
    """The newest commit on any mirror/* branch committed no later than `published`.

    The branch tips keep advancing after a mirror build (the nightly mirrors share the
    branches), so the tip at build time is the newest commit of the line no later than the
    release's published time.
    """
    best = None
    for _, name in mirror_branches(repo):
        found = git(repo, "rev-list", "-1", "--before", f"<{published}", name).stdout.strip()
        if not found:
            continue
        moment = int(git(repo, "show", "-s", "--format=%ct", found).stdout)
        if best is None or moment > best[0]:
            best = (moment, found)
    if best is None:
        raise SourceError(f"mirror/* branches have no commit committed before {published}")
    return best[1]


def resolve_mirror(repo, tag, published, mirror_tip=None, main_tip=None, expected_base=None):
    if not published:
        raise SourceError("--published is required to rebuild a mirror release's source")
    checked_published = _checked_age(published)
    if expected_base:
        # Pull requests validate the exact upstream tree against which their patch
        # was rebased. Do not substitute a later release whose source has not been
        # reviewed with this patch. Still validate the pinned commit and its keys.
        expected_base = git(repo, "rev-parse", "--verify", f"{expected_base}^{{commit}}").stdout.strip()
        if not _tree_has_release_keys(repo, expected_base):
            raise SourceError("The pinned source base is missing required upstream release keys")
        published_epoch = int(datetime.datetime.fromisoformat(
            checked_published.replace("Z", "+00:00")).timestamp())
        commit_epoch = int(git(repo, "show", "-s", "--format=%ct", expected_base).stdout)
        if commit_epoch > published_epoch:
            raise SourceError("The pinned source base postdates the mirror release")
        return {
            "tag": tag,
            "kind": "mirror-pinned",
            "commit": expected_base,
            "mirror_tip": None,
            "main_tip": None,
        }
    if mirror_tip is None:
        mirror_tip = mirror_tip_for(repo, published)
    mirror_tip = git(repo, "rev-parse", "--verify", f"{mirror_tip}^{{commit}}").stdout.strip()
    if main_tip is None:
        rev = git(repo, "rev-list", "-1", "--before", f"<{published}", "origin/main").stdout.strip()
        if not rev:
            raise SourceError(f"main has no commit committed before {published}")
        main_tip = rev
    main_tip = git(repo, "rev-parse", "--verify", f"{main_tip}^{{commit}}").stdout.strip()

    date_env = {"GIT_AUTHOR_DATE": published, "GIT_COMMITTER_DATE": published}
    if git(repo, "checkout", "--quiet", "--detach", mirror_tip, check=False).returncode != 0:
        git(repo, "fetch", "--force", "origin", f"{mirror_tip}:refs/temp/mirror-tip")
        git(repo, "checkout", "--quiet", "--detach", "refs/temp/mirror-tip")
    merge = git(repo, "merge", "--no-ff", "--no-commit", main_tip, check=False)
    conflicts = git(repo, "diff", "--name-only", "--diff-filter=U").stdout
    if merge.returncode != 0 or conflicts.strip():
        git(repo, "merge", "--abort", check=False)
        git(repo, "checkout", "--quiet", "--force", "--detach", "HEAD@{1}", check=False)
        raise SourceError(
            "The mirror source stack no longer merges into main without conflicts: "
            "manual review required"
        )
    git(repo,
        "-c", f"user.name={BOT_NAME}",
        "-c", f"user.email={BOT_EMAIL}",
        "-c", "commit.gpgsign=false",
        "commit", "--quiet", "--no-verify",
        "-m", f"Merge the mirror source stack into main for {tag}",
        env_extra=date_env)
    commit = git(repo, "rev-parse", "HEAD").stdout.strip()
    for required in ("crates/horizon-release-sign/release-keys.txt",
                     "launcher/release-mirror/mirror-launcher-keys.txt"):
        if git(repo, "cat-file", "-e", f"{commit}:{required}", check=False).returncode != 0:
            raise SourceError(f"The rebuilt mirror source lacks {required}: upstream mismatch")
    return {
        "tag": tag,
        "kind": "mirror",
        "commit": commit,
        "mirror_tip": mirror_tip,
        "main_tip": main_tip,
    }


def _tree_has_release_keys(repo, commit):
    for required in ("crates/horizon-release-sign/release-keys.txt",
                     "launcher/release-mirror/mirror-launcher-keys.txt"):
        if git(repo, "cat-file", "-e", f"{commit}:{required}", check=False).returncode != 0:
            return False
    return True


def resolve(repo, tag, published=None, mirror_tip=None, main_tip=None, expected_base=None):
    kind = classify(tag)
    if kind == "tag":
        result = resolve_tag(repo, tag)
        if expected_base and result["commit"] != git(repo, "rev-parse", "--verify", f"{expected_base}^{{commit}}").stdout.strip():
            raise SourceError("The pinned patch base differs from the upstream release tag")
        return result
    return resolve_mirror(repo, tag, published, mirror_tip, main_tip, expected_base)


def main():
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    # An optional leading `resolve` keeps the CLI readable; it carries no meaning.
    parser.add_argument("verb", nargs="?", help=argparse.SUPPRESS)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--published")
    parser.add_argument("--mirror-tip", dest="mirror_tip")
    parser.add_argument("--main-tip", dest="main_tip")
    parser.add_argument("--expected-base", dest="expected_base")
    args = parser.parse_args()
    if args.verb not in (None, "resolve"):
        parser.error(f"unknown command {args.verb!r}")
    try:
        publish(resolve(args.repo, args.tag, args.published, args.mirror_tip, args.main_tip,
                        args.expected_base))
    except SourceError as exc:
        print(f"upstream_source: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
