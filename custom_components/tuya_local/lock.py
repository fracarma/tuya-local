"""
Setup for different kinds of Tuya lock devices
"""

import logging
from base64 import b64decode, b64encode
from binascii import Error as Base64Error
from functools import partial
from secrets import randbelow
from time import monotonic, time

from homeassistant.components.lock import LockEntity, LockEntityFeature

from .const import (
    CONF_LOCK_AUTO_RELOCK,
    CONF_LOCK_CONFIRM_TIMEOUT,
    CONF_LOCK_REPORT_DELAY,
    CONF_LOCK_UNLOCKED_DURATION,
    DEFAULT_LOCK_CONFIRM_TIMEOUT,
    DEFAULT_LOCK_REPORT_DELAY,
    DEFAULT_LOCK_UNLOCKED_DURATION,
)
from .device import TuyaLocalDevice
from .entity import TuyaLocalEntity
from .helpers.config import async_tuya_setup_platform
from .helpers.device_config import TuyaEntityConfig

_LOGGER = logging.getLogger(__name__)

# Remote Code unlocking protocol: 8 digit code set when paired by
# remote_no_pd_setkey (typically dp 60), user can obtain by
# eavesdropping cloud unlock messages.
# Format in case this command can be supported outside of pairing process:
# Request: Validity (1 byte 0 or 1), Member ID (2 bytes),
#  Start time (4 byte unixtime), End time (4 byte unixtime),
#  Usable times (2 bytes, 0=infinite), Key (8 bytes ASCII)

# Same 8 digit ASCII code used along with binary member ID to generate
# unlock command with remote_no_dp_key (typically dp 61)
# Locking usually possible without code, but remote_no_dp_key seems
# to also support locking with code.

# Request: action (1 byte), Member (2 bytes 0-100), code (8 bytes ASCII),
#    source (2 bytes)
CODE_LOCK = 0x00
CODE_UNLOCK = 0x01

CODE_SRC_UNKNOWN = 0x0000
CODE_SRC_APP = 0x0001
CODE_SRC_VOICE = 0x0002

# Reply: status (1 byte), Member ID (2 bytes 1 - 100)
CODE_REPLY_SUCCESS = 0x00
CODE_REPLY_FAIL = 0x01
CODE_REPLY_PWD_ERROR = 0x02
CODE_REPLY_TIMEOUT = 0x03
CODE_REPLY_OUTOFHOURS = 0x04
CODE_REPLY_WRONGCODE = 0x05
CODE_REPLY_DOUBLELOCKED = 0x06

UNLOCK_EVENT_DP_NAMES = {
    "unlock_app",
    "unlock_ble",
    "unlock_card",
    "unlock_dynamic_pwd",
    "unlock_face",
    "unlock_fingerprint",
    "unlock_ibeacon",
    "unlock_key",
    "unlock_multi",
    "unlock_offline_pwd",
    "unlock_password",
    "unlock_temp_pwd",
    "unlock_voice",
}

_NOT_SEEN = object()


def lock_infers_state(config: TuyaEntityConfig):
    """Whether a lock's state is inferred from unlock events and replies.

    That is the case for locks with no lock or lock_state dp, which only
    report unlock events and, if remotely unlockable, replies to a code
    unlock. The lock options in the config flow only apply to them.
    """
    names = {dp.name for dp in config.dps()}
    return not names & {"lock", "lock_state"} and bool(
        names & (UNLOCK_EVENT_DP_NAMES | {"code_unlock"})
    )


async def async_setup_entry(hass, config_entry, async_add_entities):
    config = {**config_entry.data, **config_entry.options}
    await async_tuya_setup_platform(
        hass,
        async_add_entities,
        config,
        "lock",
        partial(TuyaLocalLock, options=config),
    )


class TuyaLocalLock(TuyaLocalEntity, LockEntity):
    """Representation of a Tuya Wi-Fi connected lock."""

    def __init__(
        self,
        device: TuyaLocalDevice,
        config: TuyaEntityConfig,
        options: dict | None = None,
    ):
        """
        Initialise the lock.
        Args:
          device (TuyaLocalDevice): The device API instance.
          config (TuyaEntityConfig): The configuration for this entity.
          options (dict): The config entry, for the lock options.
        """
        super().__init__()
        options = options or {}
        # Locks whose state is inferred from unlock events usually relatch
        # by themselves: after an unlock they are reported unlocked for
        # this many seconds, or until locked if auto relock is off.
        self._auto_relock = options.get(CONF_LOCK_AUTO_RELOCK, True)
        self._unlocked_duration = options.get(
            CONF_LOCK_UNLOCKED_DURATION, DEFAULT_LOCK_UNLOCKED_DURATION
        )
        # Seconds to show "unlocking" while waiting for the lock to confirm.
        self._confirm_timeout = options.get(
            CONF_LOCK_CONFIRM_TIMEOUT, DEFAULT_LOCK_CONFIRM_TIMEOUT
        )
        # Some locks confirm a remote unlock immediately with a code_unlock
        # reply, then report the same unlock again as an unlock event
        # several seconds later. Events this soon after a confirmation do
        # not count as a new unlock.
        self._report_delay = options.get(
            CONF_LOCK_REPORT_DELAY, DEFAULT_LOCK_REPORT_DELAY
        )
        dps_map = self._init_begin(device, config)
        self._lock_dp = dps_map.pop("lock", None)
        self._lock_state_dp = dps_map.pop("lock_state", None)
        self._open_dp = dps_map.pop("open", None)
        self._unlock_fp_dp = dps_map.pop("unlock_fingerprint", None)
        self._unlock_pw_dp = dps_map.pop("unlock_password", None)
        self._unlock_tmppw_dp = dps_map.pop("unlock_temp_pwd", None)
        self._unlock_dynpw_dp = dps_map.pop("unlock_dynamic_pwd", None)
        self._unlock_offlinepw_dp = dps_map.pop("unlock_offline_pwd", None)
        self._unlock_card_dp = dps_map.pop("unlock_card", None)
        self._unlock_app_dp = dps_map.pop("unlock_app", None)
        self._unlock_key_dp = dps_map.pop("unlock_key", None)
        self._unlock_ble_dp = dps_map.pop("unlock_ble", None)
        self._unlock_voice_dp = dps_map.pop("unlock_voice", None)
        self._unlock_face_dp = dps_map.pop("unlock_face", None)
        self._unlock_multi_dp = dps_map.pop("unlock_multi", None)
        self._unlock_ibeacon_dp = dps_map.pop("unlock_ibeacon", None)
        self._req_unlock_dp = dps_map.pop("request_unlock", None)
        self._approve_unlock_dp = dps_map.pop("approve_unlock", None)
        self._code_unlock_dp = dps_map.pop("code_unlock", None)
        self._set_code_dp = dps_map.pop("set_unlock_code", None)
        self._req_intercom_dp = dps_map.pop("request_intercom", None)
        self._approve_intercom_dp = dps_map.pop("approve_intercom", None)
        self._jam_dp = dps_map.pop("jammed", None)
        self._init_end(dps_map)
        if self._open_dp and not self._open_dp.readonly:
            self._attr_supported_features = LockEntityFeature.OPEN
        self._unlock_event_dps = [
            dp
            for dp in (
                self._unlock_card_dp,
                self._unlock_dynpw_dp,
                self._unlock_fp_dp,
                self._unlock_offlinepw_dp,
                self._unlock_pw_dp,
                self._unlock_tmppw_dp,
                self._unlock_app_dp,
                self._unlock_key_dp,
                self._unlock_ble_dp,
                self._unlock_voice_dp,
                self._unlock_face_dp,
                self._unlock_multi_dp,
                self._unlock_ibeacon_dp,
            )
            if dp
        ]
        self._last_unlock_values = {}
        self._unlocked_at = None
        self._last_unlocked_by = None
        self._confirmed_at = None
        self._unlock_requested_at = None
        # the code_unlock action awaiting a reply from the lock
        self._pending_code_action = None
        self._pending_code_at = None
        self._infers_state = lock_infers_state(config)

    @property
    def is_locked(self):
        """Return the a boolean representing whether the lock is locked."""
        lock = None
        if self._lock_state_dp:
            lock = self._lock_state_dp.get_value(self._device)
        if lock is None and self._lock_dp:
            lock = self._lock_dp.get_value(self._device)
        if lock is None and self._infers_state:
            # No lock state available: infer it from recent unlock events.
            lock = self._unlocked_at is None or (
                self._auto_relock
                and monotonic() - self._unlocked_at >= self._unlocked_duration
            )
        return lock

    @property
    def is_unlocking(self):
        """Return whether an unlock is waiting for the lock to confirm it."""
        return (
            self._unlock_requested_at is not None
            and monotonic() - self._unlock_requested_at < self._confirm_timeout
        )

    def _schedule_update(self, delay):
        if self.hass:
            # with a margin, as timers can fire slightly early
            self.hass.loop.call_later(delay + 0.5, self.schedule_update_ha_state)

    def _record_unlock(self, unlocked_by):
        self._unlocked_at = monotonic()
        self._last_unlocked_by = unlocked_by
        self._unlock_requested_at = None
        if self._auto_relock:
            self._schedule_update(self._unlocked_duration)

    def on_receive(self, dps, full_poll):
        """Record new unlock events, used when there is no lock state.

        A status poll can return an unlock dp long after the event, for
        example from a gateway that caches its sub devices' last values,
        so on a full poll only a changed value counts as a new unlock.
        Pushed updates always count, as devices often send the same value
        (such as a member id) for every unlock.
        """
        if not full_poll:
            self._handle_code_unlock_reply(dps)
        for dp in self._unlock_event_dps:
            if dp.id not in dps:
                continue
            value = dp.get_value(self._device)
            previous = self._last_unlock_values.get(dp.id, _NOT_SEEN)
            self._last_unlock_values[dp.id] = value
            if not value:
                continue
            if full_poll and (previous is _NOT_SEEN or value == previous):
                continue
            unlocked_by = self.unlocker_id(dp, self._unlock_sources()[dp])
            if (
                self._confirmed_at is not None
                and monotonic() - self._confirmed_at < self._report_delay
            ):
                # late report of an unlock that was already confirmed
                self._confirmed_at = None
                self._last_unlocked_by = unlocked_by
                continue
            self._record_unlock(unlocked_by)

    def _set_pending_code_action(self, action):
        self._pending_code_action = action
        self._pending_code_at = monotonic()

    def _handle_code_unlock_reply(self, dps):
        """Handle the lock's reply to a code (remote) unlock or lock.

        The reply is a status byte followed by the member id. It arrives as
        soon as the lock acts on the command, usually well before the
        lock reports the unlock event. Replies with no command pending
        come from unlocks through the cloud (the Tuya app).
        """
        if not self._code_unlock_dp or self._code_unlock_dp.id not in dps:
            return
        try:
            reply = b64decode(dps[self._code_unlock_dp.id])
        except Base64Error, TypeError, ValueError:
            return
        if len(reply) != 3:
            return  # not a reply, e.g. an echo of the command
        status = reply[0]
        member = int.from_bytes(reply[1:3], "big")
        action = self._pending_code_action
        self._pending_code_action = None
        if (
            action is not None
            and monotonic() - self._pending_code_at > self._confirm_timeout
        ):
            action = None  # the command never got a reply
        if action == CODE_LOCK:
            if status == CODE_REPLY_SUCCESS:
                self._unlocked_at = None
            else:
                _LOGGER.warning(
                    "%s lock refused to lock, reply code %d",
                    self._config.config_id,
                    status,
                )
        elif status == CODE_REPLY_SUCCESS:
            self._confirmed_at = monotonic()
            self._record_unlock(f"App #{member}")
        elif self._unlock_requested_at is not None:
            _LOGGER.warning(
                "%s lock refused the unlock, reply code %d",
                self._config.config_id,
                status,
            )
            self._unlock_requested_at = None

    @property
    def is_open(self):
        if self._open_dp:
            return self._open_dp.get_value(self._device)

    @property
    def is_jammed(self):
        if self._jam_dp:
            return self._jam_dp.get_value(self._device)

    @property
    def code_format(self):
        """Return the code format of the lock."""
        if self._code_unlock_dp and not self._set_code_dp:
            return r".{8}"
        return None

    def unlocker_id(self, dp, how):
        if dp:
            unlock = dp.get_value(self._device)
            if unlock:
                if unlock is True:
                    return f"{how}"
                else:
                    return f"{how} #{unlock}"

    def _unlock_sources(self):
        return {
            self._unlock_app_dp: "App",
            self._unlock_ble_dp: "Bluetooth",
            self._unlock_card_dp: "Card",
            self._unlock_dynpw_dp: "Dynamic Password",
            self._unlock_fp_dp: "Finger",
            self._unlock_key_dp: "Key",
            self._unlock_offlinepw_dp: "Offline Password",
            self._unlock_pw_dp: "Password",
            self._unlock_tmppw_dp: "Temporary Password",
            self._unlock_voice_dp: "Voice",
            self._unlock_face_dp: "Face",
            self._unlock_multi_dp: "Multifactor",
            self._unlock_ibeacon_dp: "iBeacon",
        }

    @property
    def changed_by(self):
        if self._last_unlocked_by:
            return self._last_unlocked_by
        for dp, desc in self._unlock_sources().items():
            by = self.unlocker_id(dp, desc)
            if by:
                # clear non-persistent dps immediately on reporting, instead
                # of waiting for the next poll, to make the lock more responsive
                # to multiple attempts
                if not dp.persist:
                    self._device._cached_state.pop(dp.id, None)
                return by

    async def async_lock(self, **kwargs):
        """Lock the lock."""
        if self._lock_dp and not self._lock_dp.readonly:
            _LOGGER.info("%s locking", self._config.config_id)
            await self._lock_dp.async_set_value(self._device, True)
        elif self._code_unlock_dp and self._set_code_dp:
            code = "%08d" % randbelow(100000000)
            setting = self.build_code_set_msg(code)
            msg = self.build_code_unlock_msg(
                CODE_LOCK, member_id=7, code=code, source=CODE_SRC_UNKNOWN
            )
            _LOGGER.info("%s locking with random code", self._config.config_id)
            self._set_pending_code_action(CODE_LOCK)
            await self._device.async_set_properties(
                {
                    self._set_code_dp.id: setting,
                    self._code_unlock_dp.id: msg,
                }
            )
        elif self._code_unlock_dp:
            code = kwargs.get("code")
            if not code:
                raise ValueError("Code required to lock")
            msg = self.build_code_unlock_msg(
                CODE_LOCK, member_id=1, code=code, source=CODE_SRC_UNKNOWN
            )
            _LOGGER.info("%s locking with code", self._config.config_id)
            self._set_pending_code_action(CODE_LOCK)
            await self._code_unlock_dp.async_set_value(self._device, msg)
        else:
            raise NotImplementedError()

    async def async_unlock(self, **kwargs):
        """Unlock the lock."""
        if not self._infers_state:
            await self._async_send_unlock(**kwargs)
            return
        # Show "unlocking" until the lock confirms or the timeout expires.
        self._unlock_requested_at = monotonic()
        if self.hass:
            self.async_write_ha_state()
        try:
            await self._async_send_unlock(**kwargs)
        except BaseException:
            self._unlock_requested_at = None
            self._pending_code_action = None
            raise
        self._schedule_update(self._confirm_timeout)

    async def _async_send_unlock(self, **kwargs):
        """Send the unlock command."""
        if self._lock_dp and not self._lock_dp.readonly:
            _LOGGER.info("%s unlocking", self._config.config_id)
            await self._lock_dp.async_set_value(self._device, False)
        elif self._code_unlock_dp and self._set_code_dp:
            code = "%08d" % randbelow(100000000)
            setting = self.build_code_set_msg(code)
            msg = self.build_code_unlock_msg(
                CODE_UNLOCK, member_id=7, code=code, source=CODE_SRC_UNKNOWN
            )
            _LOGGER.info("%s unlocking with random code", self._config.config_id)
            self._set_pending_code_action(CODE_UNLOCK)
            await self._device.async_set_properties(
                {
                    self._set_code_dp.id: setting,
                    self._code_unlock_dp.id: msg,
                }
            )
        elif self._code_unlock_dp:
            code = kwargs.get("code")
            if not code:
                raise ValueError("Code required to unlock")
            msg = self.build_code_unlock_msg(
                CODE_UNLOCK, member_id=1, code=code, source=CODE_SRC_UNKNOWN
            )
            _LOGGER.info("%s unlocking with code", self._config.config_id)
            self._set_pending_code_action(CODE_UNLOCK)
            await self._code_unlock_dp.async_set_value(self._device, msg)
        elif self._approve_unlock_dp:
            if self._req_unlock_dp and not self._req_unlock_dp.get_value(self._device):
                raise TimeoutError()
            _LOGGER.info("%s approving unlock", self._config.config_id)
            await self._approve_unlock_dp.async_set_value(self._device, True)
        elif self._approve_intercom_dp:
            if self._req_intercom_dp and not self._req_intercom_dp.get_value(
                self._device
            ):
                raise TimeoutError()
            _LOGGER.info("%s approving intercom unlock", self._config.config_id)
            await self._approve_intercom_dp.async_set_value(self._device, True)
        else:
            raise NotImplementedError()

    async def async_open(self, **kwargs):
        """Open the door latch."""
        if self._open_dp:
            _LOGGER.info("%s opening", self._config.config_id)
            await self._open_dp.async_set_value(self._device, True)

    def build_code_unlock_msg(self, action, member_id, code, source=CODE_SRC_UNKNOWN):
        """Generate the unlock code message."""
        if len(code) != 8 or not code.isascii():
            raise ValueError("Code must be 8 ASCII characters")
        msg = bytearray()
        msg.append(action)
        msg += member_id.to_bytes(2, "big")
        msg += code.encode("ascii")
        msg += source.to_bytes(2, "big")
        # msg += b"\x00"  # ordinary user (0x01 is admin)
        return b64encode(msg).decode("utf-8")

    def build_code_set_msg(self, code):
        """Generate the set code message."""
        if len(code) != 8 or not code.isascii():
            raise ValueError("Code must be 8 ASCII characters")
        validity = int(time())
        msg = bytearray()
        msg += (7).to_bytes(3, "big")  # valid + member ID
        # start and end times. 5 minute allowance each way for clock drift
        msg += (validity - 300).to_bytes(4, "big")
        msg += (validity + 300).to_bytes(4, "big")
        msg += (1).to_bytes(2, "big")  # usable times
        msg += code.encode("ascii")
        return b64encode(msg).decode("utf-8")
