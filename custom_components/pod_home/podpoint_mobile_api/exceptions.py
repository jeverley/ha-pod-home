"""Exceptions for the podpoint-mobile-api client."""

from __future__ import annotations

from dataclasses import dataclass


class PodPointMobileError(Exception):
    """Base class for every error this client raises."""


class PodPointMobileAuthError(PodPointMobileError):
    """Firebase or mobile-api rejected the account's credentials."""


@dataclass(frozen=True)
class PodPointMobileMfaFactor:
    """A second factor enrolled on the account."""

    enrollment_id: str
    # Firebase's masked phone number, such as "+*******1234". None for a non-SMS factor.
    phone_hint: str | None
    display_name: str | None


class PodPointMobileMfaRequiredError(PodPointMobileAuthError):
    """Firebase accepted the password and needs a second factor to finish signing in."""

    def __init__(self, pending_credential: str, factors: list[PodPointMobileMfaFactor]) -> None:
        self.pending_credential = pending_credential
        self.factors = factors
        super().__init__(f"Firebase sign-in needs a second factor ({len(factors)} enrolled)")


class PodPointMobileConnectionError(PodPointMobileError):
    """No response, a timeout, or an availability failure.

    An availability failure is a 429, 502, 503 or 504 from Pod Point or Firebase.
    """


class PodPointMobileApiError(PodPointMobileError):
    """An HTTP error response from a Pod Point API.

    Carries the HTTP status and the response body, parsed if it was JSON.
    """

    def __init__(self, status: int, body: object) -> None:
        self.status = status
        self.body = body
        super().__init__(f"mobile-api error {status}: {body!r}")
