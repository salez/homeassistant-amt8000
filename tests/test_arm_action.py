"""amt8000.arm in a running Home Assistant. Skipped without the HA test plugin."""
from unittest.mock import AsyncMock, call, patch

import pytest

pytest.importorskip("pytest_homeassistant_custom_component")

from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.amt8000.client import (
    ALL_PARTITIONS,
    Amt8000Client,
    ArmRejected,
    BypassError,
    NoStayZones,
    OpenZones,
)


def _status(*open_zones):
    payload = bytearray(143)
    payload[12] = 0x07  # zones 1-3 enabled
    for number in open_zones:
        payload[38] |= 1 << (number - 1)
    return Amt8000Client._parse_status(bytes(payload))


@pytest.fixture
async def panel(hass, enable_custom_integrations):
    hass.http = AsyncMock()
    entry = MockConfigEntry(
        domain="amt8000", data={"host": "panel", "port": 9009, "password": "1234"}
    )
    entry.add_to_hass(hass)
    client = AsyncMock()
    client.get_status.return_value = _status(1, 2)
    with (
        patch("custom_components.amt8000.Amt8000Client", return_value=client),
        patch("custom_components.amt8000.add_extra_js_url"),
        patch("homeassistant.setup.async_process_deps_reqs"),
        patch("homeassistant.setup._async_process_dependencies", return_value=[]),
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        registry = er.async_get(hass)
        entity_id = registry.async_get_entity_id(
            "alarm_control_panel", "amt8000", f"{entry.entry_id}_panel"
        )
        zone = registry.async_get_entity_id(
            "binary_sensor", "amt8000", f"{entry.entry_id}_zone_1"
        )
        registry.async_update_entity(zone, name="Porta Sala")
        await hass.async_block_till_done()

        async def arm(mode, *bypass):
            result = await hass.services.async_call(
                "amt8000",
                "arm",
                {"entity_id": entity_id, "mode": mode, "bypass_zones": list(bypass)},
                blocking=True,
                return_response=True,
            )
            return result[entity_id]

        yield client, arm
        await hass.config_entries.async_unload(entry.entry_id)


async def test_away_lists_open_zones_without_touching_the_panel(panel):
    client, arm = panel
    result = await arm("away")
    assert result["armed"] is False
    assert result["open_zones"] == [
        {"number": 1, "name": "Porta Sala"},
        {"number": 2, "name": "Zone 2"},
    ]
    client.bypass_zones.assert_not_awaited()
    client.arm_partition.assert_not_awaited()


async def test_away_confirmed_bypasses_then_arms(panel):
    client, arm = panel
    assert (await arm("away", 1, 2))["armed"] is True
    client.bypass_zones.assert_awaited_once_with([0, 1])
    client.arm_partition.assert_awaited_once_with(ALL_PARTITIONS)


async def test_zone_opened_after_the_question_asks_again(panel):
    client, arm = panel
    client.get_status.return_value = _status(1, 2, 3)
    result = await arm("away", 1, 2)
    assert [zone["number"] for zone in result["open_zones"]] == [1, 2, 3]
    client.bypass_zones.assert_not_awaited()


async def test_zone_closed_after_the_question_is_not_bypassed(panel):
    client, arm = panel
    client.get_status.return_value = _status(2)
    assert (await arm("away", 1, 2))["armed"] is True
    client.bypass_zones.assert_awaited_once_with([1])


async def test_night_arms_with_open_zones_the_panel_accepts(panel):
    client, arm = panel
    assert (await arm("night"))["armed"] is True
    client.arm_partition_stay.assert_awaited_once_with(ALL_PARTITIONS)
    client.bypass_zones.assert_not_awaited()


async def test_night_refused_lists_zones_then_arms_when_confirmed(panel):
    client, arm = panel
    client.arm_partition_stay.side_effect = [OpenZones(), None]
    assert (await arm("night"))["armed"] is False
    client.bypass_zones.assert_not_awaited()
    assert (await arm("night", 1, 2))["armed"] is True
    client.bypass_zones.assert_awaited_once_with([0, 1])


@pytest.mark.parametrize("error", [ArmRejected("x"), NoStayZones(), OpenZones()])
async def test_bypass_is_undone_when_the_panel_refuses(panel, error):
    client, arm = panel
    client.arm_partition_stay.side_effect = error
    if isinstance(error, OpenZones):
        assert (await arm("night", 1, 2))["armed"] is False
    else:
        with pytest.raises(HomeAssistantError):
            await arm("night", 1, 2)
    assert client.bypass_zones.await_args_list == [call([0, 1]), call([0, 1], enabled=False)]


async def test_failed_undo_names_the_zones(panel):
    client, arm = panel
    client.arm_partition.side_effect = ArmRejected("x")
    client.bypass_zones.side_effect = [None, BypassError()]
    with pytest.raises(HomeAssistantError, match="1, 2"):
        await arm("away", 1, 2)
