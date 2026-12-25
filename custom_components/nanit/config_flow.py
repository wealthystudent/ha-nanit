"""Config flow for Nanit integration."""

from __future__ import annotations

import ipaddress
import re
from typing import TYPE_CHECKING, Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_ACCESS_TOKEN, CONF_EMAIL, CONF_PASSWORD
from homeassistant.core import callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from aionanit import NanitAuthError, NanitClient, NanitConnectionError, NanitMfaRequiredError

from .const import (
    CONF_CARE_LOG_SOURCE_NOTE,
    CONF_CARE_LOG_STATISTICS,
    CONF_LOCAL_STREAM,
    CONF_LOCAL_STREAM_HOST,
    CONF_LOCAL_STREAM_PORT,
    CONF_MANUAL_SPEAKER_NAME,
    CONF_MANUAL_SPEAKERS,
    CONF_MFA_CODE,
    CONF_NATIVE_WEBRTC,
    CONF_READ_ONLY,
    CONF_REFRESH_TOKEN,
    CONF_SHOW_CARE_LOG_NOTES,
    CONF_SPEAKER_IP,
    CONF_SPEAKER_IPS,
    CONF_SPEAKER_UID,
    CONF_STORE_CREDENTIALS,
    CONF_STREAM_STILLS,
    DEFAULT_LOCAL_STREAM_PORT,
    DOMAIN,
    LOGGER,
    is_care_log_source_note,
    is_care_log_statistics_enabled,
    is_native_webrtc,
    is_read_only,
    is_show_care_log_notes,
    is_stream_stills,
    local_stream_default,
)
from .hub import _clean_uid
from .sanitize import display_name

# Home Assistant types its flow schemas with probatio from 2026.10. At runtime
# it has aliased voluptuous to probatio since 2026.9, and older versions ship
# real voluptuous, so the import stays voluptuous and only the type checker
# sees probatio.
if TYPE_CHECKING:
    import probatio as vol
else:
    import voluptuous as vol

_NANIT_HOST_PREFIX = re.compile(r"^nanit-", re.IGNORECASE)


def _normalize_speaker_uid(value: str) -> str | None:
    """Return a typed machine uid ready to use, or None when it isn't one.

    Router client lists show the machine as "Nanit-<uid>", so that prefix
    is dropped. Stored upper-cased, as Nanit reports machine uids, so a
    later lookup of the same machine finds the same uid.
    """
    cleaned = _clean_uid(_NANIT_HOST_PREFIX.sub("", value.strip()))
    return cleaned.upper() if cleaned else None


class NanitConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Nanit.

    v2: One config entry per Nanit account. All babies/cameras on the
    account are auto-discovered during setup. A Sound & Light Machine's
    local IP can be set in the options flow.
    """

    VERSION = 2
    # 2.2 drops password persistence (the stored password was never read).
    # 2.3 drops the camera IP option (#176).
    MINOR_VERSION = 3

    def __init__(self) -> None:
        """Initialize."""
        self._email: str = ""
        self._password: str = ""
        self._mfa_token: str = ""
        self._access_token: str = ""
        self._refresh_token: str = ""
        self._read_only: bool = False

    async def async_step_user(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle the initial user step — enter credentials."""
        return await self.async_step_credentials(user_input)

    async def async_step_credentials(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle credential entry (email, password)."""
        errors: dict[str, str] = {}

        if user_input is not None:
            self._email = user_input[CONF_EMAIL].strip()
            self._password = user_input[CONF_PASSWORD]
            self._read_only = bool(user_input.get(CONF_READ_ONLY, False))
            # Abort on an already-configured account BEFORE attempting
            # login: the attempt costs a real authentication round trip
            # and, on MFA accounts, sends the user a code for a flow that
            # can only end in already_configured.
            await self.async_set_unique_id(self._email.lower())
            self._abort_if_unique_id_configured()
            if self._existing_entry_for_email(self._email):
                return self.async_abort(reason="already_configured")
            result = await self._async_attempt_login(
                email=self._email,
                password=self._password,
                unknown_error_log="Unexpected error during login",
                errors=errors,
                on_mfa_step=self.async_step_mfa,
                on_success=self._async_finish_login,
            )
            if result is not None:
                return result

        return self.async_show_form(
            step_id="credentials",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL): cv.string,
                    vol.Required(CONF_PASSWORD): cv.string,
                    vol.Optional(CONF_READ_ONLY, default=False): cv.boolean,
                }
            ),
            errors=errors,
        )

    async def async_step_mfa(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Handle MFA code entry."""
        return await self._async_handle_mfa_step(
            user_input=user_input,
            step_id="mfa",
            unknown_error_log="Unexpected error during MFA verification",
            on_success=self._async_finish_login,
        )

    def _existing_entry_for_email(self, email: str) -> bool:
        """Return True if an entry for this account already exists.

        Matches the stored email and the unique_id case-insensitively so
        legacy entries are caught too: pre-normalization entries may carry
        a mixed-case unique_id, and a migrated v1 entry may still carry a
        camera uid as its unique_id with only the email to match on.
        """
        normalized = email.strip().lower()
        for entry in self._async_current_entries(include_ignore=False):
            entry_email = (entry.data.get(CONF_EMAIL) or "").strip().lower()
            if entry_email == normalized or (
                entry.unique_id and entry.unique_id.lower() == normalized
            ):
                return True
        return False

    async def _async_attempt_login(
        self,
        *,
        email: str,
        password: str,
        unknown_error_log: str,
        errors: dict[str, str],
        on_mfa_step: Any,
        on_success: Any,
    ) -> ConfigFlowResult | None:
        """Attempt login and normalize expected errors."""
        session = async_get_clientsession(self.hass)
        client = NanitClient(session)

        try:
            result = await client.async_login(email, password)
        except NanitMfaRequiredError as err:
            self._email = email
            self._password = password
            self._mfa_token = err.mfa_token
            step_result: ConfigFlowResult = await on_mfa_step()
            return step_result
        except NanitAuthError:
            errors["base"] = "invalid_auth"
        except NanitConnectionError as err:
            LOGGER.debug("Login connection error: %s", err)
            errors["base"] = "cannot_connect"
        except Exception:
            LOGGER.exception(unknown_error_log)
            errors["base"] = "unknown"
        else:
            success_result: ConfigFlowResult = await on_success(
                result["access_token"], result["refresh_token"]
            )
            return success_result

        return None

    async def _async_handle_mfa_step(
        self,
        *,
        user_input: dict[str, Any] | None,
        step_id: str,
        unknown_error_log: str,
        on_success: Any,
    ) -> ConfigFlowResult:
        """Handle MFA verification and shared form/error behavior."""
        errors: dict[str, str] = {}

        if user_input is not None:
            mfa_code = user_input[CONF_MFA_CODE]
            session = async_get_clientsession(self.hass)
            client = NanitClient(session)

            try:
                result = await client.async_verify_mfa(
                    self._email, self._password, self._mfa_token, mfa_code
                )
            except NanitMfaRequiredError as err:
                # The server re-challenged with a fresh mfa_token (the held
                # one went stale). Adopt it so the user's retry verifies
                # against the new token instead of dead-ending forever.
                # Must precede NanitAuthError: it is a subclass of it.
                self._mfa_token = err.mfa_token
                errors["base"] = "invalid_mfa_code"
            except NanitAuthError:
                errors["base"] = "invalid_mfa_code"
            except NanitConnectionError as err:
                LOGGER.debug("MFA verification connection error: %s", err)
                errors["base"] = "cannot_connect"
            except Exception:
                LOGGER.exception(unknown_error_log)
                errors["base"] = "unknown"
            else:
                mfa_success: ConfigFlowResult = await on_success(
                    result["access_token"], result["refresh_token"]
                )
                return mfa_success

        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_MFA_CODE): cv.string,
                }
            ),
            errors=errors,
        )

    async def _async_finish_login(self, access_token: str, refresh_token: str) -> ConfigFlowResult:
        """Persist tokens and create the account entry."""
        self._access_token = access_token
        self._refresh_token = refresh_token
        return await self._async_create_account_entry()

    async def _async_create_account_entry(self) -> ConfigFlowResult:
        """Create a config entry for this Nanit account.

        One entry per account — unique_id is the email address.
        All cameras on the account are auto-discovered during setup.
        """
        # Nanit treats emails case-insensitively, so the unique_id must
        # too, or re-adding the account with different casing creates a
        # duplicate entry with two hubs fighting over the same devices.
        normalized_email = self._email.lower()
        await self.async_set_unique_id(normalized_email)
        self._abort_if_unique_id_configured()
        # Re-checked here (not only pre-login) so a second flow finishing
        # in parallel still cannot create a duplicate.
        if self._existing_entry_for_email(self._email):
            return self.async_abort(reason="already_configured")

        # Determine a friendly title (try to fetch baby names)
        title = "Nanit"
        try:
            session = async_get_clientsession(self.hass)
            client = NanitClient(session)
            client.restore_tokens(self._access_token, self._refresh_token)
            babies = await client.async_get_babies()
            if len(babies) == 1:
                title = display_name(babies[0].name, babies[0].uid)
            elif len(babies) > 1:
                title = f"Nanit ({len(babies)} cameras)"
        except Exception:
            LOGGER.debug("Failed to fetch babies for entry title", exc_info=True)

        data: dict[str, Any] = {
            CONF_ACCESS_TOKEN: self._access_token,
            CONF_REFRESH_TOKEN: self._refresh_token,
            CONF_EMAIL: normalized_email,
        }

        # Read-only mode is an option (changeable later), stored only when on.
        options: dict[str, Any] = {CONF_READ_ONLY: True} if self._read_only else {}
        return self.async_create_entry(title=title, data=data, options=options)

    # ------------------------------------------------------------------
    # Reauth flow
    # ------------------------------------------------------------------

    async def async_step_reauth(self, entry_data: dict[str, Any]) -> ConfigFlowResult:
        """Handle reauth trigger."""
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle reauth confirmation."""
        errors: dict[str, str] = {}

        if user_input is not None:
            email = user_input[CONF_EMAIL].strip()
            password = user_input[CONF_PASSWORD]
            result = await self._async_attempt_login(
                email=email,
                password=password,
                unknown_error_log="Unexpected error during reauth",
                errors=errors,
                on_mfa_step=self.async_step_reauth_mfa,
                on_success=lambda access_token, refresh_token: self._async_finish_reauth(
                    access_token=access_token,
                    refresh_token=refresh_token,
                    email=email,
                ),
            )
            if result is not None:
                return result

        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_EMAIL): cv.string,
                    vol.Required(CONF_PASSWORD): cv.string,
                }
            ),
            errors=errors,
        )

    async def async_step_reauth_mfa(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Handle MFA during reauth."""
        return await self._async_handle_mfa_step(
            user_input=user_input,
            step_id="reauth_mfa",
            unknown_error_log="Unexpected error during reauth MFA",
            on_success=self._async_finish_reauth,
        )

    async def _async_finish_reauth(
        self,
        access_token: str,
        refresh_token: str,
        email: str | None = None,
    ) -> ConfigFlowResult:
        """Update the reauth entry with fresh credentials/tokens."""
        reauth_entry = self._get_reauth_entry()
        provided_email = (email or self._email).strip()

        # Prevent credential swap: the reauth email must match the original.
        # An entry with no stored email (possible for a migrated v1 entry
        # that never stored one) has nothing to compare against — accept
        # and adopt the provided email below instead of crashing.
        stored_email = reauth_entry.data.get(CONF_EMAIL, "")
        if stored_email and provided_email.lower() != stored_email.strip().lower():
            return self.async_abort(reason="reauth_email_mismatch")

        new_data = {**reauth_entry.data}
        new_data[CONF_ACCESS_TOKEN] = access_token
        new_data[CONF_REFRESH_TOKEN] = refresh_token
        if not stored_email:
            new_data[CONF_EMAIL] = provided_email
        # Scrub any password persisted by older versions. It was never read
        # by anything (reauth always prompts), so it was pure liability.
        new_data.pop(CONF_PASSWORD, None)
        new_data.pop(CONF_STORE_CREDENTIALS, None)
        return self.async_update_reload_and_abort(reauth_entry, data=new_data)

    # ------------------------------------------------------------------
    # Options flow
    # ------------------------------------------------------------------

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> NanitOptionsFlow:
        """Get the options flow for this handler."""
        return NanitOptionsFlow()


class NanitOptionsFlow(OptionsFlow):
    """Handle Nanit options: Sound & Light IPs, read-only mode and stream stills.

    A menu picks one of:
    - Sound & Light IP, two steps:
      1. Select whose machine to configure (if more than one baby has one)
      2. Enter or clear the machine's IP for local connectivity
    - Read-only mode (account-wide)
    - Local streaming (account-wide)
    - The camera's own WebRTC stream (account-wide)
    - Stills from the live stream (account-wide)
    - Care logs: the statistics import and the notes (account-wide)

    Only babies with a Sound & Light Machine are offered, since the camera's
    local port rejects the integration on current firmware (#176). Speaker
    IPs are stored keyed by speaker_uid.
    """

    def __init__(self) -> None:
        """Initialize."""
        self._selected_baby_uid: str = ""

    def _selected_baby(self) -> Any:
        """Return the Baby row for the current selection, or None."""
        for baby in self.config_entry.runtime_data.hub.babies:
            if baby.uid == self._selected_baby_uid:
                return baby
        return None

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Choose what to configure."""
        return self.async_show_menu(
            step_id="init",
            menu_options=[
                "device",
                "manual_speaker",
                "read_only",
                "local_stream",
                "native_webrtc",
                "stream_stills",
                "care_logs",
            ],
        )

    async def async_step_manual_speaker(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Add a Sound & Light Machine by its uid, or update one added earlier.

        For accounts where Nanit's cloud reports no machine (set up only in
        the Nanit Sound + Light app), so automatic discovery finds nothing.
        Machines the cloud does report are rejected, so this form can never
        touch their IP override. Removal is done by deleting the device,
        which also prunes it from the options.
        """
        options = self.config_entry.options
        manual: dict[str, str] = dict(options.get(CONF_MANUAL_SPEAKERS, {}))
        speaker_ips: dict[str, str] = dict(options.get(CONF_SPEAKER_IPS, {}))
        errors: dict[str, str] = {}

        if user_input is not None:
            uid = _normalize_speaker_uid(str(user_input.get(CONF_SPEAKER_UID, "")))
            name = str(user_input.get(CONF_MANUAL_SPEAKER_NAME, "")).strip()
            speaker_ip = str(user_input.get(CONF_SPEAKER_IP, "")).strip()
            hub = getattr(getattr(self.config_entry, "runtime_data", None), "hub", None)
            paired = {u.upper() for u in getattr(hub, "speaker_uid_map", {}).values()}
            unpaired = {u.upper() for u in getattr(hub, "unpaired_speakers", {})}
            if uid is None:
                errors[CONF_SPEAKER_UID] = "invalid_speaker_uid"
            elif uid in paired:
                errors[CONF_SPEAKER_UID] = "speaker_already_paired"
            elif uid in unpaired and uid not in manual:
                # A hand-added machine that's now discovered can still have
                # its saved IP changed here.
                errors[CONF_SPEAKER_UID] = "speaker_already_found"
            if speaker_ip:
                try:
                    ipaddress.ip_address(speaker_ip)
                except ValueError:
                    errors[CONF_SPEAKER_IP] = "invalid_ip"
            if uid is not None and not errors:
                # Left empty when no name is given: the device name then falls
                # back to speaker_display_name, which isn't HTML-escaped.
                manual[uid] = name or manual.get(uid) or ""
                # An empty IP field keeps the saved IP; deleting the device clears it.
                if speaker_ip:
                    speaker_ips[uid] = speaker_ip
                return self.async_create_entry(
                    title="",
                    data={
                        **options,
                        CONF_MANUAL_SPEAKERS: manual,
                        CONF_SPEAKER_IPS: speaker_ips,
                    },
                )

        return self.async_show_form(
            step_id="manual_speaker",
            data_schema=vol.Schema(
                {
                    vol.Required(CONF_SPEAKER_UID): cv.string,
                    vol.Optional(CONF_MANUAL_SPEAKER_NAME): cv.string,
                    vol.Optional(CONF_SPEAKER_IP): cv.string,
                }
            ),
            errors=errors,
        )

    async def async_step_local_stream(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Turn local streaming on or off and set its port and address."""
        options = self.config_entry.options
        errors: dict[str, str] = {}
        if user_input is not None:
            host = str(user_input.get(CONF_LOCAL_STREAM_HOST, "")).strip()
            if host:
                try:
                    ipaddress.ip_address(host)
                except ValueError:
                    errors[CONF_LOCAL_STREAM_HOST] = "invalid_ip"
            if not errors:
                new_options: dict[str, Any] = {**options}
                new_options[CONF_LOCAL_STREAM] = bool(user_input[CONF_LOCAL_STREAM])
                new_options[CONF_LOCAL_STREAM_PORT] = int(user_input[CONF_LOCAL_STREAM_PORT])
                new_options.pop(CONF_LOCAL_STREAM_HOST, None)
                if host:
                    new_options[CONF_LOCAL_STREAM_HOST] = host
                return self.async_create_entry(title="", data=new_options)

        return self.async_show_form(
            step_id="local_stream",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_LOCAL_STREAM,
                        default=options.get(CONF_LOCAL_STREAM, local_stream_default(self.hass)),
                    ): cv.boolean,
                    vol.Required(
                        CONF_LOCAL_STREAM_PORT,
                        default=options.get(CONF_LOCAL_STREAM_PORT, DEFAULT_LOCAL_STREAM_PORT),
                    ): vol.All(vol.Coerce(int), vol.Range(min=1024, max=65535)),
                    vol.Optional(
                        CONF_LOCAL_STREAM_HOST,
                        description={"suggested_value": options.get(CONF_LOCAL_STREAM_HOST, "")},
                    ): str,
                }
            ),
            errors=errors,
        )

    async def async_step_read_only(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Turn read-only mode on or off for the whole account."""
        if user_input is not None:
            # Merge over the existing options; read-only is stored only when on.
            new_options: dict[str, Any] = {**self.config_entry.options}
            new_options.pop(CONF_READ_ONLY, None)
            if user_input[CONF_READ_ONLY]:
                new_options[CONF_READ_ONLY] = True
            return self.async_create_entry(title="", data=new_options)

        return self.async_show_form(
            step_id="read_only",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_READ_ONLY, default=is_read_only(self.config_entry)
                    ): cv.boolean,
                }
            ),
        )

    async def async_step_stream_stills(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Turn stills from the live stream on or off for the whole account."""
        if user_input is not None:
            # Merge over the existing options. The flag is stored only when on.
            new_options: dict[str, Any] = {**self.config_entry.options}
            new_options.pop(CONF_STREAM_STILLS, None)
            if user_input[CONF_STREAM_STILLS]:
                new_options[CONF_STREAM_STILLS] = True
            return self.async_create_entry(title="", data=new_options)

        return self.async_show_form(
            step_id="stream_stills",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_STREAM_STILLS, default=is_stream_stills(self.config_entry)
                    ): cv.boolean,
                }
            ),
        )

    async def async_step_care_logs(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Choose what is done with care logs: statistics, notes shown, and a note added."""
        if user_input is not None:
            # Merge over the existing options. Every choice is stored
            # explicitly, on or off.
            new_options: dict[str, Any] = {**self.config_entry.options}
            new_options[CONF_CARE_LOG_STATISTICS] = bool(user_input[CONF_CARE_LOG_STATISTICS])
            new_options[CONF_SHOW_CARE_LOG_NOTES] = bool(user_input[CONF_SHOW_CARE_LOG_NOTES])
            new_options[CONF_CARE_LOG_SOURCE_NOTE] = bool(user_input[CONF_CARE_LOG_SOURCE_NOTE])
            return self.async_create_entry(title="", data=new_options)

        return self.async_show_form(
            step_id="care_logs",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_CARE_LOG_STATISTICS,
                        default=is_care_log_statistics_enabled(self.config_entry),
                    ): cv.boolean,
                    vol.Required(
                        CONF_SHOW_CARE_LOG_NOTES,
                        default=is_show_care_log_notes(self.config_entry),
                    ): cv.boolean,
                    vol.Required(
                        CONF_CARE_LOG_SOURCE_NOTE,
                        default=is_care_log_source_note(self.config_entry),
                    ): cv.boolean,
                }
            ),
        )

    async def async_step_native_webrtc(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Turn the camera's own WebRTC stream on or off for the whole account."""
        if user_input is not None:
            new_options: dict[str, Any] = {**self.config_entry.options}
            new_options.pop(CONF_NATIVE_WEBRTC, None)
            if user_input[CONF_NATIVE_WEBRTC]:
                new_options[CONF_NATIVE_WEBRTC] = True
            return self.async_create_entry(title="", data=new_options)

        return self.async_show_form(
            step_id="native_webrtc",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        CONF_NATIVE_WEBRTC, default=is_native_webrtc(self.config_entry)
                    ): cv.boolean,
                }
            ),
        )

    async def async_step_device(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        """Select which baby's devices to configure."""
        hub = self.config_entry.runtime_data.hub
        # Only Sound & Light Machines take a local IP (#176).
        babies = [baby for baby in hub.babies if hub.speaker_uid_map.get(baby.uid)]

        if not babies:
            if hub.unpaired_speakers:
                return self.async_abort(reason="no_speakers")
            # The cloud reports no machine at all: offer to add one by uid.
            return await self.async_step_manual_speaker()

        # Single baby — skip selection, go straight to IP config
        if len(babies) == 1:
            self._selected_baby_uid = babies[0].uid
            return await self.async_step_camera_ip(user_input)

        if user_input is not None:
            self._selected_baby_uid = user_input["device"]
            return await self.async_step_camera_ip()

        device_options = {baby.uid: display_name(baby.name, baby.uid) for baby in babies}

        return self.async_show_form(
            step_id="device",
            data_schema=vol.Schema(
                {
                    vol.Required("device"): vol.In(device_options),
                }
            ),
        )

    async def async_step_camera_ip(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Configure IPs for the selected baby's devices."""
        errors: dict[str, str] = {}

        hub = self.config_entry.runtime_data.hub
        baby = self._selected_baby()
        speaker_uid: str | None = hub.speaker_uid_map.get(baby.uid) if baby else None
        if baby is None or speaker_uid is None:
            return self.async_abort(reason="no_speakers")
        camera_uid: str | None = baby.camera_uid or None

        if user_input is not None:
            speaker_ip = user_input.get(CONF_SPEAKER_IP, "").strip()

            if speaker_ip:
                try:
                    ipaddress.ip_address(speaker_ip)
                except ValueError:
                    errors[CONF_SPEAKER_IP] = "invalid_ip"

            if not errors:
                # Merge with existing speaker IPs, keyed by speaker_uid. Also
                # drop the legacy camera_uid-keyed entry so a cleared IP can't
                # be resurrected by the hub's legacy-read fallback.
                current_speaker_ips = dict(self.config_entry.options.get(CONF_SPEAKER_IPS, {}))
                if camera_uid:
                    current_speaker_ips.pop(camera_uid, None)
                if speaker_ip:
                    current_speaker_ips[speaker_uid] = speaker_ip
                else:
                    current_speaker_ips.pop(speaker_uid, None)

                # Merge over the existing options rather than replacing
                # them wholesale, so any option added elsewhere in the
                # future survives an IP edit.
                return self.async_create_entry(
                    title="",
                    data={
                        **self.config_entry.options,
                        CONF_SPEAKER_IPS: current_speaker_ips,
                    },
                )

        stored_speaker_ips = self.config_entry.options.get(CONF_SPEAKER_IPS, {})
        current_speaker_ip = stored_speaker_ips.get(speaker_uid or "") or stored_speaker_ips.get(
            camera_uid or "", ""
        )

        schema_fields: dict[Any, Any] = {
            vol.Optional(
                CONF_SPEAKER_IP, description={"suggested_value": current_speaker_ip}
            ): cv.string
        }

        return self.async_show_form(
            step_id="camera_ip",
            data_schema=vol.Schema(schema_fields),
            description_placeholders={"camera_name": display_name(baby.name, baby.uid)},
            errors=errors,
        )
