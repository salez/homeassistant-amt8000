"""Alarm control panel entities — one per user partition (1-N)."""
from __future__ import annotations

from homeassistant.components.persistent_notification import (
    DOMAIN as PERSISTENT_NOTIFICATION_DOMAIN,
)
from homeassistant.components.alarm_control_panel import (
    AlarmControlPanelEntity,
    AlarmControlPanelEntityFeature,
    AlarmControlPanelState,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import CONF_HOST, CONF_PORT
from homeassistant.core import HomeAssistant, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import entity_platform, entity_registry as er
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .client import (
    ALL_PARTITIONS,
    ArmRejected,
    BypassError,
    CannotConnect,
    InvalidAuth,
    NoStayZones,
    OpenZones,
)
from .const import AGGREGATE_PARTITION_IDX, DOMAIN, SERVICE_ARM
from .coordinator import Amt8000Coordinator

import logging

import voluptuous as vol

_LOGGER = logging.getLogger(__name__)


def _open_zones(coordinator: Amt8000Coordinator) -> list:
    return [zone for zone in coordinator.data.zones if zone.open and not zone.bypassed]


async def _notify_open_zones(
    entity: CoordinatorEntity[Amt8000Coordinator],
    partition_idx: int,
    zones: list,
    message: str,
    *,
    title: str = "Zonas abertas",
) -> None:
    zone_names = ", ".join(f"Zona {zone.number}" for zone in zones)
    await entity.hass.services.async_call(
        PERSISTENT_NOTIFICATION_DOMAIN,
        "create",
        {
            "title": title,
            "message": f"{message}\n\n{zone_names}",
            "notification_id": f"{DOMAIN}_open_zones_{entity._entry.entry_id}_{partition_idx}",
        },
    )


async def _notify_no_stay_zones(
    entity: CoordinatorEntity[Amt8000Coordinator], partition_idx: int
) -> None:
    await entity.hass.services.async_call(
        PERSISTENT_NOTIFICATION_DOMAIN,
        "create",
        {
            "title": "Modo noturno",
            "message": (
                "O modo noturno foi recusado. Nenhuma zona da partição está "
                "configurada como zona stay (perímetro)."
            ),
            "notification_id": f"{DOMAIN}_no_stay_zones_{entity._entry.entry_id}_{partition_idx}",
        },
    )


async def _dismiss_no_stay_notification(
    entity: CoordinatorEntity[Amt8000Coordinator], partition_idx: int
) -> None:
    await entity.hass.services.async_call(
        PERSISTENT_NOTIFICATION_DOMAIN,
        "dismiss",
        {
            "notification_id": f"{DOMAIN}_no_stay_zones_{entity._entry.entry_id}_{partition_idx}",
        },
    )


async def _dismiss_open_zone_notification(
    entity: CoordinatorEntity[Amt8000Coordinator], partition_idx: int
) -> None:
    await entity.hass.services.async_call(
        PERSISTENT_NOTIFICATION_DOMAIN,
        "dismiss",
        {
            "notification_id": f"{DOMAIN}_open_zones_{entity._entry.entry_id}_{partition_idx}",
        },
    )


async def _arm_with_open_zone_policy(
    entity: CoordinatorEntity[Amt8000Coordinator],
    partition_idx: int,
    zones: list | None = None,
    *,
    stay: bool = False,
) -> None:
    zones = _open_zones(entity.coordinator) if zones is None else zones
    title = "Modo noturno" if stay else "Zonas abertas"
    if not zones:
        message = (
            "O modo noturno foi recusado. Há zona aberta no perímetro, mas o último status não as identificou."
            if stay
            else "A central recusou o arme por zona aberta, mas o último status não as identificou."
        )
        await _notify_open_zones(entity, partition_idx, [], message, title=title)
        return

    if not entity.coordinator.allow_open_zone_bypass:
        message = (
            "O modo noturno foi recusado. Há zona aberta no perímetro. "
            "A lista mostra todas as zonas abertas, inclusive as internas. "
            "Ative 'Allow Open Zone Bypass' para permitir o bypass automático."
            if stay
            else "O arme foi bloqueado. Ative 'Allow Open Zone Bypass' para permitir o bypass automático."
        )
        await _notify_open_zones(entity, partition_idx, zones, message, title=title)
        return

    try:
        await entity.coordinator.client.bypass_zones([zone.number - 1 for zone in zones])
        if stay:
            await entity.coordinator.client.arm_partition_stay(partition_idx)
        else:
            await entity.coordinator.client.arm_partition(partition_idx)
    except BypassError as exc:
        _LOGGER.warning("Automatic open-zone bypass was rejected: %s", exc)
        await _notify_open_zones(
            entity,
            partition_idx,
            zones,
            "O bypass automático foi recusado pela central.",
            title=title,
        )
        return
    except OpenZones:
        _LOGGER.warning("The panel still reports open zones after automatic bypass")
        message = (
            "O modo noturno foi recusado. A central ainda identificou zonas abertas após o bypass."
            if stay
            else "A central ainda identificou zonas abertas após o bypass."
        )
        await _notify_open_zones(entity, partition_idx, zones, message, title=title)
        return
    except NoStayZones:
        _LOGGER.warning("Night arm rejected: partition has no stay zones")
        await _notify_no_stay_zones(entity, partition_idx)
        return
    except Exception:
        _LOGGER.exception("Unexpected error during automatic open-zone bypass")
        await _notify_open_zones(
            entity,
            partition_idx,
            zones,
            "Não foi possível concluir o bypass automático. Consulte os logs.",
            title=title,
        )
        return

    await _dismiss_open_zone_notification(entity, partition_idx)
    if stay:
        await _dismiss_no_stay_notification(entity, partition_idx)
    await entity.coordinator.async_request_refresh()


async def async_setup_entry(
    hass: HomeAssistant, entry: ConfigEntry, async_add_entities: AddEntitiesCallback
) -> None:
    coordinator: Amt8000Coordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[AlarmControlPanelEntity] = [
        Amt8000PartitionPanel(coordinator, p.index, entry)
        for p in coordinator.data.partitions
        if p.index != AGGREGATE_PARTITION_IDX
    ]
    entities.append(Amt8000Panel(coordinator, entry))
    async_add_entities(entities)

    entity_platform.async_get_current_platform().async_register_entity_service(
        SERVICE_ARM,
        {
            vol.Required("mode"): vol.In(["away", "night"]),
            vol.Optional("bypass_zones", default=[]): vol.All(
                cv.ensure_list, [vol.All(vol.Coerce(int), vol.Range(min=1, max=56))]
            ),
        },
        "async_arm_with_bypass",
        supports_response=SupportsResponse.OPTIONAL,
    )


def _device_info(entry: ConfigEntry) -> DeviceInfo:
    return DeviceInfo(
        identifiers={(DOMAIN, f"{entry.data[CONF_HOST]}:{entry.data[CONF_PORT]}")},
        name="Intelbras AMT 8000",
        manufacturer="Intelbras",
        model="AMT 8000",
    )


class _ArmWithBypassMixin:
    """Arm action that reports open zones, so the caller can confirm the bypass."""

    _target: int

    def _describe_zones(self, zones: list) -> list[dict]:
        """Number and name of each zone, using the name the user gave its sensor."""
        registry = er.async_get(self.hass)
        described = []
        for zone in zones:
            entity_id = registry.async_get_entity_id(
                "binary_sensor", DOMAIN, f"{self._entry.entry_id}_zone_{zone.number}"
            )
            sensor = registry.async_get(entity_id) if entity_id else None
            described.append(
                {
                    "number": zone.number,
                    "name": (sensor and (sensor.name or sensor.original_name))
                    or f"Zona {zone.number}",
                }
            )
        return described

    async def _undo_bypass(self, indexes: list[int]) -> None:
        try:
            await self.coordinator.client.bypass_zones(indexes, enabled=False)
        except Exception as exc:
            numbers = ", ".join(str(index + 1) for index in indexes)
            _LOGGER.exception("Could not restore zones %s after a refused arm", numbers)
            raise HomeAssistantError(
                "O alarme não foi armado e os setores podem ter ficado anulados: "
                f"{numbers}. Confira antes de armar de novo."
            ) from exc

    async def async_arm_with_bypass(self, mode: str, bypass_zones: list[int]) -> dict:
        """Arm, bypassing only the open zones the caller listed.

        If other open zones prevent arming, nothing stays bypassed and the
        response lists every open zone.
        """
        stay = mode == "night"
        coordinator = self.coordinator
        await coordinator.async_refresh()
        if not coordinator.last_update_success or not coordinator.data:
            raise HomeAssistantError("Sem resposta da central. O alarme não foi armado.")

        zones = _open_zones(coordinator)
        refused = {"armed": False, "open_zones": self._describe_zones(zones)}
        # Night: only the panel knows which zones are stay zones, so it decides.
        if not stay and any(zone.number not in bypass_zones for zone in zones):
            return refused

        indexes = [zone.number - 1 for zone in zones if zone.number in bypass_zones]
        client = coordinator.client
        try:
            if indexes:
                await client.bypass_zones(indexes)
            if stay:
                await client.arm_partition_stay(self._target)
            else:
                await client.arm_partition(self._target)
        except Exception as exc:
            if indexes:
                await self._undo_bypass(indexes)
            await coordinator.async_request_refresh()
            if isinstance(exc, OpenZones):
                return refused
            raise _arm_error(exc) from exc

        await coordinator.async_request_refresh()
        return {"armed": True, "open_zones": []}


def _arm_error(exc: Exception) -> Exception:
    """User-facing error for a failed arm. Unknown exceptions pass through."""
    if isinstance(exc, NoStayZones):
        return HomeAssistantError(
            "A central recusou o noturno: nenhum setor está configurado para o modo Parcial."
        )
    if isinstance(exc, BypassError):
        return HomeAssistantError("A central recusou anular os setores abertos.")
    if isinstance(exc, ArmRejected):
        return HomeAssistantError(f"A central recusou armar ({exc}).")
    if isinstance(exc, (CannotConnect, InvalidAuth)):
        return HomeAssistantError("Falha na comunicação com a central ao armar.")
    return exc


class Amt8000PartitionPanel(
    _ArmWithBypassMixin, CoordinatorEntity[Amt8000Coordinator], AlarmControlPanelEntity
):
    """Arms away, arms night (stay) and disarms one user partition."""

    _attr_has_entity_name = True
    _attr_translation_key = "partition"
    _attr_supported_features = (
        AlarmControlPanelEntityFeature.ARM_AWAY
        | AlarmControlPanelEntityFeature.ARM_NIGHT
    )
    _attr_code_arm_required = False
    _attr_code_disarm_required = False

    def __init__(
        self, coordinator: Amt8000Coordinator, partition_idx: int, entry: ConfigEntry
    ) -> None:
        super().__init__(coordinator)
        self._partition_idx = partition_idx
        self._target = partition_idx
        self._entry = entry
        # User-visible partition number: skip the aggregate at index 0
        self._attr_unique_id = f"{entry.entry_id}_partition_{partition_idx}"
        self._attr_name = f"Partition {partition_idx}"
        self._attr_device_info = _device_info(entry)

    def _partition(self):
        if not self.coordinator.data:
            return None
        for p in self.coordinator.data.partitions:
            if p.index == self._partition_idx:
                return p
        return None

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        p = self._partition()
        if p is None:
            return None
        if p.firing:
            return AlarmControlPanelState.TRIGGERED
        if p.stay:
            return AlarmControlPanelState.ARMED_NIGHT
        if p.armed:
            return AlarmControlPanelState.ARMED_AWAY
        return AlarmControlPanelState.DISARMED

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        await self._arm(stay=False)

    async def async_alarm_arm_night(self, code: str | None = None) -> None:
        await self._arm(stay=True)

    async def _arm(self, stay: bool) -> None:
        zones = _open_zones(self.coordinator)
        # Night: the status does not say which zones are stay zones, so an open
        # interior zone must not block here. The panel decides (NACK 0x27).
        if zones and not stay:
            await _arm_with_open_zone_policy(self, self._partition_idx, zones)
            return

        try:
            if stay:
                await self.coordinator.client.arm_partition_stay(self._partition_idx)
            else:
                await self.coordinator.client.arm_partition(self._partition_idx)
        except OpenZones:
            _LOGGER.warning(
                "Partition %d: %s blocked — open zones",
                self._partition_idx,
                "night arm" if stay else "arm",
            )
            await self.coordinator.async_request_refresh()
            await _arm_with_open_zone_policy(self, self._partition_idx, stay=stay)
            return
        except ArmRejected as exc:
            raise _arm_error(exc) from exc
        except NoStayZones:
            _LOGGER.warning(
                "Partition %d: night arm rejected — no stay zones", self._partition_idx
            )
            await _notify_no_stay_zones(self, self._partition_idx)
            await self.coordinator.async_request_refresh()
            return
        if stay:
            await _dismiss_no_stay_notification(self, self._partition_idx)
        await self.coordinator.async_request_refresh()

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        await self.coordinator.client.disarm_partition(self._partition_idx)
        await self.coordinator.async_request_refresh()


class Amt8000Panel(
    _ArmWithBypassMixin, CoordinatorEntity[Amt8000Coordinator], AlarmControlPanelEntity
):
    """Arms away, arms night (stay) and disarms every user partition (0xFF)."""

    _target = ALL_PARTITIONS

    _attr_has_entity_name = True
    _attr_translation_key = "panel"
    _attr_supported_features = (
        AlarmControlPanelEntityFeature.ARM_AWAY
        | AlarmControlPanelEntityFeature.ARM_NIGHT
    )
    _attr_code_arm_required = False
    _attr_code_disarm_required = False

    def __init__(self, coordinator: Amt8000Coordinator, entry: ConfigEntry) -> None:
        super().__init__(coordinator)
        self._entry = entry
        self._attr_unique_id = f"{entry.entry_id}_panel"
        self._attr_name = "Panel"
        self._attr_device_info = _device_info(entry)

    def _unpartitioned_state(self) -> AlarmControlPanelState | None:
        """State from the global byte, for panels with partitioning disabled."""
        status = self.coordinator.data
        if status.firing:
            return AlarmControlPanelState.TRIGGERED
        if status.state == "DISARMED":
            return AlarmControlPanelState.DISARMED
        aggregate = status.aggregate_partition
        if status.state == "PARTIAL" or (aggregate and aggregate.stay):
            return AlarmControlPanelState.ARMED_NIGHT
        if status.state == "ARMED":
            return AlarmControlPanelState.ARMED_AWAY
        return None

    @property
    def alarm_state(self) -> AlarmControlPanelState | None:
        if not self.coordinator.data:
            return None
        parts = self.coordinator.data.user_partitions
        if not parts:
            return self._unpartitioned_state()
        if any(p.firing for p in parts):
            return AlarmControlPanelState.TRIGGERED
        if all(p.stay for p in parts):
            return AlarmControlPanelState.ARMED_NIGHT
        if all(p.armed and not p.stay for p in parts):
            return AlarmControlPanelState.ARMED_AWAY
        if any(p.armed or p.stay for p in parts):
            return AlarmControlPanelState.ARMED_HOME
        return AlarmControlPanelState.DISARMED

    @property
    def extra_state_attributes(self) -> dict:
        status = self.coordinator.data
        if status is None:
            return {}
        return {
            "battery": status.battery,
            "tamper": status.tamper,
            "model": f"0x{status.model:02X}",
            "firmware": status.version,
            "bypassed_zones": self._describe_zones(
                [zone for zone in status.zones if zone.bypassed]
            ),
        }

    async def async_alarm_arm_away(self, code: str | None = None) -> None:
        await self._arm(stay=False)

    async def async_alarm_arm_night(self, code: str | None = None) -> None:
        await self._arm(stay=True)

    async def _arm(self, stay: bool) -> None:
        zones = _open_zones(self.coordinator)
        # Night: the status does not say which zones are stay zones, so an open
        # interior zone must not block here. The panel decides (NACK 0x27).
        if zones and not stay:
            await _arm_with_open_zone_policy(self, ALL_PARTITIONS, zones)
            return

        try:
            if stay:
                await self.coordinator.client.arm_partition_stay(ALL_PARTITIONS)
            else:
                await self.coordinator.client.arm_partition(ALL_PARTITIONS)
        except OpenZones:
            _LOGGER.warning("Panel %s blocked — open zones", "night arm" if stay else "arm")
            await self.coordinator.async_request_refresh()
            await _arm_with_open_zone_policy(self, ALL_PARTITIONS, stay=stay)
            return
        except ArmRejected as exc:
            raise _arm_error(exc) from exc
        except NoStayZones:
            _LOGGER.warning("Panel night arm rejected: no stay zones")
            await _notify_no_stay_zones(self, ALL_PARTITIONS)
            await self.coordinator.async_request_refresh()
            return
        if stay:
            await _dismiss_no_stay_notification(self, ALL_PARTITIONS)
        await self.coordinator.async_request_refresh()

    async def async_alarm_disarm(self, code: str | None = None) -> None:
        await self.coordinator.client.disarm_partition(ALL_PARTITIONS)
        await self.coordinator.async_request_refresh()
