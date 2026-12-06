"""Preview stale interface entities and empty devices without changing registries."""

from __future__ import annotations

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

from .const import DOMAIN

REQUIRED_INVENTORIES = 3
_INTERFACE_KEYS = {
    "binary_sensor": ("interface",),
    "switch": ("interface",),
    "sensor": ("traffic_tx", "traffic_rx", "tx-total", "rx-total"),
}


def async_cleanup_preview(hass: HomeAssistant, entry_id: str, coordinator) -> dict:
    """Return registry candidates for an administrator to review."""
    registry = er.async_get(hass)
    devices = dr.async_get(hass)
    inventories = coordinator.interface_inventories
    missing = []

    if len(inventories) == REQUIRED_INVENTORIES:
        present = set().union(*inventories)
        prefix = f"{coordinator.name.lower()}-"
        for entity in er.async_entries_for_config_entry(registry, entry_id):
            if entity.platform != DOMAIN:
                continue
            for key in _INTERFACE_KEYS.get(entity.domain, ()):
                suffix = entity.unique_id.removeprefix(f"{prefix}{key}-")
                if suffix and suffix != entity.unique_id and suffix not in present:
                    missing.append(entity.entity_id)
                    break

    automatic = getattr(coordinator, "_auto_cleanup", None)
    stale_trackers = automatic.stale_trackers() if automatic else []
    occupied_by_devices = {
        device.via_device_id
        for config_entry in hass.config_entries.async_entries()
        for device in dr.async_entries_for_config_entry(devices, config_entry.entry_id)
    }
    missing_ids = set(missing) | set(stale_trackers)
    empty = []
    would_be_empty = []
    for device in dr.async_entries_for_config_entry(devices, entry_id):
        if (
            device.id in occupied_by_devices
            or dr.async_entries_for_parent_device(devices, device.id)
            or any(domain == DOMAIN for domain, _ in device.identifiers)
        ):
            continue
        attached = er.async_entries_for_device(
            registry, device.id, include_disabled_entities=True
        )
        if not attached:
            empty.append(device.id)
        elif all(entity.entity_id in missing_ids for entity in attached):
            would_be_empty.append(device.id)

    return {
        "consecutive_successful_inventories": len(inventories),
        "required_inventories": REQUIRED_INVENTORIES,
        "stale_interface_entities": sorted(missing),
        "stale_trackers": sorted(stale_trackers),
        "empty_devices": sorted(empty),
        "devices_emptied_by_entity_removal": sorted(would_be_empty),
    }
