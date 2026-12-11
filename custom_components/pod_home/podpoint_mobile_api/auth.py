"""Firebase Identity Toolkit auth for Pod Point's mobile-api."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urljoin, urlsplit

import aiohttp

from .const import (
    FIREBASE_API_KEY,
    FIREBASE_EMAIL_LINK_SIGN_IN_URL,
    FIREBASE_MFA_FINALIZE_URL,
    FIREBASE_MFA_START_URL,
    FIREBASE_REFRESH_URL,
    FIREBASE_SIGN_IN_URL,
    MOBILE_API_APP_NAME,
    MOBILE_API_BASE_URL,
    REQUEST_TIMEOUT_SECONDS,
    TOKEN_REFRESH_MARGIN,
)
from .exceptions import (
    PodPointMobileApiError,
    PodPointMobileAuthError,
    PodPointMobileConnectionError,
    PodPointMobileMfaFactor,
    PodPointMobileMfaRequiredError,
)


class PodPointMobileAuth:
    """Holds a Firebase session for one Pod Point account and keeps the id token fresh."""

    def __init__(
        self,
        session: aiohttp.ClientSession,
        email: str,
        password: str | None,
        api_key: str = FIREBASE_API_KEY,
        on_token_change: Callable[[dict[str, Any]], None] | None = None,
    ) -> None:
        self._session = session
        self._email = email
        self._password = password
        self._api_key = api_key
        # Called (sync) with the freshly-exported tokens after a sign-in or refresh changes
        # them, so a caller can persist them. Not called from import_tokens().
        self._on_token_change = on_token_change

        self._id_token: str | None = None
        self._refresh_token: str | None = None
        self._expires_at: datetime | None = None
        # Guards against concurrent callers racing to refresh/sign in at once.
        self._token_lock = asyncio.Lock()

    def export_tokens(self) -> dict[str, Any] | None:
        """Return the current tokens as a JSON-serializable dict.

        Returns None if nothing has been obtained yet.
        """
        if self._refresh_token is None or self._expires_at is None:
            return None
        return {
            "id_token": self._id_token,
            "refresh_token": self._refresh_token,
            "expires_at": self._expires_at.isoformat(),
        }

    def import_tokens(self, data: dict[str, Any] | None) -> None:
        """Restore previously exported tokens.

        Call once, right after construction and before the first async_get_id_token(). That call
        then refreshes the saved token without signing in with the password. Malformed or partial
        data is ignored.
        """
        if not isinstance(data, dict):
            return
        refresh_token = data.get("refresh_token")
        if not refresh_token:
            return
        self._refresh_token = refresh_token
        self._id_token = data.get("id_token")
        expires_at = data.get("expires_at")
        try:
            parsed = datetime.fromisoformat(expires_at) if expires_at else None
        except (TypeError, ValueError):
            parsed = None
        if parsed is not None and parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=UTC)
        self._expires_at = parsed

    async def async_get_id_token(self) -> str:
        """Return a valid id token, signing in or refreshing first if needed."""
        async with self._token_lock:
            if self._id_token is None or self._is_expiring():
                if self._refresh_token:
                    try:
                        await self._async_refresh()
                        self._notify_token_change()
                        # _async_refresh() always sets a real token or raises - never leaves
                        # self._id_token None on success.
                        assert self._id_token is not None
                        return self._id_token
                    except PodPointMobileAuthError:
                        pass  # A rejected refresh token falls through to a password sign-in.
                await self._async_sign_in()
                self._notify_token_change()
            # Same guarantee as above - _async_sign_in() always sets a real token or raises.
            assert self._id_token is not None
            return self._id_token

    def invalidate_id_token(self, token: str | None = None) -> None:
        """Drop the cached id token so the next call refreshes it.

        With `token`, the cached token is dropped only if it is still that one, so a token
        another caller has just refreshed is kept.
        """
        if token is None or self._id_token == token:
            self._id_token = None

    def _notify_token_change(self) -> None:
        if self._on_token_change is None:
            return
        tokens = self.export_tokens()
        # export_tokens() is None until expires_at is known, so there is nothing to save yet.
        if tokens is None:
            return
        self._on_token_change(tokens)

    def _is_expiring(self) -> bool:
        if self._expires_at is None:
            return True
        return datetime.now(UTC) >= (self._expires_at - TOKEN_REFRESH_MARGIN)

    async def _async_sign_in(self) -> None:
        if self._password is None:
            raise PodPointMobileAuthError("No password to sign in with; use an email link")
        try:
            async with self._session.post(
                FIREBASE_SIGN_IN_URL,
                params={"key": self._api_key},
                json={
                    "email": self._email,
                    "password": self._password,
                    "returnSecureToken": True,
                },
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
            ) as resp:
                body = await _read_json(resp)
                if resp.status != 200:
                    raise _rejected("Firebase sign-in failed", resp.status, body)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise PodPointMobileConnectionError(
                f"Firebase sign-in request failed: {str(exc) or type(exc).__name__}"
            ) from exc

        if isinstance(body, dict) and "mfaPendingCredential" in body:
            raise _mfa_required(body)
        try:
            self._apply_token_response(body)
        except (KeyError, TypeError, ValueError) as exc:
            raise PodPointMobileConnectionError(
                f"Firebase sign-in returned an unexpected body: {exc}"
            ) from exc

    async def async_send_sign_in_link(self) -> None:
        """Ask Pod Point to email the account a sign-in link.

        Raises PodPointMobileApiError if Pod Point refuses.
        """
        try:
            async with self._session.post(
                f"{MOBILE_API_BASE_URL}/auth/sign-in-with-email",
                json={"email": self._email},
                headers={"X-App-Name": MOBILE_API_APP_NAME, "Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
            ) as resp:
                body = await _read_json(resp)
                status = resp.status
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise PodPointMobileConnectionError(
                f"Sign-in link request failed: {str(exc) or type(exc).__name__}"
            ) from exc
        if status >= 500 or status == 429:
            raise PodPointMobileConnectionError(f"Sign-in link request failed: {status} {body}")
        if not 200 <= status < 300:
            raise PodPointMobileApiError(status, body)

    async def async_sign_in_with_email_link(self, link: str) -> None:
        """Sign in with a link from Pod Point's sign-in email, keeping the tokens it returns.

        Raises PodPointMobileMfaRequiredError if the account also needs an SMS code, and
        PodPointMobileAuthError if the link has no sign-in code or Firebase rejects it.
        """
        oob_code = email_link_code(link) or await self._async_follow_link_redirects(link)
        status, body = await self._async_post_firebase(
            FIREBASE_EMAIL_LINK_SIGN_IN_URL,
            {"email": self._email, "oobCode": oob_code},
            "Firebase email link sign-in",
        )
        if status != 200:
            raise _rejected("Firebase email link sign-in failed", status, body)
        if isinstance(body, dict) and "mfaPendingCredential" in body:
            raise _mfa_required(body)
        async with self._token_lock:
            try:
                self._apply_token_response(body)
            except (KeyError, TypeError, ValueError) as exc:
                raise PodPointMobileConnectionError(
                    f"Firebase email link sign-in returned an unexpected body: {exc}"
                ) from exc
        self._notify_token_change()

    async def _async_follow_link_redirects(self, link: str) -> str:
        """The sign-in code in a link that redirects to the real sign-in link."""
        hosts: list[str] = []
        for _ in range(_MAX_LINK_REDIRECTS):
            if urlsplit(link).scheme != "https":
                break
            try:
                async with self._session.get(
                    link.strip(),
                    allow_redirects=False,
                    timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
                ) as resp:
                    location = resp.headers.get("Location")
            except (aiohttp.ClientError, TimeoutError) as exc:
                raise PodPointMobileConnectionError(
                    f"Following the sign-in link failed: {str(exc) or type(exc).__name__}"
                ) from exc
            if not location:
                break
            link = urljoin(link, location)
            hosts.append(urlsplit(link).hostname or "?")
            if oob_code := email_link_code(link):
                return oob_code
        raise PodPointMobileAuthError(
            f"The link has no sign-in code (redirects via: {', '.join(hosts) or 'none'})"
        )

    async def async_start_sms_sign_in(
        self,
        pending_credential: str,
        enrollment_id: str,
        *,
        recaptcha_token: str | None = None,
    ) -> str:
        """Ask Firebase to text the SMS code for a sign-in that needs it.

        Returns the session info that async_finish_sms_sign_in() needs. Raises
        PodPointMobileApiError if Firebase refuses to send the SMS.
        """
        phone_sign_in_info = {} if recaptcha_token is None else {"recaptchaToken": recaptcha_token}
        status, body = await self._async_post_firebase(
            FIREBASE_MFA_START_URL,
            {
                "mfaPendingCredential": pending_credential,
                "mfaEnrollmentId": enrollment_id,
                "phoneSignInInfo": phone_sign_in_info,
            },
            "Firebase SMS sign-in start",
        )
        if status != 200:
            raise PodPointMobileApiError(status, _error_detail(body))
        try:
            session_info = body["phoneResponseInfo"]["sessionInfo"]
        except (KeyError, TypeError) as exc:
            raise PodPointMobileConnectionError(
                f"Firebase SMS sign-in start returned an unexpected body: {exc}"
            ) from exc
        if not isinstance(session_info, str):
            raise PodPointMobileConnectionError(
                "Firebase SMS sign-in start returned an unexpected body: sessionInfo"
            )
        return session_info

    async def async_finish_sms_sign_in(
        self, pending_credential: str, session_info: str, code: str
    ) -> None:
        """Finish a sign-in with the SMS code, keeping the tokens it returns.

        Raises PodPointMobileAuthError if Firebase rejects the code.
        """
        status, body = await self._async_post_firebase(
            FIREBASE_MFA_FINALIZE_URL,
            {
                "mfaPendingCredential": pending_credential,
                "phoneVerificationInfo": {"sessionInfo": session_info, "code": code},
            },
            "Firebase SMS sign-in finish",
        )
        if status != 200:
            raise _rejected("Firebase SMS sign-in finish failed", status, body)
        async with self._token_lock:
            try:
                self._apply_token_response(body)
            except (KeyError, TypeError, ValueError) as exc:
                raise PodPointMobileConnectionError(
                    f"Firebase SMS sign-in finish returned an unexpected body: {exc}"
                ) from exc
        self._notify_token_change()

    async def _async_post_firebase(
        self, url: str, payload: dict[str, Any], description: str
    ) -> tuple[int, Any]:
        """POST to a Firebase sign-in endpoint; 429 and 5xx raise a connection error."""
        try:
            async with self._session.post(
                url,
                params={"key": self._api_key},
                json=payload,
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
            ) as resp:
                body = await _read_json(resp)
                status = resp.status
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise PodPointMobileConnectionError(
                f"{description} request failed: {str(exc) or type(exc).__name__}"
            ) from exc
        if status >= 500 or status == 429:
            raise PodPointMobileConnectionError(
                f"{description} failed: {status} {_error_detail(body)}"
            )
        return status, body

    async def _async_refresh(self) -> None:
        try:
            async with self._session.post(
                FIREBASE_REFRESH_URL,
                params={"key": self._api_key},
                data={
                    "grant_type": "refresh_token",
                    "refresh_token": self._refresh_token,
                },
                timeout=aiohttp.ClientTimeout(total=REQUEST_TIMEOUT_SECONDS),
            ) as resp:
                body = await _read_json(resp)
                if resp.status != 200:
                    raise _rejected("Firebase token refresh failed", resp.status, body)
        except (aiohttp.ClientError, TimeoutError) as exc:
            raise PodPointMobileConnectionError(
                f"Firebase token refresh request failed: {str(exc) or type(exc).__name__}"
            ) from exc

        # The refresh response's keys are snake_case; the sign-in response's are camelCase.
        try:
            self._id_token = body["id_token"]
            self._refresh_token = body.get("refresh_token", self._refresh_token)
            self._expires_at = datetime.now(UTC) + timedelta(seconds=int(body["expires_in"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise PodPointMobileAuthError(
                f"Firebase token refresh returned an unexpected body: {exc}"
            ) from exc

    def _apply_token_response(self, body: dict[str, Any]) -> None:
        self._id_token = body["idToken"]
        self._refresh_token = body.get("refreshToken")
        expires_in = body.get("expiresIn")
        # An unknown expiry is None, which _is_expiring() treats as expired.
        self._expires_at = (
            datetime.now(UTC) + timedelta(seconds=int(expires_in))
            if expires_in is not None
            else None
        )


async def _read_json(resp: aiohttp.ClientResponse) -> Any:
    """The parsed JSON body, or None if it isn't JSON."""
    try:
        return await resp.json(content_type=None)
    except (aiohttp.ContentTypeError, ValueError):
        return None


# Redirect hops followed from a sign-in link to find its code.
_MAX_LINK_REDIRECTS = 5


def email_link_code(link: str) -> str | None:
    """The oobCode in a sign-in link, also found inside a nested link or deep_link_id."""
    for _ in range(4):
        params = parse_qs(urlsplit(link.strip()).query)
        if code := params.get("oobCode"):
            return code[0]
        nested = params.get("deep_link_id") or params.get("link")
        if not nested:
            return None
        link = nested[0]
    return None


def _mfa_required(body: dict[str, Any]) -> PodPointMobileMfaRequiredError:
    """The second-factor challenge in a sign-in response as an exception."""
    factors = [
        PodPointMobileMfaFactor(
            enrollment_id=str(info.get("mfaEnrollmentId")),
            phone_hint=info.get("phoneInfo"),
            display_name=info.get("displayName"),
        )
        for info in body.get("mfaInfo") or []
        if isinstance(info, dict) and info.get("mfaEnrollmentId")
    ]
    return PodPointMobileMfaRequiredError(str(body["mfaPendingCredential"]), factors)


def _error_detail(body: Any) -> Any:
    """The error part of a Firebase error body, or the whole body if it has none."""
    return body.get("error", body) if isinstance(body, dict) else body


def _rejected(
    prefix: str, status: int, body: Any
) -> PodPointMobileAuthError | PodPointMobileConnectionError:
    """A non-200 Firebase response as an exception.

    Server errors and rate limiting aren't a credential rejection.
    """
    err = body.get("error", body) if isinstance(body, dict) else body
    message = f"{prefix}: {status} {err}"
    if status >= 500 or status == 429 or "TOO_MANY_ATTEMPTS" in str(err):
        return PodPointMobileConnectionError(message)
    return PodPointMobileAuthError(message)
