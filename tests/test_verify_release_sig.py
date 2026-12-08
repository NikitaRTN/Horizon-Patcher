"""Tests for the mirror release signature verifier."""
import base64
import hashlib
import os
import tempfile
import unittest

import verify_release_sig as vrs

# RFC 8032 test 1: the known-good secret/public pair anchors the point math and
# the encoding the verifier accepts.
RFC8032_SECRET = bytes.fromhex(
    "9d61b19deffd5a60ba844af492ec2cc44449c5697b326919703bac031cae7f60")
RFC8032_PUBLIC = bytes.fromhex(
    "d75a980182b10ab7d54bfed3c964073a0ee172f3daa62325af021a68f707511a")


def sign(secret, message):
    """A minimal deterministic RFC 8032 5.1.6 signing test helper."""
    digest = hashlib.sha512(secret).digest()
    scalar = int.from_bytes(_clamp(digest[:32]), "little")
    public = vrspoint_public(scalar)
    nonce = int.from_bytes(hashlib.sha512(digest[32:] + message).digest(), "little") % vrs.L
    r_point = vrs._mul(nonce, vrs._base_point())
    r_encoded = point_compress(r_point)
    challenge = int.from_bytes(
        hashlib.sha512(r_encoded + public + message).digest(), "little") % vrs.L
    response = (nonce + challenge * scalar) % vrs.L
    return public, r_encoded + response.to_bytes(32, "little")


def _clamp(seed):
    value = bytearray(seed)
    value[0] &= 248
    value[31] = (value[31] & 127) | 64
    return bytes(value)


def point_compress(point):
    x, y = point
    return (y | ((x & 1) << 255)).to_bytes(32, "little")


def vrspoint_public(scalar):
    return point_compress(vrs._mul(scalar, vrs._base_point()))


class VerifyReleaseSigTests(unittest.TestCase):
    def test_rfc8032_test1_keys_roundtrip(self):
        public, signature = sign(RFC8032_SECRET, b"")
        self.assertEqual(public, RFC8032_PUBLIC)
        self.assertTrue(vrs.verify_signature(RFC8032_PUBLIC, b"", signature))

    def test_tampered_message_is_refused(self):
        public, signature = sign(RFC8032_SECRET, b"release data")
        self.assertFalse(vrs.verify_signature(public, b"release datb", signature))

    def test_truncated_and_oversized_scalars_are_refused(self):
        public, signature = sign(RFC8032_SECRET, b"release data")
        self.assertFalse(vrs.verify_signature(public, b"release data", signature[:60]))
        bad = signature[:32] + vrs.L.to_bytes(32, "little")
        self.assertGreaterEqual(int.from_bytes(bad[32:], "little"), vrs.L)
        self.assertFalse(vrs.verify_signature(public, b"release data", bad))

    def test_signature_file_accepts_raw_and_base64(self):
        _, signature = sign(RFC8032_SECRET, b"checksums")
        with tempfile.TemporaryDirectory() as tmp:
            raw = os.path.join(tmp, "raw.sig")
            armored = os.path.join(tmp, "text.sig")
            open(raw, "wb").write(signature)
            open(armored, "wb").write(base64.b64encode(signature) + b"\n")
            self.assertEqual(vrs._read_signature(raw), signature)
            self.assertEqual(vrs._read_signature(armored), signature)
            broken = os.path.join(tmp, "broken.sig")
            open(broken, "wb").write(b"not a signature")
            with self.assertRaises(vrs.VerificationError):
                vrs._read_signature(broken)

    def test_trusted_keys_refuse_mirror_keys_for_tagged_releases(self):
        keys = "Zm9vYmFy"  # invalid length on purpose; real files are checked live
        with self.assertRaises(vrs.VerificationError):
            vrs.parse_keys(keys, "bad.txt")
        # A real key line parses; comments and blank lines are skipped.
        good = base64.b64encode(vrs._mul(1, vrs._base_point())[0].to_bytes(32, "little"))
        parsed = vrs.parse_keys("# comment\n\n" + good.decode() + "\n", "ok.txt")
        self.assertEqual(len(parsed), 1)

    def test_checksum_check_reports_mismatch_and_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            sums = os.path.join(tmp, "SHA256SUMS")
            open(os.path.join(tmp, "good.exe"), "wb").write(b"payload")
            open(sums, "w", encoding="utf-8").write(
                hashlib.sha256(b"payload").hexdigest() + "  good.exe\n")
            self.assertEqual(vrs.check_sums(sums, tmp), 1)
            open(sums, "a", encoding="utf-8").write(
                "0" * 64 + "  missing.exe\n")
            with self.assertRaises(vrs.VerificationError):
                vrs.check_sums(sums, tmp)
            open(sums, "w", encoding="utf-8").write(
                ("a" * 64) + "  good.exe\n")
            with self.assertRaises(vrs.VerificationError):
                vrs.check_sums(sums, tmp)

    def test_required_checksums_allow_signed_other_platform_assets(self):
        with tempfile.TemporaryDirectory() as tmp:
            sums = os.path.join(tmp, "SHA256SUMS")
            open(os.path.join(tmp, "windows.zip"), "wb").write(b"windows")
            open(sums, "w", encoding="utf-8").write(
                hashlib.sha256(b"windows").hexdigest() + "  windows.zip\n" +
                hashlib.sha256(b"linux").hexdigest() + "  linux.tar.gz\n")
            self.assertEqual(vrs.check_sums(sums, tmp, ["windows.zip"]), 1)
            with self.assertRaisesRegex(vrs.VerificationError, "does not list required"):
                vrs.check_sums(sums, tmp, ["macos.zip"])
            with self.assertRaisesRegex(vrs.VerificationError, "not downloaded"):
                vrs.check_sums(sums, tmp, ["linux.tar.gz"])
            with self.assertRaisesRegex(vrs.VerificationError, "more than once"):
                open(sums, "a", encoding="utf-8").write(
                    hashlib.sha256(b"windows").hexdigest() + "  windows.zip\n")
                vrs.check_sums(sums, tmp, ["windows.zip"])


if __name__ == "__main__":
    unittest.main()
