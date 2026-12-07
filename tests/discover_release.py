"""Pick the newest official launcher release the patcher should build against.

Upstream moved to GitLab and serves its releases from the download mirror
(`https://dl.playhorizon.dev`). Discovery therefore has two sources:

- `https://dl.playhorizon.dev/releases.json`, a GitHub-style list. It carries
  `published_at` and draft/prerelease flags, but no mirror builds (`-mirror.N`).
- `https://playhorizon.dev/releases`, the releases page the mirror publishes. Its
  `<time dateTime="...">` elements carry the exact publish time for every release,
  including stopgap mirror builds.

A release is `launcher@X.Y.Z` or `launcher@X.Y.Z-mirror.N`. The newest one wins,
comparing `(major, minor, patch, mirror)` tuples where a plain release counts as
mirror 0 — a mirror build of the same version is newer, because it shipped later.

The page listing is the only place mirror builds are discoverable, so a page that
cannot be fetched fails the discovery: building an older plain release just because
the listing was unreachable would be silently wrong.

Prints the decision as one JSON line. With GITHUB_ENV set, also writes
`UPSTREAM_TAG`, `UPSTREAM_LAUNCHER_VERSION` and `UPSTREAM_PUBLISHED`.

    python tests/discover_release.py
"""

import json
import os
import re
import sys
import urllib.request

RELEASES_JSON = "https://dl.playhorizon.dev/releases.json"
RELEASES_PAGE = "https://playhorizon.dev/releases"
TAG_RE = re.compile(r"^launcher@(\d+)\.(\d+)\.(\d+)(?:-mirror\.(\d+))?$")
# A release card: its heading reads "Horizon launcher X.Y.Z[-mirror.N]" and the card's
# `<time dateTime="...">` follows within it. The page's Next.js flight data repeats those
# strings without a time element, so only heading-to-time pairs are trusted.
HEADING_RE = re.compile(r"Horizon launcher (\d+\.\d+\.\d+(?:-mirror\.\d+)?)")
XML_TIME_RE = re.compile(r"<time\s[^>]*dateTime=\"([^\"]+)\"")
PAGE_USER_AGENT = "horizon-patcher-release-bot"


class DiscoveryError(Exception):
    """A release listing that cannot be read into a safe decision."""


def fetch(url):
    request = urllib.request.Request(url, headers={"User-Agent": PAGE_USER_AGENT})
    with urllib.request.urlopen(request, timeout=60) as response:
        return response.read()


def parse_version(tag):
    match = TAG_RE.match(tag)
    if not match:
        return None
    numbers = tuple(int(part) for part in match.group(1, 2, 3))
    return numbers + (int(match.group(4) or 0),)


def json_candidates():
    try:
        releases = json.loads(fetch(RELEASES_JSON).decode("utf-8"))
    except Exception as exc:  # noqa: BLE001 - any body that is not this list fails closed
        raise DiscoveryError(f"releases.json is unreadable: {exc}") from None
    found = {}
    for release in releases:
        tag = str(release.get("tag_name") or "")
        numbers = parse_version(tag)
        if numbers is None or release.get("draft") or release.get("prerelease"):
            continue
        published = str(release.get("published_at") or "")
        if not published:
            continue
        found[numbers] = {"tag": tag, "published": published, "source": "releases.json"}
    return found


def page_candidates():
    try:
        page = fetch(RELEASES_PAGE).decode("utf-8", "replace")
    except Exception as exc:  # noqa: BLE001
        raise DiscoveryError(f"the releases page is unreachable: {exc}") from None
    found = {}
    headings = list(HEADING_RE.finditer(page))
    for index, heading in enumerate(headings):
        name = heading.group(1)
        numbers = parse_version(f"launcher@{name}")
        if numbers is None:
            continue
        end = headings[index + 1].start() if index + 1 < len(headings) else len(page)
        window = page[heading.start():end]
        moment = XML_TIME_RE.search(window[:8000])
        if not moment:
            continue
        found.setdefault(numbers, {
            "tag": f"launcher@{name}",
            "published": moment.group(1),
            "source": "releases page",
        })
    if not found:
        raise DiscoveryError("the releases page lists no launcher release")
    return found


def discover():
    # The page first: it is the only mirror-aware source, so it must be reachable.
    candidates = page_candidates()
    for numbers, release in json_candidates().items():
        # releases.json's draft and prerelease knowledge is authoritative there;
        # a page tag that is also a draft there keeps its page entry out too.
        candidates.setdefault(numbers, release)
    if not candidates:
        raise DiscoveryError("No official launcher release was found")
    newest = max(candidates)
    release = candidates[newest]
    tag = release["tag"]
    return {
        "tag": tag,
        "published": release["published"],
        "source": release["source"],
        "version": tag[len("launcher@"):],
    }


def main():
    try:
        decision = discover()
    except DiscoveryError as exc:
        print(f"discover_release: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(decision))
    github_env = os.environ.get("GITHUB_ENV")
    if github_env:
        with open(github_env, "a", encoding="utf-8") as file:
            file.write(f"UPSTREAM_TAG={decision['tag']}\n")
            file.write(f"UPSTREAM_LAUNCHER_VERSION={decision['version']}\n")
            file.write(f"UPSTREAM_PUBLISHED={decision['published']}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
