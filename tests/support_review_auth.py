"""Explicit synthetic staging adapter for the existing VerifiedIdentity contract."""

from secrets import token_urlsafe

from app.services.review import VerifiedIdentity


class SyntheticReviewCredentials:
    """Process-local bearer credentials accepted only by the synthetic fixture."""

    def __init__(self, clock):
        self.clock = clock
        self.issued = {}

    def issue(self, subject, *, lifetime=60):
        token = token_urlsafe(32)
        self.issued[token] = (self.clock() + lifetime, VerifiedIdentity("test-issuer", subject, True))
        return token

    def authenticate(self, authorization):
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer":
            return None
        credential = self.issued.get(token)
        if credential is None or self.clock() >= credential[0]:
            return None
        return credential[1]
