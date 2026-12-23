"""Login sessions: one per sign-in, held by its rotating refresh token (ADR 0020).

A login session is not a focus session; it is always called a login session.
"""

import hashlib
import re
import secrets
from dataclasses import dataclass, field

# `secrets.token_urlsafe(32)` gives 43 URL-safe characters without a dot.
_PART_BYTES = 32
_PART = r"[A-Za-z0-9_-]{43}"
_REFRESH_TOKEN_RE = re.compile(rf"({_PART})\.({_PART})")


class InvalidRefreshTokenError(Exception):
    """The refresh token is malformed, unknown, expired, reused, or its
    account is deleted."""


class SessionStoreUnavailableError(Exception):
    """The login session and authorization code store cannot be used."""


def _sha256(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


@dataclass(frozen=True)
class RefreshToken:
    """`{family}.{secret}`: an opaque string to the client.

    The family names the login session and stays for its life; each refresh
    replaces the secret. Only the digest of the whole token is stored, and
    the session ID is the digest of the family, which the access token
    carries without the family itself.
    """

    family: str = field(repr=False)
    secret: str = field(repr=False)

    @classmethod
    def issue(cls) -> RefreshToken:
        return cls(
            family=secrets.token_urlsafe(_PART_BYTES),
            secret=secrets.token_urlsafe(_PART_BYTES),
        )

    @classmethod
    def parse(cls, value: str) -> RefreshToken:
        matched = _REFRESH_TOKEN_RE.fullmatch(value)
        if matched is None:
            raise InvalidRefreshTokenError
        return cls(family=matched[1], secret=matched[2])

    @property
    def value(self) -> str:
        return f"{self.family}.{self.secret}"

    @property
    def session_id(self) -> str:
        return _sha256(self.family)

    @property
    def digest(self) -> str:
        return _sha256(self.value)

    def rotated(self) -> RefreshToken:
        """The next token of the same login session."""
        return RefreshToken(
            family=self.family, secret=secrets.token_urlsafe(_PART_BYTES)
        )
