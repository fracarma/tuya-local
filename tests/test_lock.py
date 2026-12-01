"""Tests for the lock entity."""

from unittest.mock import AsyncMock, Mock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_local.const import (
    CONF_DEVICE_ID,
    CONF_LOCK_AUTO_RELOCK,
    CONF_LOCK_CONFIRM_TIMEOUT,
    CONF_LOCK_REPORT_DELAY,
    CONF_LOCK_UNLOCKED_DURATION,
    CONF_PROTOCOL_VERSION,
    CONF_TYPE,
    DEFAULT_LOCK_CONFIRM_TIMEOUT,
    DEFAULT_LOCK_UNLOCKED_DURATION,
    DOMAIN,
)
from custom_components.tuya_local.helpers.device_config import get_config
from custom_components.tuya_local.lock import (
    TuyaLocalLock,
    async_setup_entry,
    lock_infers_state,
)

from .helpers import mock_device


@pytest.mark.asyncio
async def test_init_entry(hass):
    """Test the initialisation."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_TYPE: "goldair_gpph_heater",
            CONF_DEVICE_ID: "dummy",
            CONF_PROTOCOL_VERSION: "auto",
        },
    )
    # although async, the async_add_entities function passed to
    # async_setup_entry is called truly asynchronously. If we use
    # AsyncMock, it expects us to await the result.
    m_add_entities = Mock()
    m_device = AsyncMock()

    hass.data[DOMAIN] = {}
    hass.data[DOMAIN]["dummy"] = {}
    hass.data[DOMAIN]["dummy"]["device"] = m_device

    await async_setup_entry(hass, entry, m_add_entities)
    assert type(hass.data[DOMAIN]["dummy"]["lock_child_lock"]) is TuyaLocalLock
    m_add_entities.assert_called_once()


@pytest.mark.asyncio
async def test_init_entry_fails_if_device_has_no_lock(hass):
    """Test initialisation when device has no matching entity"""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_TYPE: "smartplugv1",
            CONF_DEVICE_ID: "dummy",
            CONF_PROTOCOL_VERSION: "auto",
        },
    )
    # although async, the async_add_entities function passed to
    # async_setup_entry is called truly asynchronously. If we use
    # AsyncMock, it expects us to await the result.
    m_add_entities = Mock()
    m_device = AsyncMock()

    hass.data[DOMAIN] = {}
    hass.data[DOMAIN]["dummy"] = {}
    hass.data[DOMAIN]["dummy"]["device"] = m_device
    try:
        await async_setup_entry(hass, entry, m_add_entities)
        assert False
    except ValueError:
        pass
    m_add_entities.assert_not_called()


@pytest.mark.asyncio
async def test_init_entry_fails_if_config_is_missing(hass):
    """Test initialisation when device has no matching entity"""
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            CONF_TYPE: "non_existing",
            CONF_DEVICE_ID: "dummy",
            CONF_PROTOCOL_VERSION: "auto",
        },
    )
    # although async, the async_add_entities function passed to
    # async_setup_entry is called truly asynchronously. If we use
    # AsyncMock, it expects us to await the result.
    m_add_entities = Mock()
    m_device = AsyncMock()

    hass.data[DOMAIN] = {}
    hass.data[DOMAIN]["dummy"] = {}
    hass.data[DOMAIN]["dummy"]["device"] = m_device
    try:
        await async_setup_entry(hass, entry, m_add_entities)
        assert False
    except ValueError:
        pass
    m_add_entities.assert_not_called()


OTU_DPS = {"9": "high", "12": 168, "21": "wrong_finger", "62": 1}


def _make_lock(mocker, config_name, dps, options=None):
    """Create a lock entity from a device config."""
    config = get_config(config_name)
    entity_config = next(e for e in config.all_entities() if e.entity == "lock")
    return TuyaLocalLock(mock_device(dps, mocker), entity_config, options)


def test_event_only_lock_ignores_unlocks_repeated_by_polls(mocker):
    """A gateway returns the last unlock values in every status poll."""
    clock = mocker.patch("custom_components.tuya_local.lock.monotonic")
    clock.return_value = 1000
    dps = dict(OTU_DPS)
    lock = _make_lock(mocker, "otu_r1o1_lock", dps)

    lock.on_receive(dps, True)
    assert lock.is_locked is True

    clock.return_value = 1100
    lock.on_receive(dps, True)
    assert lock.is_locked is True


def test_event_only_lock_unlocks_then_relatches(mocker):
    """A pushed unlock event shows unlocked until the lock relatches."""
    clock = mocker.patch("custom_components.tuya_local.lock.monotonic")
    clock.return_value = 1000
    dps = dict(OTU_DPS)
    lock = _make_lock(mocker, "otu_r1o1_lock", dps)
    lock.hass = Mock()
    lock.on_receive(dps, True)

    # the same value as before is a new unlock when pushed by the device
    lock.on_receive({"62": 1}, False)
    assert lock.is_locked is False
    lock.hass.loop.call_later.assert_called_once()
    assert lock.hass.loop.call_later.call_args.args[0] > DEFAULT_LOCK_UNLOCKED_DURATION

    clock.return_value = 1000 + DEFAULT_LOCK_UNLOCKED_DURATION - 1
    assert lock.is_locked is False
    clock.return_value = 1000 + DEFAULT_LOCK_UNLOCKED_DURATION
    assert lock.is_locked is True


def test_event_only_lock_unlocks_on_changed_poll_value(mocker):
    """A changed unlock value in a poll is a new event (poll only mode)."""
    clock = mocker.patch("custom_components.tuya_local.lock.monotonic")
    clock.return_value = 1000
    dps = dict(OTU_DPS)
    lock = _make_lock(mocker, "otu_r1o1_lock", dps)
    lock.on_receive(dps, True)

    dps["12"] = 169
    lock.on_receive(dps, True)
    assert lock.is_locked is False
    assert lock.changed_by == "Finger #169"


def test_lock_state_dp_takes_precedence_over_unlock_events(mocker):
    """Locks reporting their state are not affected by unlock events."""
    mocker.patch("custom_components.tuya_local.lock.monotonic", return_value=1000)
    dps = {"47": False, "19": 1}
    lock = _make_lock(mocker, "ble_kb150a_lock", dps)
    lock.on_receive(dps, True)
    lock.on_receive({"19": 1}, False)
    assert lock.is_locked is True

    dps["47"] = True
    assert lock.is_locked is False


def _make_unlockable_otu_lock(mocker, clock, options=None):
    """Create an O'TU lock that is set up to send unlock commands."""
    dps = dict(OTU_DPS)
    lock = _make_lock(mocker, "otu_r1o1_lock", dps, options)
    lock._device.async_set_properties = AsyncMock()
    lock.hass = Mock()
    lock.async_write_ha_state = Mock()
    lock.on_receive(dps, True)
    return lock


@pytest.mark.asyncio
async def test_event_only_lock_unlocking_until_reply_confirms(mocker):
    """Unlock shows unlocking until the lock replies on code_unlock."""
    clock = mocker.patch("custom_components.tuya_local.lock.monotonic")
    clock.return_value = 1000
    lock = _make_unlockable_otu_lock(mocker, clock)

    await lock.async_unlock()
    lock._device.async_set_properties.assert_awaited_once()
    lock.async_write_ha_state.assert_called_once()
    assert lock.is_unlocking is True

    clock.return_value = 1002
    lock.on_receive({"61": "AAAB"}, False)  # success, member 1
    assert lock.is_unlocking is False
    assert lock.is_locked is False
    assert lock.changed_by == "App #1"

    # the lock reports the same unlock as an event after relatching
    clock.return_value = 1002 + DEFAULT_LOCK_UNLOCKED_DURATION + 2
    lock.on_receive({"62": 1}, False)
    assert lock.is_locked is True
    assert lock.changed_by == "App #1"


@pytest.mark.asyncio
async def test_event_only_lock_unlock_refused(mocker):
    """A failure reply ends the unlocking state without unlocking."""
    clock = mocker.patch("custom_components.tuya_local.lock.monotonic")
    clock.return_value = 1000
    lock = _make_unlockable_otu_lock(mocker, clock)

    await lock.async_unlock()
    lock.on_receive({"61": "AQAB"}, False)  # failure, member 1
    assert lock.is_unlocking is False
    assert lock.is_locked is True


@pytest.mark.asyncio
async def test_event_only_lock_unlocking_times_out(mocker):
    """Without a confirmation the unlocking state expires."""
    clock = mocker.patch("custom_components.tuya_local.lock.monotonic")
    clock.return_value = 1000
    lock = _make_unlockable_otu_lock(mocker, clock)

    await lock.async_unlock()
    assert lock.hass.loop.call_later.call_args.args[0] > DEFAULT_LOCK_CONFIRM_TIMEOUT

    clock.return_value = 1000 + DEFAULT_LOCK_CONFIRM_TIMEOUT
    assert lock.is_unlocking is False
    assert lock.is_locked is True


def test_lock_infers_state():
    """Only locks without a lock or lock_state dp infer their state."""

    def lock_config(name):
        cfg = get_config(name)
        return next(e for e in cfg.all_entities() if e.entity == "lock")

    assert lock_infers_state(lock_config("otu_r1o1_lock"))
    assert not lock_infers_state(lock_config("ble_kb150a_lock"))


@pytest.mark.asyncio
async def test_event_only_lock_uses_configured_durations(mocker):
    """The unlocked duration and confirmation timeout are configurable."""
    clock = mocker.patch("custom_components.tuya_local.lock.monotonic")
    clock.return_value = 1000
    lock = _make_unlockable_otu_lock(
        mocker,
        clock,
        {CONF_LOCK_UNLOCKED_DURATION: 3, CONF_LOCK_CONFIRM_TIMEOUT: 5},
    )

    await lock.async_unlock()
    clock.return_value = 1005
    assert lock.is_unlocking is False

    lock.on_receive({"62": 1}, False)
    clock.return_value = 1007
    assert lock.is_locked is False
    clock.return_value = 1008
    assert lock.is_locked is True


@pytest.mark.asyncio
async def test_event_only_lock_report_delay_is_configurable(mocker):
    """An event after the report delay is a new unlock, not a late report."""
    clock = mocker.patch("custom_components.tuya_local.lock.monotonic")
    clock.return_value = 1000
    lock = _make_unlockable_otu_lock(mocker, clock, {CONF_LOCK_REPORT_DELAY: 5})

    await lock.async_unlock()
    lock.on_receive({"61": "AAAB"}, False)
    clock.return_value = 1012
    lock.on_receive({"62": 1}, False)
    assert lock.is_locked is False


@pytest.mark.asyncio
async def test_event_only_lock_without_auto_relock_stays_unlocked(mocker):
    """With auto relock off the lock stays unlocked until it is locked."""
    clock = mocker.patch("custom_components.tuya_local.lock.monotonic")
    clock.return_value = 1000
    lock = _make_unlockable_otu_lock(mocker, clock, {CONF_LOCK_AUTO_RELOCK: False})

    lock.on_receive({"62": 1}, False)
    clock.return_value = 5000
    assert lock.is_locked is False
    lock.hass.loop.call_later.assert_not_called()

    await lock.async_lock()
    assert lock.is_locked is False  # until the lock confirms
    lock.on_receive({"61": "AAAH"}, False)  # success, member 7
    assert lock.is_locked is True


@pytest.mark.asyncio
async def test_event_only_lock_reply_to_lock_is_not_an_unlock(mocker):
    """The lock replies to a code lock command the same way as to unlock."""
    clock = mocker.patch("custom_components.tuya_local.lock.monotonic")
    clock.return_value = 1000
    lock = _make_unlockable_otu_lock(mocker, clock)

    await lock.async_lock()
    lock.on_receive({"61": "AAAH"}, False)
    assert lock.is_locked is True
    assert lock.is_unlocking is False

    # without a pending command a reply is an unlock through the cloud
    lock.on_receive({"61": "AAAB"}, False)
    assert lock.is_locked is False
