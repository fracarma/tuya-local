"""Tests for the lock entity."""

from unittest.mock import AsyncMock, Mock

import pytest
from pytest_homeassistant.common import MockConfigEntry

from custom_components.tuya_local.const import (
    CONF_DEVICE_ID,
    CONF_PROTOCOL_VERSION,
    CONF_TYPE,
    DOMAIN,
)
from custom_components.tuya_local.helpers.device_config import get_config
from custom_components.tuya_local.lock import (
    UNLOCK_EVENT_DURATION,
    TuyaLocalLock,
    async_setup_entry,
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


def _make_lock(mocker, config_name, dps):
    """Create a lock entity from a device config."""
    config = get_config(config_name)
    entity_config = next(e for e in config.all_entities() if e.entity == "lock")
    return TuyaLocalLock(mock_device(dps, mocker), entity_config)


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
    assert lock.hass.loop.call_later.call_args.args[0] > UNLOCK_EVENT_DURATION

    clock.return_value = 1000 + UNLOCK_EVENT_DURATION - 1
    assert lock.is_locked is False
    clock.return_value = 1000 + UNLOCK_EVENT_DURATION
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
