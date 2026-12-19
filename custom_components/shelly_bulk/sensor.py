"""Diagnostic sensors for adoption progress."""

from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.const import CONF_HOST
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity import EntityCategory
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.update_coordinator import CoordinatorEntity

from .const import DOMAIN, SHELLY_DOMAIN
from .entity import FleetEntity, shelly_device_info
from .runtime import FleetRuntime
from .util import display_mac

PARALLEL_UPDATES = 1


async def async_setup_entry(
    hass: HomeAssistant,
    entry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    runtime: FleetRuntime = hass.data[DOMAIN][entry.entry_id]
    entities: list[SensorEntity] = [
        AdoptedSensor(runtime),
        PendingSensor(runtime),
        FailedSensor(runtime),
        LastErrorSensor(runtime),
        SecurityAuditSensor(runtime),
        HotspotScanSensor(runtime),
    ]
    for shelly_entry in hass.config_entries.async_entries(SHELLY_DOMAIN):
        entities.append(ShellyMacSensor(runtime, shelly_entry))
        entities.append(ShellyIpSensor(runtime, shelly_entry))
        entities.append(ShellyWifiSensor(runtime, shelly_entry, "ssid"))
        entities.append(ShellyWifiSensor(runtime, shelly_entry, "rssi"))
        entities.append(LnmSensor(runtime, shelly_entry))
        entities.append(LnmCounterSensor(runtime, shelly_entry, "tx_msgs"))
        entities.append(LnmCounterSensor(runtime, shelly_entry, "rx_msgs"))
    async_add_entities(entities)


class _CountSensor(FleetEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_native_unit_of_measurement = "devices"

    def __init__(self, runtime: FleetRuntime, suffix: str, key: str) -> None:
        super().__init__(runtime, suffix)
        self._attr_translation_key = suffix
        self._key = key

    @property
    def native_value(self) -> int:
        if self._key == "pending":
            return self.runtime.pending
        return int(getattr(self.runtime, self._key))


class AdoptedSensor(_CountSensor):
    def __init__(self, runtime: FleetRuntime) -> None:
        super().__init__(runtime, "adopted", "adopted")


class PendingSensor(_CountSensor):
    def __init__(self, runtime: FleetRuntime) -> None:
        super().__init__(runtime, "pending", "pending")


class FailedSensor(_CountSensor):
    """How many unique MACs last failed, with the reason and time of each."""

    def __init__(self, runtime: FleetRuntime) -> None:
        super().__init__(runtime, "failed", "failed")

    @property
    def extra_state_attributes(self) -> dict[str, list[dict[str, str]]]:
        return {"devices": self.runtime.failed_devices()}


class HotspotScanSensor(FleetEntity, SensorEntity):
    """How many Shelly setup access points the last scan found."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "hotspot_scan"
    _attr_native_unit_of_measurement = "APs"

    def __init__(self, runtime: FleetRuntime) -> None:
        super().__init__(runtime, "hotspot_scan")

    @property
    def native_value(self) -> int:
        return len(self.runtime.hotspot_found)

    @property
    def extra_state_attributes(self) -> dict[str, list[dict[str, object]]]:
        return {
            "access_points": [
                {
                    "ssid": item.get("ssid"),
                    "signal": item.get("signal"),
                    "mac": item.get("sta_mac"),
                    "eligible": item.get("eligible"),
                    "reason": item.get("reason"),
                }
                for item in self.runtime.hotspot_found
            ]
        }


class LastErrorSensor(FleetEntity, SensorEntity):
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "last_error"

    def __init__(self, runtime: FleetRuntime) -> None:
        super().__init__(runtime, "last_error")

    @property
    def native_value(self) -> str:
        return self.runtime.last_error or "none"


class SecurityAuditSensor(FleetEntity, SensorEntity):
    """Latest security checklist across the audited Shelly devices."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_translation_key = "security_audit"

    def __init__(self, runtime: FleetRuntime) -> None:
        super().__init__(runtime, "security_audit")

    @property
    def native_value(self) -> str:
        rows = self.runtime.last_audit
        if not rows:
            return "not_audited"
        passed = sum(1 for row in rows if row.get("ok"))
        return f"{passed}/{len(rows)}"

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        devices = []
        for row in self.runtime.last_audit:
            devices.append(
                {
                    "mac": row.get("mac"),
                    "firmware": row.get("firmware"),
                    "auth_on": row.get("auth_on"),
                    "cloud_off": row.get("cloud_off"),
                    "ap_off": row.get("ap_off"),
                    "ble_rpc_off": row.get("ble_rpc_off"),
                    "ok": row.get("ok"),
                    "issues": row.get("issues") or [],
                }
            )
        return {"devices": devices}


class ShellyMacSensor(SensorEntity):
    """MAC address of one core Shelly. Enabled so it shows on the device page."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True
    _attr_has_entity_name = True
    _attr_should_poll = False
    _attr_translation_key = "mac_address"

    def __init__(self, runtime: FleetRuntime, shelly_entry) -> None:
        self.runtime = runtime
        self._entry = shelly_entry
        self._attr_unique_id = f"{shelly_entry.entry_id}_mac_address"
        self._attr_device_info = shelly_device_info(runtime.hass, shelly_entry)
        try:
            self._mac = display_mac(shelly_entry.unique_id or "")
        except ValueError:
            self._mac = str(shelly_entry.unique_id or "")

    @property
    def native_value(self) -> str:
        return self._mac

    async def async_added_to_hass(self) -> None:
        self.runtime.publish_shelly_link(self._entry, str(self._entry.data.get(CONF_HOST) or ""))


class ShellyIpSensor(CoordinatorEntity, SensorEntity):
    """IP from the shared device read, or the host already stored by core Shelly."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True
    _attr_has_entity_name = True
    _attr_translation_key = "ip_address"

    def __init__(self, runtime: FleetRuntime, shelly_entry) -> None:
        super().__init__(runtime.device_coordinator(shelly_entry))
        self.runtime = runtime
        self._entry = shelly_entry
        self._attr_unique_id = f"{shelly_entry.entry_id}_ip_address"
        self._attr_device_info = shelly_device_info(runtime.hass, shelly_entry)

    @property
    def available(self) -> bool:
        return bool(self.native_value)

    @property
    def native_value(self) -> str:
        network = (self.coordinator.data or {}).get("network") or {}
        return str(network.get("ip") or self._entry.data.get(CONF_HOST) or "")


class ShellyWifiSensor(CoordinatorEntity, SensorEntity):
    """SSID or RSSI from the same status read as the IP sensor."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True
    _attr_has_entity_name = True

    def __init__(self, runtime: FleetRuntime, shelly_entry, key: str) -> None:
        super().__init__(runtime.device_coordinator(shelly_entry))
        self.runtime = runtime
        self._entry = shelly_entry
        self._key = key
        self._attr_unique_id = f"{shelly_entry.entry_id}_{key}"
        self._attr_translation_key = "wifi_ssid" if key == "ssid" else "wifi_rssi"
        self._attr_device_info = shelly_device_info(runtime.hass, shelly_entry)

    @property
    def native_value(self):
        network = (self.coordinator.data or {}).get("network") or {}
        return network.get(self._key)


class LnmSensor(CoordinatorEntity, SensorEntity):
    """Local Network Messaging groups on one Shelly, with message counters."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True
    _attr_has_entity_name = True
    _attr_translation_key = "lnm"

    def __init__(self, runtime: FleetRuntime, shelly_entry) -> None:
        super().__init__(runtime.device_coordinator(shelly_entry))
        self.runtime = runtime
        self._entry = shelly_entry
        self._attr_unique_id = f"{shelly_entry.entry_id}_lnm"
        self._attr_device_info = shelly_device_info(runtime.hass, shelly_entry)

    def _lnm(self) -> dict:
        return (self.coordinator.data or {}).get("lnm") or {}

    @property
    def available(self) -> bool:
        return super().available and bool(self.coordinator.data)

    @property
    def native_value(self) -> str | None:
        lnm = self._lnm()
        if not lnm:
            return None
        if not lnm.get("supported"):
            return "unsupported"
        instances = lnm.get("instances") or []
        if not instances:
            return "not_configured"
        if len(instances) == 1:
            return str(instances[0].get("addr") or "not_configured")
        return f"{len(instances)} groups"

    @property
    def extra_state_attributes(self) -> dict[str, object]:
        lnm = self._lnm()
        instances = []
        for item in lnm.get("instances") or []:
            instances.append(
                {
                    "id": item.get("id"),
                    "address": item.get("addr"),
                    "transmit": item.get("tx_enable"),
                    "transmit_components": item.get("tx_components") or [],
                    "receive": item.get("rx_enable"),
                    "rpc": item.get("rpc_enable"),
                    "messages_sent": item.get("tx_msgs"),
                    "messages_received": item.get("rx_msgs"),
                    "since": item.get("since"),
                }
            )
        return {
            "firmware": lnm.get("firmware") or "",
            "reason": lnm.get("reason") or "",
            "instances": instances,
        }


class LnmCounterSensor(CoordinatorEntity, SensorEntity):
    """Sum of LNM transmit or receive counters across the groups on one device."""

    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_entity_registry_enabled_default = True
    _attr_has_entity_name = True
    _attr_native_unit_of_measurement = "messages"

    def __init__(self, runtime: FleetRuntime, shelly_entry, key: str) -> None:
        super().__init__(runtime.device_coordinator(shelly_entry))
        self.runtime = runtime
        self._entry = shelly_entry
        self._key = key
        suffix = "lnm_tx_messages" if key == "tx_msgs" else "lnm_rx_messages"
        self._attr_unique_id = f"{shelly_entry.entry_id}_{suffix}"
        self._attr_translation_key = suffix
        self._attr_device_info = shelly_device_info(runtime.hass, shelly_entry)

    @property
    def available(self) -> bool:
        return super().available and self.native_value is not None

    @property
    def native_value(self) -> int | None:
        lnm = (self.coordinator.data or {}).get("lnm") or {}
        if not lnm.get("supported"):
            return None
        instances = lnm.get("instances") or []
        if not instances:
            return None
        total = 0
        for item in instances:
            value = item.get(self._key)
            if isinstance(value, bool) or value is None:
                continue
            try:
                total += int(value)
            except (TypeError, ValueError):
                continue
        return total
