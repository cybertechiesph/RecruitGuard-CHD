"""Storing the six-digit codes we email (applicant verification, staff sign-in, My Applications).

A code is never stored as itself. We store an Argon2id hash of the code mixed with a server
secret, so a copy of the database alone is not enough to try all million codes offline.
A code lives a few minutes and is checked a handful of times, so these settings are lighter
than the password ones (OWASP's minimum for Argon2id: 19 MiB, 2 passes, 1 lane).
"""

from argon2 import PasswordHasher
from argon2.exceptions import InvalidHashError, VerificationError

_hasher = PasswordHasher(time_cost=2, memory_cost=19456, parallelism=1)


def hash_code(material):
    """Argon2id hash of `material` (the code plus its context and the server secret)."""
    return _hasher.hash(material)


def code_matches(stored_hash, material):
    """True when `material` produces `stored_hash`. An empty or non-Argon2 value never matches
    (codes issued before the switch to Argon2 simply have to be requested again)."""
    if not stored_hash or not stored_hash.startswith("$argon2"):
        return False
    try:
        return _hasher.verify(stored_hash, material)
    except (VerificationError, InvalidHashError):
        return False
