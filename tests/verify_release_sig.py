"""Verify a release's signed checksum list from the download mirror.

Upstream serves releases from `https://dl.playhorizon.dev` as
`SHA256SUMS` + `SHA256SUMS.sig`, with the signature over
`b"horizon release <tag>\\n" + SHA256SUMS` (`crates/horizon-release-sign`,
`message()`), the same message the launcher's own update checks cover.

Trust follows the launcher's own rules:

- `crates/horizon-release-sign/release-keys.txt` — release keys: they may sign
  every release.
- `launcher/release-mirror/mirror-launcher-keys.txt` — mirror keys: they may
  sign only a stopgap mirror release (`launcher@X.Y.Z-mirror.N`), never a
  tagged one.

The Rust verifier would refuse a mirror key, so this helper mirrors the rules
in dependency-free Python: an Ed25519 verification per RFC 8032, affine
coordinates, rejecting a forged or truncated signature and a checksum list
that does not describe the downloaded files.

    python tests/verify_release_sig.py --tag launcher@0.2.109-mirror.4 \
        --sums release-assets/SHA256SUMS --sig release-assets/SHA256SUMS.sig \
        --repo upstream --check release-assets
"""

import argparse
import base64
import hashlib
import os
import re
import sys
from pathlib import Path

Q = 2 ** 255 - 19
L = 2 ** 252 + 27742317777372353535851937790883648493
# -121665/121666 mod q, the curve's d, and sqrt(-1) mod q for point recovery.
D = (-121665 * pow(121666, Q - 2, Q)) % Q
I = pow(2, (Q - 1) // 4, Q)
IDENTITY = (0, 1)


class VerificationError(Exception):
    """A signature or checksum list that does not hold."""


def _order():
    return Q  # prime field order


def _inv(x):
    return pow(x, Q - 2, Q)


def _y_recover_x(y):
    xx = (y * y - 1) * _inv(D * y * y + 1) % Q
    x = pow(xx, (Q + 3) // 8, Q)
    if (x * x - xx) % Q != 0:
        x = x * I % Q
    if (x * x - xx) % Q != 0:
        raise ValueError("not a curve point")
    return x if x % 2 == 0 else Q - x


def _is_on_curve(point):
    x, y = point
    return (-x * x + y * y - 1 - D * x * x * y * y) % Q == 0


def _add(point, other):
    x1, y1 = point
    x2, y2 = other
    x = (x1 * y2 + x2 * y1) * _inv(1 + D * x1 * x2 * y1 * y2) % Q
    y = (y1 * y2 + x1 * x2) * _inv(1 - D * x1 * x2 * y1 * y2) % Q
    return (x, y)


def _mul(scalar, point):
    result = IDENTITY
    while scalar:
        if scalar & 1:
            result = _add(result, point)
        point = _add(point, point)
        scalar >>= 1
    return result


def _decode_point(raw):
    if len(raw) != 32:
        raise ValueError("not a compressed point")
    y = int.from_bytes(raw, "little") & ((1 << 255) - 1)
    x = _y_recover_x(y)
    if x & 1 != raw[31] >> 7:
        x = Q - x
    point = (x, y)
    if not _is_on_curve(point):
        raise ValueError("not a curve point")
    return point


def _base_point():
    y = 4 * _inv(5) % Q
    return (_y_recover_x(y), y)


def verify_signature(public, message, signature):
    """RFC 8032 5.1.7: `True` only for a well-formed signature over `message`."""
    if len(signature) != 64 or len(public) != 32:
        return False
    try:
        r_point = _decode_point(signature[:32])
        a_point = _decode_point(public)
    except ValueError:
        return False
    scalar = int.from_bytes(signature[32:], "little")
    if scalar >= L:
        return False
    digest = hashlib.sha512(signature[:32] + public + message).digest()
    challenge = int.from_bytes(digest, "little") % L
    left = _mul(scalar, _base_point())
    right = _add(r_point, _mul(challenge, a_point))
    return left == right


def parse_keys(text, source):
    """The base64 Ed25519 public keys in a keys file, `#` comments skipped."""
    keys = []
    for line in text.splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            key = base64.b64decode(line, validate=True)
        except Exception as exc:
            raise VerificationError(f"{source}: {line[:24]!r}: not base64 ({exc})") from None
        if len(key) != 32:
            raise VerificationError(f"{source}: {line[:24]!r}: not a 32-byte Ed25519 public key")
        keys.append(key)
    return keys


def trusted_keys(repo, tag):
    """The keys that may sign `tag`, read from the patched upstream tree."""
    repo = Path(repo)
    release = repo / "crates" / "horizon-release-sign" / "release-keys.txt"
    try:
        keys = parse_keys(release.read_text(encoding="utf-8"), release.name)
    except OSError as exc:
        raise VerificationError(f"cannot read the release keys: {exc}") from None
    if not keys:
        raise VerificationError(f"{release.name} lists no release key")
    if re.search(r"-mirror\.\d+$", tag):
        mirror = repo / "launcher" / "release-mirror" / "mirror-launcher-keys.txt"
        try:
            keys.extend(parse_keys(mirror.read_text(encoding="utf-8"), mirror.name))
        except OSError as exc:
            raise VerificationError(f"cannot read the mirror keys: {exc}") from None
    return keys


def check_sums(sums_path, directory, required_names=None):
    """Verify selected downloaded assets against the complete signed manifest.

    When required_names is omitted, retain the strict legacy behavior and check
    every manifest row. Release workflows should pass the exact assets they use:
    mirrors sign assets for several platforms, but a Windows job need not download
    unrelated platform archives just to validate its own artifacts.
    """
    sums_path = Path(sums_path)
    directory = Path(directory)
    entries = {}
    for line in sums_path.read_text(encoding="utf-8", errors="strict").splitlines():
        if not line.strip():
            continue
        parts = line.split(None, 1)
        if len(parts) != 2 or not re.fullmatch(r"[0-9a-f]{64}", parts[0]):
            raise VerificationError(f"SHA256SUMS has a malformed line: {line[:60]!r}")
        expected, name = parts[0], parts[1].strip()
        if not name:
            raise VerificationError(f"SHA256SUMS has an empty filename: {line[:60]!r}")
        if name in entries:
            raise VerificationError(f"SHA256SUMS lists {name} more than once")
        entries[name] = expected
    if not entries:
        raise VerificationError("SHA256SUMS lists nothing to check")

    names = list(entries) if required_names is None else list(required_names)
    if not names:
        raise VerificationError("No required assets were specified for checksum verification")
    if len(set(names)) != len(names):
        raise VerificationError("The required asset list contains duplicates")
    checked = 0
    for name in names:
        if name not in entries:
            raise VerificationError(f"SHA256SUMS does not list required asset {name}")
        path = directory / name
        if not path.is_file():
            raise VerificationError(f"Required asset {name} was not downloaded")
        digest = hashlib.sha256(path.read_bytes()).hexdigest()
        if digest != entries[name]:
            raise VerificationError(f"{name} does not match its SHA256SUMS line")
        checked += 1
    return checked


def _read_signature(path):
    """A detached signature file: base64 text of the 64 raw bytes, or raw bytes."""
    raw = Path(path).read_bytes().strip()
    if len(raw) == 64:
        return raw
    try:
        decoded = base64.b64decode(raw, validate=True)
    except Exception as exc:
        raise VerificationError(f"{path}: not a 64-byte signature nor base64 ({exc})") from None
    if len(decoded) != 64:
        raise VerificationError(f"{path}: decoded signature is {len(decoded)} bytes, not 64")
    return decoded


def verify(tag, sums_path, sig_path, repo, check_dir=None, required_names=None):
    sums = Path(sums_path).read_bytes()
    signature = _read_signature(sig_path)
    keys = trusted_keys(repo, tag)
    message = b"horizon release " + tag.encode() + b"\n" + sums
    if not any(verify_signature(key, message, signature) for key in keys):
        raise VerificationError(
            f"No trusted key ({len(keys)} known) signed {tag}'s checksum list"
        )
    checked = check_sums(sums_path, check_dir, required_names) if check_dir else 0
    return len(keys), checked


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--tag", required=True)
    parser.add_argument("--sums", required=True)
    parser.add_argument("--sig", required=True)
    parser.add_argument("--repo", required=True)
    parser.add_argument("--check")
    parser.add_argument("--require", action="append", default=[],
                        help="asset filename that must be checksum-verified (repeatable)")
    args = parser.parse_args()
    try:
        keys, checked = verify(args.tag, args.sums, args.sig, args.repo,
                               args.check, args.require if args.check else None)
    except VerificationError as exc:
        print(f"verify_release_sig: {exc}", file=sys.stderr)
        return 1
    print(f"verified {args.tag}: signature ok, {checked} checksums ok")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
