# SPDX-FileCopyrightText: 2025 Andrew Grimberg
# SPDX-License-Identifier: Apache-2.0

"""Password hashing using argon2 with OWASP parameters."""

import asyncio
from collections.abc import Callable

# aislop-ignore-next-line ai-slop/hallucinated-import -- provided by argon2-cffi
from argon2._password_hasher import PasswordHasher

# aislop-ignore-next-line ai-slop/hallucinated-import -- provided by argon2-cffi
from argon2.exceptions import InvalidHash, VerificationError, VerifyMismatchError

# aislop-ignore-next-line ai-slop/hallucinated-import -- provided by argon2-cffi
from argon2.low_level import Type

from captive_portal.security.admin_credential_limits import CredentialWorkers

# OWASP recommended parameters for argon2id
# m=65536 (64 MiB memory), t=3 iterations, p=4 parallelism
_ph = PasswordHasher(
    time_cost=3,
    memory_cost=65536,
    parallelism=4,
    hash_len=32,
    salt_len=16,
    type=Type.ID,  # argon2id
)


def hash_password(password: str) -> str:
    """
    Hash a password using argon2id with OWASP parameters.

    Args:
        password: Plain text password to hash

    Returns:
        PHC string format hash starting with $argon2id$

    Raises:
        ValueError: If password hashing fails
    """
    try:
        hashed: str = _ph.hash(password)
        return hashed
    except Exception as e:
        raise ValueError(f"Password hashing failed: {e}") from e


def verify_password(password: str, password_hash: str) -> bool:
    """
    Verify a password against its hash using constant-time comparison.

    Args:
        password: Plain text password to verify
        password_hash: PHC format hash string

    Returns:
        True if password matches hash, False otherwise

    Raises:
        ValueError: If hash format is invalid
    """
    try:
        _ph.verify(password_hash, password)
        return True
    except (VerifyMismatchError, VerificationError):
        return False
    except (InvalidHash, Exception) as e:
        raise ValueError(f"Invalid password hash format: {e}") from e


async def hash_admin_password(workers: CredentialWorkers, password: str) -> str:
    """Hash a new administrative password under bounded worker admission."""
    return await workers.run(lambda: hash_password(password))


async def verify_admin_password(
    workers: CredentialWorkers,
    password: str,
    password_hash: str,
    *,
    on_complete: Callable[[asyncio.Task[bool] | None], None] | None = None,
) -> bool:
    """Verify an exact administrative password under bounded worker admission."""
    return await workers.run(
        lambda: verify_password(password, password_hash), on_complete=on_complete
    )
