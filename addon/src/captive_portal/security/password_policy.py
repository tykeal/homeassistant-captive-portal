# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Policy boundary for new administrative passwords."""

import re
import unicodedata
from bisect import bisect_left
from functools import lru_cache
from hashlib import sha1, sha256
from importlib.resources import files
from importlib.resources.abc import Traversable
from pathlib import Path

_RECORD_SIZE = 20
_COUNT = 100_000
_SHA256 = "e14325238cff4031309ead5189318e3ee3c4065d8b292366dc0ad5faeb4a7fd7"
_EXPECTED = ("home assistant", "captive portal", "home assistant captive portal", "password")
_SUFFIX = re.compile(r"(?:1234?|202[0-9])$")


class PasswordPolicyUnavailable(Exception):
    """The verified offline policy resource could not be loaded."""


def load_blocklist(path: Path | Traversable, checksum: str) -> bytes:
    """Load a pinned corpus, raising on unavailable or invalid data."""
    with path.open("rb") as stream:
        records = stream.read(_COUNT * _RECORD_SIZE + 1)
    if len(records) != _COUNT * _RECORD_SIZE or sha256(records).hexdigest() != checksum:
        raise ValueError("Invalid password blocklist")
    return records


@lru_cache(maxsize=1)
def _blocklist() -> bytes:
    """Return the packaged corpus after validating its size and checksum."""
    try:
        resource = files(__package__).joinpath("data", "pwned-passwords-top-100k.bin")
        return load_blocklist(resource, _SHA256)
    except (OSError, ValueError):
        raise PasswordPolicyUnavailable("Password policy unavailable") from None


def _in_blocklist(records: bytes, digest: bytes) -> bool:
    """Find a digest in the fixed-width sorted records without expanding the corpus."""

    def record(index: int) -> bytes:
        """Return the digest for a record index."""
        offset = index * _RECORD_SIZE
        return records[offset : offset + _RECORD_SIZE]

    match = bisect_left(range(_COUNT), digest, key=record)
    return match < _COUNT and record(match) == digest


def _canonical(text: str) -> str:
    """Canonicalize text only for whole-value blocklist comparisons."""
    return unicodedata.normalize("NFKC", text).casefold().strip()


def _compact(text: str) -> str:
    """Remove only common visual separators for expected-value matching."""
    return "".join(char for char in text if char not in " ._-!")


def _contextual_match(canonical: str, username: str, email: str) -> bool:
    """Reject predictable full account and application identifiers and basic variants."""
    expected = (*_EXPECTED, username, email, email.partition("@")[0])
    compact = _compact(canonical)
    keys = {_compact(_canonical(value)) for value in expected if value}
    return compact in keys or _SUFFIX.sub("", compact) in keys


def password_allowed(candidate: str, *, username: str, email: str) -> bool:
    """Check a new candidate using account context without changing the value."""
    if not 15 <= len(candidate) <= 128 or any(char in candidate for char in "\r\n\0"):
        return False
    try:
        raw = candidate.encode("utf-8")
    except UnicodeEncodeError:
        return False
    canonical = _canonical(candidate)
    if len(raw) > 512 or _contextual_match(canonical, username, email):
        return False
    records = _blocklist()
    return not any(
        _in_blocklist(records, sha1(value, usedforsecurity=False).digest())
        for value in (raw, canonical.encode("utf-8"))
    )
