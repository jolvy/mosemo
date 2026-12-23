import hashlib
import secrets
from dataclasses import dataclass
from uuid import UUID


def authorization_code_digest(authorization_code: str) -> str:
    return hashlib.sha256(authorization_code.encode()).hexdigest()


@dataclass(frozen=True, kw_only=True)
class NativeAuthCode:
    """One-time authorization code that the macOS app exchanges for tokens.

    Only its digest is stored; the store's expiry bounds its lifetime.
    """

    code_digest: str
    account_id: UUID
    code_challenge: str

    @classmethod
    def issue(
        cls, *, account_id: UUID, code_challenge: str
    ) -> tuple[NativeAuthCode, str]:
        authorization_code = secrets.token_urlsafe(32)
        code = cls(
            code_digest=authorization_code_digest(authorization_code),
            account_id=account_id,
            code_challenge=code_challenge,
        )
        return code, authorization_code

    def matches(self, code_challenge: str) -> bool:
        return secrets.compare_digest(self.code_challenge, code_challenge)
