"""Sensor platform for Peplink Router.

Entity names match the Android plugin MQTT discovery names exactly.
With has_entity_name=True and the device named "Peplink Router ({instance_name})",
HA generates entity_ids like:
  sensor.peplink_router_rockwood_peplink_cellular_2_priority
"""
from __future__ import annotations

import datetime
import logging
import math
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import (
    EntityCategory,
    UnitOfDataRate,
    UnitOfInformation,
    UnitOfSpeed,
    UnitOfTemperature,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .bands import AUTO, SIM_NAMES
from .const import (
    CONF_ENABLE_GPS,
    CONF_ENABLE_VPN,
    CONF_INSTANCE_NAME,
    DOMAIN,
    SIM_SLOT_NAMES,
    WAN_TYPE_CELLULAR,
)
from .coordinator import PeplinkCoordinator
from .entity import PeplinkEntity, PeplinkWanEntity
from .models import CellBand, WanConnection, WanUsage

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up sensor entities from discovered WAN connections."""
    coordinator: PeplinkCoordinator = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = []

    for conn_id, wan in coordinator.wan_connections.items():
        # Per-WAN sensors (all connection types)
        entities += [
            WanStatusSensor(coordinator, entry, conn_id),
            WanPrioritySensor(coordinator, entry, conn_id),
            WanIpSensor(coordinator, entry, conn_id),
            WanUptimeSensor(coordinator, entry, conn_id),
            WanStatusLedSensor(coordinator, entry, conn_id),
            WanDownloadRateSensor(coordinator, entry, conn_id),
            WanUploadRateSensor(coordinator, entry, conn_id),
        ]

        # Usage sensor — one per WAN for non-multi-SIM, or per-SIM for cellular multi-SIM
        if wan.sim_slot_count > 1:
            for slot_id in range(1, wan.sim_slot_count + 1):
                entities.append(SimUsageSensor(coordinator, entry, conn_id, slot_id))
                entities.append(SimUsagePercentSensor(coordinator, entry, conn_id, slot_id))
        else:
            entities.append(WanUsageSensor(coordinator, entry, conn_id))
            entities.append(WanUsagePercentSensor(coordinator, entry, conn_id))

        # Cellular-specific sensors
        if wan.wan_type == WAN_TYPE_CELLULAR:
            entities += [
                WanSignalSensor(coordinator, entry, conn_id),
                WanSignalDbmSensor(coordinator, entry, conn_id),
                WanCarrierSensor(coordinator, entry, conn_id),
                WanNetworkSensor(coordinator, entry, conn_id),
                WanBandsSensor(coordinator, entry, conn_id),
                WanPrimaryBandSensor(coordinator, entry, conn_id),
                WanCellIdSensor(coordinator, entry, conn_id),
                WanModemSensor(coordinator, entry, conn_id),
                WanBandSelectionSensor(coordinator, entry, conn_id),
            ]
            entities += [
                WanCarrierSignalSensor(coordinator, entry, conn_id, metric)
                for metric in _SIGNAL_METRICS
            ]

    # Global diagnostic sensors
    entities += [
        FirmwareVersionSensor(coordinator, entry),
        ConnectedDevicesSensor(coordinator, entry),
        SystemTemperatureSensor(coordinator, entry),
        TemperatureThresholdSensor(coordinator, entry),
        SerialNumberSensor(coordinator, entry),
        ModelSensor(coordinator, entry),
    ]
    for fan_id in range(1, 4):  # Fans 1-3 (match plugin: "Add up to 3 fans")
        entities += [
            FanSpeedSensor(coordinator, entry, fan_id),
            FanStatusSensor(coordinator, entry, fan_id),
        ]

    # SpeedFusion Connect sensors — only on devices with an active SFC profile.
    # (Requires admin credentials for the web-admin session; reconfiguring the
    # entry to add them reloads it, re-running this gate.)
    sfc = coordinator.data.sfc if coordinator.data is not None else None
    if sfc is not None and sfc.has_profile:
        entities += [
            SfcDataAllowanceSensor(coordinator, entry),
            SfcRenewalDateSensor(coordinator, entry),
        ]

    # VPN sensors (when enabled; profiles discovered at setup)
    if entry.options.get(CONF_ENABLE_VPN, False):
        for profile in coordinator.vpn_profiles_at_discovery.values():
            entities.append(VpnStatusSensor(coordinator, entry, profile.profile_id, profile.name))

    # GPS sensors (when enabled)
    if entry.options.get(CONF_ENABLE_GPS, False):
        entities += [
            GpsSpeedSensor(coordinator, entry),
            GpsAltitudeSensor(coordinator, entry),
            GpsHeadingSensor(coordinator, entry),
            GpsLatitudeSensor(coordinator, entry),
            GpsLongitudeSensor(coordinator, entry),
        ]

    async_add_entities(entities)


# ===== HELPERS =====

def _format_uptime(seconds: int | None) -> str | None:
    """Format uptime seconds as D:HH:MM. Port of formatUptime() in PeplinkPlugin.kt."""
    if seconds is None:
        return None
    days = seconds // 86400
    hours = (seconds % 86400) // 3600
    minutes = (seconds % 3600) // 60
    return f"{days}:{hours:02d}:{minutes:02d}"


def _format_signal(signal: int | None) -> str | None:
    """Format signal as 'X/5' (level) or 'X dBm' (raw). Port of publishWanState() logic."""
    if signal is None:
        return None
    if 1 <= signal <= 5:
        return f"{signal}/5"
    return f"{signal} dBm"


def _resolve_signal_dbm(cellular) -> int | None:
    """Choose the best dBm value. Port of signal_dbm logic in PeplinkPlugin.kt."""
    s = cellular.signal_strength
    if s is not None and not (1 <= s <= 5):
        return s   # Raw dBm stored in signal_strength
    return cellular.rsrp_dbm or cellular.rssi_dbm


def _parse_carrier_name(carrier: str | None) -> str:
    """Parse carrier JSON if present, else return raw string. Port of parseCarrierName()."""
    if not carrier:
        return ""
    try:
        import json
        obj = json.loads(carrier)
        if isinstance(obj, dict):
            return obj.get("name", carrier)
    except (ValueError, TypeError):
        pass
    return carrier


def _format_usage_gb(mb: int | None) -> str:
    """Format MB value as '0.00 GB'. Port of formatUsageGb()."""
    if mb is None:
        return "0 GB"
    return f"{mb / 1024:.2f} GB"


def _compute_usage_percent(usage_mb: int | None, limit_mb: int | None) -> int | None:
    """Compute usage % from MB values. Port of computeUsagePercent()."""
    if usage_mb is None or limit_mb is None or limit_mb <= 0:
        return None
    return round((usage_mb / limit_mb) * 100)


def _format_ordinal(day: int | None) -> str | None:
    """Format day as ordinal ('1st', '2nd', etc.). Port of formatOrdinalDay()."""
    if day is None:
        return None
    if 11 <= day <= 13:
        return f"{day}th"
    suffix = {1: "st", 2: "nd", 3: "rd"}.get(day % 10, "th")
    return f"{day}{suffix}"


def _parse_start_day(start: str | None) -> int | None:
    """Parse billing start date to day number. Port of parseStartDay()."""
    if not start:
        return None
    try:
        day = int(start)
        return day if 1 <= day <= 31 else None
    except (ValueError, TypeError):
        return None


def _usage_attributes(usage: WanUsage | None) -> dict[str, Any]:
    """Build extra_state_attributes for a usage sensor. Port of MQTT usage_attributes JSON."""
    if usage is None:
        return {}
    percent = usage.percent or _compute_usage_percent(usage.usage_mb, usage.limit_mb) or 0
    start_ordinal = _format_ordinal(_parse_start_day(usage.start_date)) or "unknown"
    return {
        "usage": _format_usage_gb(usage.usage_mb),
        "allowance": _format_usage_gb(usage.limit_mb) if usage.limit_mb else "unlimited",
        "percent_used": percent,
        "start_day": start_ordinal,
    }


# ===== PER-WAN SENSORS =====

class WanStatusSensor(PeplinkWanEntity, SensorEntity):
    """Raw WAN status message. Name: '{wan.name} Status'."""

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_status"
        self._attr_icon = "mdi:lan"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Status" if wan else f"WAN {self._conn_id} Status"

    @property
    def native_value(self) -> str | None:
        wan = self._wan
        if wan is None:
            return None
        return wan.message or ("connected" if wan.enabled else "disabled")


class WanPrioritySensor(PeplinkWanEntity, SensorEntity):
    """WAN priority level (1-4) or empty string if disabled. Name: '{wan.name} Priority'."""

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_priority"
        self._attr_icon = "mdi:sort-numeric-ascending"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Priority" if wan else f"WAN {self._conn_id} Priority"

    @property
    def native_value(self) -> str | None:
        wan = self._wan
        if wan is None:
            return None
        return str(wan.priority) if wan.priority is not None else ""


class WanIpSensor(PeplinkWanEntity, SensorEntity):
    """WAN assigned IP address. Name: '{wan.name} IP'."""

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_ip"
        self._attr_icon = "mdi:ip-network"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} IP" if wan else f"WAN {self._conn_id} IP"

    @property
    def native_value(self) -> str | None:
        wan = self._wan
        return wan.ip if wan else None


class WanUptimeSensor(PeplinkWanEntity, SensorEntity):
    """WAN connection uptime formatted as D:HH:MM. Name: '{wan.name} Uptime'."""

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_uptime"
        self._attr_icon = "mdi:clock-outline"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Uptime" if wan else f"WAN {self._conn_id} Uptime"

    @property
    def native_value(self) -> str | None:
        wan = self._wan
        if wan is None:
            return None
        return _format_uptime(wan.uptime) or "0:00:00"


class WanStatusLedSensor(PeplinkWanEntity, SensorEntity):
    """WAN LED status indicator color. Name: '{wan.name} Status LED'."""

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_status_led"
        self._attr_icon = "mdi:led-outline"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Status LED" if wan else f"WAN {self._conn_id} Status LED"

    @property
    def native_value(self) -> str | None:
        wan = self._wan
        return wan.status_led if wan else None


class WanDownloadRateSensor(PeplinkWanEntity, SensorEntity):
    """WAN download bandwidth in Mbit/s. Name: '{wan.name} Download Rate'."""

    _attr_device_class = SensorDeviceClass.DATA_RATE
    _attr_native_unit_of_measurement = UnitOfDataRate.MEGABITS_PER_SECOND
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_download_rate"
        self._attr_icon = "mdi:download"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Download Rate" if wan else f"WAN {self._conn_id} Download Rate"

    @property
    def native_value(self) -> float | None:
        wan = self._wan
        return round(wan.download_rate_mbps, 1) if wan and wan.download_rate_mbps is not None else None


class WanUploadRateSensor(PeplinkWanEntity, SensorEntity):
    """WAN upload bandwidth in Mbit/s. Name: '{wan.name} Upload Rate'."""

    _attr_device_class = SensorDeviceClass.DATA_RATE
    _attr_native_unit_of_measurement = UnitOfDataRate.MEGABITS_PER_SECOND
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_upload_rate"
        self._attr_icon = "mdi:upload"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Upload Rate" if wan else f"WAN {self._conn_id} Upload Rate"

    @property
    def native_value(self) -> float | None:
        wan = self._wan
        return round(wan.upload_rate_mbps, 1) if wan and wan.upload_rate_mbps is not None else None


class WanUsageSensor(PeplinkWanEntity, SensorEntity):
    """WAN usage sensor for single-SIM / non-cellular WANs.

    Name: '{wan.name}' (just the WAN name — matches plugin where name=connection.name).
    State: 'Enabled' or 'Disabled'. Attributes carry usage/allowance/percent/start_day.
    """

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_usage"
        self._attr_icon = "mdi:gauge"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return wan.name if wan else f"WAN {self._conn_id}"

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None:
            return None
        usage = self.coordinator.data.wan_usage.get(self._conn_id)
        if usage is None:
            return None
        return "Enabled" if usage.enabled else "Disabled"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        usage = self.coordinator.data.wan_usage.get(self._conn_id)
        return _usage_attributes(usage)


class SimUsageSensor(PeplinkWanEntity, SensorEntity):
    """Per-SIM usage sensor for multi-SIM cellular connections.

    Name: '{wan.name} {slot_name}' (e.g. 'Cellular 2 SIM A').
    State: 'Enabled' or 'Disabled'. Attributes carry usage/allowance/percent/start_day.
    """

    def __init__(self, coordinator, entry, conn_id, slot_id: int):
        super().__init__(coordinator, entry, conn_id)
        self._slot_id = slot_id
        slot_name = SIM_SLOT_NAMES.get(slot_id, f"SIM {slot_id}")
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_sim{slot_id}_usage"
        self._attr_icon = "mdi:sim"
        self._slot_name = slot_name

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        base = wan.name if wan else f"WAN {self._conn_id}"
        return f"{base} {self._slot_name}"

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None:
            return None
        usage = self.coordinator.data.wan_usage.get(self._conn_id)
        if usage is None or usage.sim_slots is None:
            return "Disabled"
        slot = usage.sim_slots.get(self._slot_id)
        if slot is None:
            return "Disabled"
        return "Enabled" if slot.enabled else "Disabled"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        if self.coordinator.data is None:
            return {}
        usage = self.coordinator.data.wan_usage.get(self._conn_id)
        if usage is None or usage.sim_slots is None:
            return {}
        slot = usage.sim_slots.get(self._slot_id)
        if slot is None or not slot.enabled or not slot.has_usage_tracking:
            return {}
        percent = slot.percent or _compute_usage_percent(slot.usage_mb, slot.limit_mb) or 0
        start = _format_ordinal(_parse_start_day(slot.start_date)) or "unknown"
        return {
            "usage": _format_usage_gb(slot.usage_mb),
            "allowance": _format_usage_gb(slot.limit_mb) if slot.limit_mb else "unlimited",
            "percent_used": percent,
            "start_day": start,
        }


class WanUsagePercentSensor(PeplinkWanEntity, SensorEntity):
    """WAN usage percentage for single-SIM / non-cellular WANs.

    Name: '{wan.name} Usage Percent'.
    """

    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:percent"

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_usage_percent"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Usage Percent" if wan else f"WAN {self._conn_id} Usage Percent"

    @property
    def native_value(self) -> int | None:
        if self.coordinator.data is None:
            return None
        usage = self.coordinator.data.wan_usage.get(self._conn_id)
        if usage is None:
            return None
        return usage.percent or _compute_usage_percent(usage.usage_mb, usage.limit_mb)


class SimUsagePercentSensor(PeplinkWanEntity, SensorEntity):
    """Per-SIM usage percentage for multi-SIM cellular connections.

    Name: '{wan.name} {slot_name} Usage Percent'.
    """

    _attr_native_unit_of_measurement = "%"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:percent"

    def __init__(self, coordinator, entry, conn_id, slot_id: int):
        super().__init__(coordinator, entry, conn_id)
        self._slot_id = slot_id
        self._slot_name = SIM_SLOT_NAMES.get(slot_id, f"SIM {slot_id}")
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_sim{slot_id}_usage_percent"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        base = wan.name if wan else f"WAN {self._conn_id}"
        return f"{base} {self._slot_name} Usage Percent"

    @property
    def native_value(self) -> int | None:
        if self.coordinator.data is None:
            return None
        usage = self.coordinator.data.wan_usage.get(self._conn_id)
        if usage is None or usage.sim_slots is None:
            return None
        slot = usage.sim_slots.get(self._slot_id)
        if slot is None or not slot.enabled or not slot.has_usage_tracking:
            return None
        return slot.percent or _compute_usage_percent(slot.usage_mb, slot.limit_mb)


# ===== CELLULAR-SPECIFIC SENSORS =====

class WanSignalSensor(PeplinkWanEntity, SensorEntity):
    """Formatted signal ('X/5' or 'X dBm'). Name: '{wan.name} Signal'."""

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_signal"
        self._attr_icon = "mdi:signal-cellular-3"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Signal" if wan else f"WAN {self._conn_id} Signal"

    @property
    def native_value(self) -> str | None:
        wan = self._wan
        if wan is None or wan.cellular is None:
            return None
        return _format_signal(wan.cellular.signal_strength)


class WanSignalDbmSensor(PeplinkWanEntity, SensorEntity):
    """Raw signal in dBm. Name: '{wan.name} Signal dBm'."""

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_native_unit_of_measurement = "dBm"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_signal_dbm"
        self._attr_icon = "mdi:signal"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Signal dBm" if wan else f"WAN {self._conn_id} Signal dBm"

    @property
    def native_value(self) -> int | None:
        wan = self._wan
        if wan is None or wan.cellular is None:
            return None
        return _resolve_signal_dbm(wan.cellular)


class WanCarrierSensor(PeplinkWanEntity, SensorEntity):
    """Cellular carrier name. Name: '{wan.name} Carrier'."""

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_carrier"
        self._attr_icon = "mdi:sim"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Carrier" if wan else f"WAN {self._conn_id} Carrier"

    @property
    def native_value(self) -> str | None:
        wan = self._wan
        if wan is None or wan.cellular is None:
            return None
        return _parse_carrier_name(wan.cellular.carrier) or None


class WanNetworkSensor(PeplinkWanEntity, SensorEntity):
    """Network type (LTE, 5G, etc.). Name: '{wan.name} Network'."""

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_network"
        self._attr_icon = "mdi:network"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Network" if wan else f"WAN {self._conn_id} Network"

    @property
    def native_value(self) -> str | None:
        wan = self._wan
        if wan is None or wan.cellular is None:
            return None
        return wan.cellular.network_type or None


class WanBandsSensor(PeplinkWanEntity, SensorEntity):
    """Active cellular bands joined as comma-separated string. Name: '{wan.name} Bands'.

    Attributes list every carrier component (primary first) with its channel,
    PCI, bandwidth and signal, plus the total aggregated bandwidth when every
    component reports its width.
    """

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_bands"
        self._attr_icon = "mdi:radio-tower"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Bands" if wan else f"WAN {self._conn_id} Bands"

    @property
    def native_value(self) -> str | None:
        wan = self._wan
        if wan is None or wan.cellular is None:
            return None
        bands = wan.cellular.bands
        return ", ".join(bands) if bands else "unavailable"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        wan = self._wan
        if wan is None or wan.cellular is None:
            return None
        comps = wan.cellular.components
        widths = [c.bandwidth_mhz for c in comps]
        return {
            "primary": comps[0].name if comps else None,
            "secondary": [c.name for c in comps[1:]],
            "components": [_component_attrs(c, i == 0) for i, c in enumerate(comps)],
            "aggregated_bandwidth_mhz": (
                sum(widths) if comps and all(w is not None for w in widths) else None
            ),
        }


def _component_attrs(c: CellBand, primary: bool) -> dict[str, Any]:
    return {
        "band": c.name,
        "band_from_channel": c.name_from_channel,
        "primary": primary,
        "earfcn": c.earfcn,
        "pci": c.pci,
        "bandwidth_mhz": c.bandwidth_mhz,
        "rssi": c.rssi,
        "rsrp": c.rsrp,
        "rsrq": c.rsrq,
        "sinr": c.sinr,
    }


def _primary(wan: WanConnection | None) -> CellBand | None:
    if wan is None or wan.cellular is None or not wan.cellular.components:
        return None
    return wan.cellular.components[0]


# metric key -> (label, unit)
_SIGNAL_METRICS: dict[str, tuple[str, str]] = {
    "rsrp": ("RSRP", "dBm"),
    "rsrq": ("RSRQ", "dB"),
    "sinr": ("SINR", "dB"),
    "rssi": ("RSSI", "dBm"),
}


class WanCarrierSignalSensor(PeplinkWanEntity, SensorEntity):
    """Primary-carrier RSRP / RSRQ / SINR / RSSI. Name: '{wan.name} RSRP' etc."""

    _attr_device_class = SensorDeviceClass.SIGNAL_STRENGTH
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:signal"

    def __init__(self, coordinator, entry, conn_id, metric: str):
        super().__init__(coordinator, entry, conn_id)
        self._metric = metric
        self._label, self._attr_native_unit_of_measurement = _SIGNAL_METRICS[metric]
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_{metric}"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name if wan else f'WAN {self._conn_id}'} {self._label}"

    @property
    def native_value(self) -> float | None:
        primary = _primary(self._wan)
        return getattr(primary, self._metric) if primary else None


class WanPrimaryBandSensor(PeplinkWanEntity, SensorEntity):
    """Primary carrier band. Name: '{wan.name} Primary Band'."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:radio-tower"

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_primary_band"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Primary Band" if wan else f"WAN {self._conn_id} Primary Band"

    @property
    def native_value(self) -> str | None:
        primary = _primary(self._wan)
        return primary.name if primary else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        primary = _primary(self._wan)
        if primary is None:
            return None
        return {"earfcn": primary.earfcn, "pci": primary.pci, "bandwidth_mhz": primary.bandwidth_mhz}


class WanCellIdSensor(PeplinkWanEntity, SensorEntity):
    """Serving cell ID. Name: '{wan.name} Cell ID'."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:transmission-tower"

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_cell_id"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Cell ID" if wan else f"WAN {self._conn_id} Cell ID"

    @property
    def native_value(self) -> int | None:
        wan = self._wan
        return wan.cellular.cell_id if wan and wan.cellular else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        wan = self._wan
        if wan is None or wan.cellular is None:
            return None
        cell = wan.cellular
        primary = _primary(wan)
        return {
            "tac": cell.tac,
            "mcc": cell.mcc,
            "mnc": cell.mnc,
            "pci": primary.pci if primary else None,
            "network_mode": cell.network_mode,
            "data_technology": cell.data_technology,
        }


class WanModemSensor(PeplinkWanEntity, SensorEntity):
    """Cellular modem model. Name: '{wan.name} Modem'."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:expansion-card"

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_modem"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Modem" if wan else f"WAN {self._conn_id} Modem"

    @property
    def native_value(self) -> str | None:
        wan = self._wan
        return wan.cellular.modem_model if wan and wan.cellular else None

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        wan = self._wan
        if wan is None or wan.cellular is None:
            return None
        cell = wan.cellular
        return {
            "manufacturer": cell.modem_manufacturer,
            "firmware": cell.modem_firmware,
            "hardware_revision": cell.modem_hardware,
        }


class WanBandSelectionSensor(PeplinkWanEntity, SensorEntity):
    """Configured band selection of the active SIM. Name: '{wan.name} Band Selection'.

    State is 'Auto' or 'Custom (N bands)'; attributes carry each SIM's setting
    and the bands this modem supports. Target of the
    ha_peplink.set_cellular_bands / get_cellular_bands actions.
    """

    _attr_icon = "mdi:tune-vertical"

    def __init__(self, coordinator, entry, conn_id):
        super().__init__(coordinator, entry, conn_id)
        self._attr_unique_id = f"{entry.entry_id}_wan{conn_id}_band_selection"

    @property
    def name(self) -> str:
        wan = self.coordinator.wan_connections.get(self._conn_id)
        return f"{wan.name} Band Selection" if wan else f"WAN {self._conn_id} Band Selection"

    def _active_key(self) -> str:
        wan = self._wan
        if wan and wan.cellular and wan.cellular.active_sim:
            return wan.cellular.active_sim
        return "1"

    @property
    def native_value(self) -> str | None:
        cfg = self.coordinator.band_config(self._conn_id)
        if cfg is None:
            return None
        key = self._active_key()
        if key not in cfg.sims:
            return None
        bands = cfg.sims[key]
        if not bands:
            return "Auto"
        return f"Custom ({len(bands)} band{'s' if len(bands) != 1 else ''})"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        cfg = self.coordinator.band_config(self._conn_id)
        if cfg is None:
            return None
        key = self._active_key()
        supported, exact = self.coordinator.band_support(self._conn_id, key)
        table = self.coordinator.band_table
        wan = self._wan
        return {
            "active_sim": SIM_NAMES.get(key, key),
            "sims": {SIM_NAMES.get(k, k): (list(v) if v else AUTO) for k, v in cfg.sims.items()},
            "supported_bands": supported,
            "band_list_source": table.source if table and supported else None,
            "band_list_exact": exact,
            "modem": wan.cellular.modem_model if wan and wan.cellular else None,
            "modem_profile": self.coordinator.modem_profile(self._conn_id),
        }


# ===== GLOBAL DIAGNOSTIC SENSORS =====

class FirmwareVersionSensor(PeplinkEntity, SensorEntity):
    """Router firmware version. Name: 'Router Firmware Version'."""

    _attr_name = "Router Firmware Version"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:update"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_firmware_version"

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.firmware_version


class ConnectedDevicesSensor(PeplinkEntity, SensorEntity):
    """Number of connected client devices. Name: 'Connected Devices'."""

    _attr_name = "Connected Devices"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:devices"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_connected_devices"

    @property
    def native_value(self) -> int | None:
        if self.coordinator.data is None:
            return None
        return self.coordinator.data.connected_devices


class SystemTemperatureSensor(PeplinkEntity, SensorEntity):
    """System temperature in °C. Name: 'System Temperature'."""

    _attr_name = "System Temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:thermometer"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_system_temperature"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None or self.coordinator.data.diagnostics is None:
            return None
        t = self.coordinator.data.diagnostics.temperature
        return round(t, 1) if t is not None else None


class SfcDataAllowanceSensor(PeplinkEntity, SensorEntity):
    """Remaining SpeedFusion Connect data allowance, in GB.

    Source: support_sfwan_quota_mb (MB) from the web-admin vars blob.
    """

    _attr_name = "SpeedFusion Connect Data Remaining"
    _attr_device_class = SensorDeviceClass.DATA_SIZE
    _attr_native_unit_of_measurement = UnitOfInformation.GIGABYTES
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_suggested_display_precision = 1
    _attr_icon = "mdi:cloud-arrow-down-outline"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_sfc_data_remaining"

    @property
    def _sfc(self):
        return self.coordinator.data.sfc if self.coordinator.data is not None else None

    @property
    def native_value(self) -> float | None:
        sfc = self._sfc
        if sfc is None or sfc.quota_mb is None:
            return None
        return round(sfc.quota_mb / 1024, 2)

    @property
    def available(self) -> bool:
        sfc = self._sfc
        return super().available and sfc is not None and sfc.quota_mb is not None


class SfcRenewalDateSensor(PeplinkEntity, SensorEntity):
    """SpeedFusion Connect data-allowance renewal/expiry date.

    Source: support_sfwan_expiry (unix timestamp) from the web-admin vars blob.
    Uses the DATE device class (not TIMESTAMP) so the frontend shows an absolute
    localised date rather than a relative "in N days" string. The timestamp is
    rendered in Home Assistant's configured timezone (matching the router's own
    UI when HA and the router share a timezone).
    """

    _attr_name = "SpeedFusion Connect Renewal Date"
    _attr_device_class = SensorDeviceClass.DATE
    _attr_icon = "mdi:calendar-refresh"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_sfc_renewal_date"

    @property
    def _sfc(self):
        return self.coordinator.data.sfc if self.coordinator.data is not None else None

    @property
    def native_value(self) -> datetime.date | None:
        sfc = self._sfc
        if sfc is None or sfc.expiry is None:
            return None
        utc_dt = datetime.datetime.fromtimestamp(sfc.expiry, tz=datetime.timezone.utc)
        return dt_util.as_local(utc_dt).date()

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        sfc = self._sfc
        if sfc is None:
            return None
        return {
            "router_text": sfc.expiry_date,   # router's own formatted string
            "timestamp": sfc.expiry,          # raw unix timestamp (UTC)
        }

    @property
    def available(self) -> bool:
        sfc = self._sfc
        return super().available and sfc is not None and sfc.expiry is not None


class TemperatureThresholdSensor(PeplinkEntity, SensorEntity):
    """Temperature alarm threshold in °C. Name: 'Temperature Threshold'."""

    _attr_name = "Temperature Threshold"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_native_unit_of_measurement = UnitOfTemperature.CELSIUS
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_icon = "mdi:alert-thermometer"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_temperature_threshold"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None or self.coordinator.data.diagnostics is None:
            return None
        t = self.coordinator.data.diagnostics.temperature_threshold
        return round(t, 0) if t is not None else None


class FanSpeedSensor(PeplinkEntity, SensorEntity):
    """Fan speed in RPM. Name: 'Fan N Speed'."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False
    _attr_native_unit_of_measurement = "rpm"
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, coordinator, entry, fan_id: int):
        super().__init__(coordinator, entry)
        self._fan_id = fan_id
        self._attr_unique_id = f"{entry.entry_id}_fan_{fan_id}_speed"
        self._attr_name = f"Fan {fan_id} Speed"
        self._attr_icon = "mdi:fan"

    @property
    def native_value(self) -> int | None:
        if self.coordinator.data is None or self.coordinator.data.diagnostics is None:
            return None
        for fan in self.coordinator.data.diagnostics.fans:
            if fan.fan_id == self._fan_id:
                return fan.speed_rpm
        return None

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self.coordinator.data is None or self.coordinator.data.diagnostics is None:
            return False
        return any(
            f.fan_id == self._fan_id
            for f in self.coordinator.data.diagnostics.fans
        )


class FanStatusSensor(PeplinkEntity, SensorEntity):
    """Fan status string. Name: 'Fan N Status'."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = False

    def __init__(self, coordinator, entry, fan_id: int):
        super().__init__(coordinator, entry)
        self._fan_id = fan_id
        self._attr_unique_id = f"{entry.entry_id}_fan_{fan_id}_status"
        self._attr_name = f"Fan {fan_id} Status"
        self._attr_icon = "mdi:fan-alert"

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None or self.coordinator.data.diagnostics is None:
            return None
        for fan in self.coordinator.data.diagnostics.fans:
            if fan.fan_id == self._fan_id:
                return fan.status
        return None

    @property
    def available(self) -> bool:
        if not super().available:
            return False
        if self.coordinator.data is None or self.coordinator.data.diagnostics is None:
            return False
        return any(
            f.fan_id == self._fan_id
            for f in self.coordinator.data.diagnostics.fans
        )


class SerialNumberSensor(PeplinkEntity, SensorEntity):
    """Router serial number. Name: 'Serial Number'."""

    _attr_name = "Serial Number"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:numeric"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_serial_number"

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None or self.coordinator.data.device_info is None:
            return None
        sn = self.coordinator.data.device_info.serial_number
        return sn if sn and sn != "unknown" else None


class ModelSensor(PeplinkEntity, SensorEntity):
    """Router model string. Name: 'Model'."""

    _attr_name = "Model"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:router-wireless"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_model"

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None or self.coordinator.data.device_info is None:
            return None
        m = self.coordinator.data.device_info.model
        return m if m and m != "unknown" else None


# ===== VPN SENSORS =====

class VpnStatusSensor(PeplinkEntity, SensorEntity):
    """PepVPN profile status. Name: 'VPN: {profile.name}'."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_icon = "mdi:vpn"

    def __init__(self, coordinator, entry, profile_id: str, profile_name: str):
        super().__init__(coordinator, entry)
        self._profile_id = profile_id
        self._attr_unique_id = f"{entry.entry_id}_vpn_{profile_id}"
        self._attr_name = f"VPN: {profile_name}"

    @property
    def native_value(self) -> str | None:
        if self.coordinator.data is None:
            return None
        profile = self.coordinator.data.vpn_profiles.get(self._profile_id)
        return profile.status if profile else None


# ===== GPS SENSORS =====

class GpsSpeedSensor(PeplinkEntity, SensorEntity):
    """GPS speed in m/s. Name: 'GPS Speed'."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "GPS Speed"
    _attr_device_class = SensorDeviceClass.SPEED
    _attr_native_unit_of_measurement = UnitOfSpeed.METERS_PER_SECOND
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:speedometer"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_gps_speed"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None or self.coordinator.data.location is None:
            return None
        return self.coordinator.data.location.speed


class GpsAltitudeSensor(PeplinkEntity, SensorEntity):
    """GPS altitude in metres. Name: 'GPS Altitude'."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "GPS Altitude"
    _attr_native_unit_of_measurement = "m"
    _attr_device_class = SensorDeviceClass.DISTANCE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:altimeter"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_gps_altitude"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None or self.coordinator.data.location is None:
            return None
        return self.coordinator.data.location.altitude


class GpsHeadingSensor(PeplinkEntity, SensorEntity):
    """GPS heading in degrees. Name: 'GPS Heading'."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "GPS Heading"
    _attr_native_unit_of_measurement = "°"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:compass"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_gps_heading"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None or self.coordinator.data.location is None:
            return None
        return self.coordinator.data.location.heading


class GpsLatitudeSensor(PeplinkEntity, SensorEntity):
    """GPS latitude in decimal degrees. Name: 'GPS Latitude'."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "GPS Latitude"
    _attr_native_unit_of_measurement = "°"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:latitude"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_gps_latitude"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None or self.coordinator.data.location is None:
            return None
        loc = self.coordinator.data.location
        if not loc.has_valid_fix:
            return None
        return round(loc.latitude, 6) if loc.latitude is not None else None


class GpsLongitudeSensor(PeplinkEntity, SensorEntity):
    """GPS longitude in decimal degrees. Name: 'GPS Longitude'."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_name = "GPS Longitude"
    _attr_native_unit_of_measurement = "°"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_icon = "mdi:longitude"

    def __init__(self, coordinator, entry):
        super().__init__(coordinator, entry)
        self._attr_unique_id = f"{entry.entry_id}_gps_longitude"

    @property
    def native_value(self) -> float | None:
        if self.coordinator.data is None or self.coordinator.data.location is None:
            return None
        loc = self.coordinator.data.location
        if not loc.has_valid_fix:
            return None
        return round(loc.longitude, 6) if loc.longitude is not None else None
