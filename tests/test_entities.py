"""Entity tests. Need Home Assistant installed; skipped without it."""
import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

pytest.importorskip("homeassistant")

from homeassistant.components.alarm_control_panel import AlarmControlPanelState as State

from custom_components.amt8000.alarm_control_panel import (
    Amt8000Panel,
    Amt8000PartitionPanel,
)
from custom_components.amt8000.client import ALL_PARTITIONS, Amt8000Client, OpenZones
from custom_components.amt8000.coordinator import Amt8000Coordinator
from custom_components.amt8000.event import Amt8000AlarmEvent

DISARMED, PARTIAL, ARMED = 0x00, 0x20, 0x60
ZONES_FIRING = 0x08


def _status(global_byte=DISARMED, partitions=None, open_zone=False):
    payload = bytearray(143)
    payload[12] = 0x01
    payload[20] = global_byte
    payload[38] = 0x01 if open_zone else 0x00
    for index, value in (partitions or {}).items():
        payload[21 + index] = value
    return Amt8000Client._parse_status(bytes(payload))


def _build(status, cls=Amt8000Panel, *args, allow_bypass=False):
    coordinator = MagicMock(data=status, allow_open_zone_bypass=allow_bypass)
    coordinator.async_request_refresh = AsyncMock()
    coordinator.client = AsyncMock()
    entry = SimpleNamespace(entry_id="e", data={"host": "panel", "port": 9009})
    entity = cls(coordinator, *args, entry)
    entity.hass = MagicMock()
    entity.hass.services.async_call = AsyncMock()
    return entity


@pytest.mark.parametrize("aggregate", [None, 0x80])
@pytest.mark.parametrize(
    ("global_byte", "expected"),
    [
        (DISARMED, State.DISARMED),
        (PARTIAL, State.ARMED_NIGHT),
        (ARMED, State.ARMED_AWAY),
        (ARMED | ZONES_FIRING, State.TRIGGERED),
        (0x40, None),
    ],
)
def test_panel_state_without_partitions(global_byte, expected, aggregate):
    partitions = {} if aggregate is None else {0: aggregate}
    assert _build(_status(global_byte, partitions)).alarm_state == expected


def test_panel_state_without_partitions_uses_aggregate_bits():
    assert _build(_status(ARMED, {0: 0xC1})).alarm_state == State.ARMED_NIGHT
    assert _build(_status(ARMED, {0: 0x85})).alarm_state == State.TRIGGERED


def test_panel_state_with_partitions_is_unchanged():
    cases = [
        ({1: 0x80, 2: 0x80}, State.DISARMED),
        ({1: 0x81, 2: 0x81}, State.ARMED_AWAY),
        ({1: 0xC1, 2: 0xC1}, State.ARMED_NIGHT),
        ({1: 0x81, 2: 0x80}, State.ARMED_HOME),
        ({1: 0x85, 2: 0x80}, State.TRIGGERED),
    ]
    for partitions, expected in cases:
        assert _build(_status(ARMED, partitions)).alarm_state == expected


def test_panel_state_without_data_is_unknown():
    assert _build(None).alarm_state is None


@pytest.mark.parametrize(
    ("cls", "args", "target"),
    [(Amt8000Panel, (), ALL_PARTITIONS), (Amt8000PartitionPanel, (1,), 1)],
)
def test_open_zone_blocks_away_but_not_night(cls, args, target):
    entity = _build(_status(partitions={1: 0x80}, open_zone=True), cls, *args)
    client = entity.coordinator.client

    asyncio.run(entity.async_alarm_arm_night())
    client.arm_partition_stay.assert_awaited_once_with(target)
    client.bypass_zones.assert_not_awaited()

    asyncio.run(entity.async_alarm_arm_away())
    client.arm_partition.assert_not_awaited()
    client.bypass_zones.assert_not_awaited()


@pytest.mark.parametrize("allow_bypass", [False, True])
def test_night_refused_by_panel_follows_bypass_policy(allow_bypass):
    entity = _build(_status(open_zone=True), allow_bypass=allow_bypass)
    client = entity.coordinator.client
    client.arm_partition_stay.side_effect = [OpenZones(), None]

    asyncio.run(entity.async_alarm_arm_night())

    assert client.arm_partition_stay.await_count == (2 if allow_bypass else 1)
    assert client.bypass_zones.await_count == (1 if allow_bypass else 0)
    if not allow_bypass:
        call = entity.hass.services.async_call.await_args
        assert call.args[1] == "create"
        assert "Zona 1" in call.args[2]["message"]


def test_alarm_event_fires_without_partitions():
    entity = _build(_status(ARMED), Amt8000AlarmEvent)
    entity._trigger_event = MagicMock()
    entity.async_write_ha_state = MagicMock()
    entity._handle_coordinator_update()
    entity._trigger_event.assert_not_called()

    entity.coordinator.data = _status(ARMED | ZONES_FIRING)
    entity._handle_coordinator_update()
    entity._handle_coordinator_update()
    entity._trigger_event.assert_called_once()


def test_bus_event_fires_once_without_partitions():
    firing = _status(ARMED | ZONES_FIRING)
    fake = MagicMock(_prev_firing=False)
    fake.client.get_status = AsyncMock(return_value=firing)
    for _ in range(2):
        asyncio.run(Amt8000Coordinator._async_update_data(fake))
    fake.hass.bus.async_fire.assert_called_once()
