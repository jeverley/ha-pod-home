"""Config flow for the Pod Home integration."""
from __future__ import annotations

from dataclasses import dataclass
import logging
from typing import Any
from urllib.parse import parse_qs, urlsplit

import probatio as vol

from homeassistant.config_entries import (
    SOURCE_REAUTH,
    SOURCE_USER,
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
)
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.selector import (
    TextSelector,
    TextSelectorConfig,
    TextSelectorType,
)

from .const import CONF_EMAIL, CONF_PASSWORD, CONF_TOKENS, DOMAIN
from .podpoint_mobile_api import (
    PodPointMobileApiError,
    PodPointMobileAuth,
    PodPointMobileAuthError,
    PodPointMobileConnectionError,
    PodPointMobileMfaRequiredError,
)
from .storage import async_clear_auth_tokens, async_save_auth_tokens

_LOGGER = logging.getLogger(__name__)

CONF_CODE = "code"
CONF_LINK = "link"

EMAIL_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.EMAIL, autocomplete="email")
)
PASSWORD_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.PASSWORD, autocomplete="current-password")
)
CODE_SELECTOR = TextSelector(
    TextSelectorConfig(type=TextSelectorType.TEXT, autocomplete="one-time-code")
)
LINK_SELECTOR = TextSelector(TextSelectorConfig(type=TextSelectorType.URL))

STEP_USER_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_EMAIL): EMAIL_SELECTOR,
        vol.Optional(CONF_PASSWORD): PASSWORD_SELECTOR,
    }
)
REAUTH_SCHEMA = vol.Schema({vol.Optional(CONF_PASSWORD): PASSWORD_SELECTOR})
SMS_CODE_SCHEMA = vol.Schema({vol.Required(CONF_CODE): CODE_SELECTOR})
EMAIL_LINK_SCHEMA = vol.Schema({vol.Required(CONF_LINK): LINK_SELECTOR})

# _async_check_sign_in's results when sign-in continues on another step.
_SMS_SENT = "sms_sent"
_LINK_SENT = "link_sent"


@dataclass
class _SmsSignIn:
    """A sign-in waiting for its SMS code."""

    auth: PodPointMobileAuth
    pending_credential: str
    session_info: str
    phone_hint: str


def _unique_id(email: str) -> str:
    """The config entry unique ID for an account email."""
    return email.lower()


def _describe_link(link: str) -> str:
    """A sign-in link's host, path and parameter names, without their values."""
    parts = urlsplit(link.strip())
    names = sorted(parse_qs(parts.query))
    return f"{parts.scheme}://{parts.netloc}{parts.path} params={names}"


class PodHomeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Pod Home."""

    VERSION = 1

    def __init__(self) -> None:
        self._email = ""
        self._password: str | None = None
        self._auth: PodPointMobileAuth | None = None
        self._sms: _SmsSignIn | None = None

    async def _async_check_sign_in(self, email: str, password: str | None) -> str | None:
        """Start signing in; returns None once signed in, else an error key, _SMS_SENT or
        _LINK_SENT. With no password, Pod Point emails a sign-in link."""
        self._email = email
        self._password = password or None
        auth = PodPointMobileAuth(async_get_clientsession(self.hass), email, self._password)
        self._auth = auth
        if self._password is None:
            return await self._async_send_link(auth)
        try:
            await auth.async_get_id_token()
        except PodPointMobileMfaRequiredError as exc:
            return await self._async_send_sms(auth, exc)
        except PodPointMobileConnectionError as exc:
            _LOGGER.debug("Couldn't reach Pod Point during sign-in check: %s", exc)
            return "cannot_connect"
        except PodPointMobileAuthError as exc:
            _LOGGER.debug("Sign-in check failed: %s", exc)
            return "invalid_auth"
        return None

    async def _async_send_link(self, auth: PodPointMobileAuth) -> str:
        """Ask Pod Point to email a sign-in link; returns _LINK_SENT or the error key."""
        try:
            await auth.async_send_sign_in_link()
        except PodPointMobileApiError as exc:
            _LOGGER.debug("Pod Point refused to send a sign-in link: %s %s", exc.status, exc.body)
            return "link_not_sent"
        except PodPointMobileConnectionError as exc:
            _LOGGER.debug("Couldn't reach Pod Point to send a sign-in link: %s", exc)
            return "cannot_connect"
        _LOGGER.debug("Pod Point sent a sign-in link")
        return _LINK_SENT

    async def _async_send_sms(
        self, auth: PodPointMobileAuth, mfa: PodPointMobileMfaRequiredError
    ) -> str:
        """Ask Pod Point to text the sign-in code; returns _SMS_SENT or the error key."""
        factor = next((f for f in mfa.factors if f.phone_hint), None)
        _LOGGER.debug(
            "Sign-in needs a second factor: %d enrolled, SMS factor %s",
            len(mfa.factors),
            "found" if factor else "not found",
        )
        if factor is None or factor.phone_hint is None:
            return "mfa_unsupported"
        try:
            session_info = await auth.async_start_sms_sign_in(
                mfa.pending_credential, factor.enrollment_id
            )
        except PodPointMobileApiError as exc:
            _LOGGER.debug("Pod Point refused to send the SMS code: %s %s", exc.status, exc.body)
            return "sms_not_sent"
        except PodPointMobileConnectionError as exc:
            _LOGGER.debug("Couldn't reach Pod Point to send the SMS code: %s", exc)
            return "cannot_connect"
        _LOGGER.debug("Pod Point sent the SMS code")
        self._sms = _SmsSignIn(auth, mfa.pending_credential, session_info, factor.phone_hint)
        return _SMS_SENT

    async def _async_complete(self, tokens: dict[str, Any] | None) -> ConfigFlowResult:
        """Create or update the entry; tokens are from an SMS or link sign-in, None otherwise."""
        if self.source == SOURCE_USER:
            data: dict[str, Any] = {CONF_EMAIL: self._email}
            if self._password is not None:
                data[CONF_PASSWORD] = self._password
            if tokens is not None:
                data[CONF_TOKENS] = tokens
            return self.async_create_entry(title=self._email, data=data)

        if self.source == SOURCE_REAUTH:
            entry = self._get_reauth_entry()
            data = dict(entry.data)
            # A reauth by email link keeps the saved password, which api3 still uses.
            if self._password is not None:
                data[CONF_PASSWORD] = self._password
        else:
            entry = self._get_reconfigure_entry()
            data = {CONF_EMAIL: self._email}
            if self._password is not None:
                data[CONF_PASSWORD] = self._password

        if tokens is None:
            await async_clear_auth_tokens(self.hass, entry.entry_id)
        else:
            await async_save_auth_tokens(self.hass, entry.entry_id, tokens)
        if self.source == SOURCE_REAUTH:
            return self.async_update_reload_and_abort(entry, data=data)
        return self.async_update_reload_and_abort(
            entry, unique_id=_unique_id(self._email), title=self._email, data=data
        )

    async def _async_after_sign_in(self, error: str | None) -> ConfigFlowResult | None:
        """The next step after a sign-in check, or None to show the error."""
        if error is None:
            return await self._async_complete(None)
        if error == _SMS_SENT:
            return await self.async_step_sms_code()
        if error == _LINK_SENT:
            return await self.async_step_email_link()
        return None

    def _is_email_in_use(self, email: str, entry: ConfigEntry | None = None) -> bool:
        """Whether a config entry other than `entry` already uses this account email."""
        existing = self.hass.config_entries.async_entry_for_domain_unique_id(
            DOMAIN, _unique_id(email)
        )
        return existing is not None and (entry is None or existing.entry_id != entry.entry_id)

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}

        if user_input is not None:
            await self.async_set_unique_id(_unique_id(user_input[CONF_EMAIL]))
            if self._is_email_in_use(user_input[CONF_EMAIL]):
                return self.async_abort(reason="already_configured")

            error = await self._async_check_sign_in(
                user_input[CONF_EMAIL], user_input.get(CONF_PASSWORD)
            )
            if (result := await self._async_after_sign_in(error)) is not None:
                return result
            assert error is not None
            errors["base"] = error

        return self.async_show_form(
            step_id="user", data_schema=STEP_USER_SCHEMA, errors=errors
        )

    async def async_step_email_link(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Sign in with the link from Pod Point's sign-in email."""
        assert self._auth is not None
        errors: dict[str, str] = {}

        if user_input is not None:
            link = user_input[CONF_LINK]
            _LOGGER.debug("Signing in with a sign-in link: %s", _describe_link(link))
            try:
                await self._auth.async_sign_in_with_email_link(link)
            except PodPointMobileMfaRequiredError as exc:
                error = await self._async_send_sms(self._auth, exc)
                if error == _SMS_SENT:
                    return await self.async_step_sms_code()
                errors["base"] = error
            except PodPointMobileConnectionError as exc:
                _LOGGER.debug("Couldn't reach Pod Point to check the sign-in link: %s", exc)
                errors["base"] = "cannot_connect"
            except PodPointMobileAuthError as exc:
                _LOGGER.debug("Sign-in link rejected: %s", exc)
                errors["base"] = "invalid_link"
            else:
                if (result := await self._async_signed_in(self._auth)) is not None:
                    return result
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="email_link",
            data_schema=EMAIL_LINK_SCHEMA,
            errors=errors,
            description_placeholders={"email": self._email},
        )

    async def async_step_sms_code(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Finish signing in with the SMS code Pod Point sent."""
        assert self._sms is not None
        errors: dict[str, str] = {}

        if user_input is not None:
            sms = self._sms
            try:
                await sms.auth.async_finish_sms_sign_in(
                    sms.pending_credential, sms.session_info, user_input[CONF_CODE].strip()
                )
            except PodPointMobileConnectionError as exc:
                _LOGGER.debug("Couldn't reach Pod Point to check the SMS code: %s", exc)
                errors["base"] = "cannot_connect"
            except PodPointMobileAuthError as exc:
                _LOGGER.debug("Pod Point rejected the SMS code: %s", exc)
                errors["base"] = "invalid_code"
            else:
                if (result := await self._async_signed_in(sms.auth)) is not None:
                    return result
                errors["base"] = "cannot_connect"

        return self.async_show_form(
            step_id="sms_code",
            data_schema=SMS_CODE_SCHEMA,
            errors=errors,
            description_placeholders={"phone": self._sms.phone_hint},
        )

    async def _async_signed_in(self, auth: PodPointMobileAuth) -> ConfigFlowResult | None:
        """Complete the flow with a finished sign-in's tokens, or None if it returned none."""
        tokens = auth.export_tokens()
        if tokens is None:
            _LOGGER.debug("Sign-in returned no refresh token or expiry")
            return None
        _LOGGER.debug("Signed in")
        return await self._async_complete(tokens)

    async def async_step_reauth(
        self, entry_data: dict[str, Any]
    ) -> ConfigFlowResult:
        """Start a reauth flow (e.g. password changed) - reuses the user step's form."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        reauth_entry = self._get_reauth_entry()

        if user_input is not None:
            error = await self._async_check_sign_in(
                reauth_entry.data[CONF_EMAIL], user_input.get(CONF_PASSWORD)
            )
            if (result := await self._async_after_sign_in(error)) is not None:
                return result
            assert error is not None
            errors["base"] = error

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=REAUTH_SCHEMA,
            errors=errors,
        )

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Change the account's email or password."""
        errors: dict[str, str] = {}
        entry = self._get_reconfigure_entry()

        if user_input is not None:
            email = user_input[CONF_EMAIL]
            if self._is_email_in_use(email, entry):
                return self.async_abort(reason="already_configured")

            error = await self._async_check_sign_in(email, user_input.get(CONF_PASSWORD))
            if (result := await self._async_after_sign_in(error)) is not None:
                return result
            assert error is not None
            errors["base"] = error

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=self.add_suggested_values_to_schema(
                STEP_USER_SCHEMA,
                {CONF_EMAIL: (user_input or entry.data)[CONF_EMAIL]},
            ),
            errors=errors,
        )
