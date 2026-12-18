# SPDX-FileCopyrightText: 2026 Andrew Grimberg <tykeal@bardicgrove.org>
# SPDX-License-Identifier: Apache-2.0
"""Test exact password semantics and fail-closed corpus loading."""

import hashlib
from pathlib import Path

import pytest

from captive_portal.security import password_policy
from captive_portal.security.password_policy import (
    PasswordPolicyUnavailable,
    load_blocklist,
    password_allowed,
)


@pytest.mark.parametrize(
    ("text", "accepted"),
    [
        ("sage river moon", True),
        ("sage river moo", False),
        ("🦉" * 128, True),
        ("🦉" * 129, False),
        ("  Héllo woodland snow  ", True),
        ("a passphrase with captain-comet inside it", True),
        ("long password\rhere", False),
        ("long password\nhere", False),
        ("long password\x00here", False),
        ("long password\ud800here", False),
        (" ＣＡＰＴＡＩＮ-ＣＯＭＥＴ-１１ ", False),
        ("captain-comet-11@example.test", False),
        ("Home Assistant Captive Portal", False),
        ("123456789012345", False),
    ],
)
def test_new_password_policy(text: str, accepted: bool) -> None:
    """Apply Unicode and whole-value rules without stripping passphrases."""
    assert (
        password_allowed(text, username="captain-comet-11", email="captain-comet-11@example.test")
        is accepted
    )


def test_corpus_missing_or_corrupt_fails_closed(tmp_path: Path) -> None:
    """Unavailable and corrupt corpus files are not treated as an empty blocklist."""
    corpus = tmp_path / "corpus.bin"
    expected = hashlib.sha256(b"\x00" * 2_000_000).hexdigest()
    with pytest.raises(OSError):
        load_blocklist(corpus, expected)
    corpus.write_bytes(b"\x01" * 2_000_000)
    with pytest.raises(ValueError):
        load_blocklist(corpus, expected)


def test_missing_packaged_policy_rejects_new_password(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The public checker fails closed if the verified corpus disappears."""
    monkeypatch.setattr(password_policy, "files", lambda _package: tmp_path)
    password_policy._blocklist.cache_clear()
    try:
        with pytest.raises(PasswordPolicyUnavailable, match="Password policy unavailable"):
            password_allowed("sage river moon", username="staff", email="staff@example.test")
    finally:
        password_policy._blocklist.cache_clear()
