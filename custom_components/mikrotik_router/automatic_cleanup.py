"""Opt-in retirement of absent interfaces and clients."""

from __future__ import annotations

from datetime import timedelta
import json
import logging
import os
from pathlib import Path
import re
from time import monotonic

from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.storage import Store

from .cleanup import REQUIRED_INVENTORIES, _INTERFACE_KEYS, async_cleanup_preview
from .const import CONF_TRACKER_EXPIRY_DAYS, DEFAULT_TRACKER_EXPIRY_DAYS, DOMAIN

_LOGGER = logging.getLogger(__name__)
_FILE_SUFFIXES = {".yaml", ".yml", ".json", ".jinja", ".jinja2", ".py", ".js", ".ts"}
_SKIP_DIRS = {"custom_components", "backups", "www", "deps", "tts", "__pycache__"}


def _file_references(config_dir: str, pattern: re.Pattern) -> set[str]:
    """Look for direct references in local configuration and UI storage."""
    root = Path(config_dir)
    found = set()

    def failed(error: OSError) -> None:
        raise error

    for folder, directories, files in os.walk(root, onerror=failed):
        directories[:] = [
            name
            for name in directories
            if not name.startswith(".") and name not in _SKIP_DIRS
        ]
        for name in files:
            path = Path(folder, name)
            if (
                name in {"secrets.yaml", "secrets.yml"}
                or path.suffix not in _FILE_SUFFIXES
            ):
                continue
            found.update(
                match.group().lower()
                for match in pattern.finditer(path.read_text(encoding="utf-8-sig"))
            )

    for path in (root / ".storage").glob("*"):
        if path.name.startswith("lovelace") or path.name == "person":
            found.update(
                match.group().lower()
                for match in pattern.finditer(path.read_text(encoding="utf-8"))
            )
    return found


class AutomaticCleanup:
    """Accumulate observed absence and remove unreferenced registry candidates."""

    def __init__(self, coordinator) -> None:
        self.coordinator = coordinator
        self.entry = coordinator.config_entry
        self.hass = coordinator.hass
        self.store = Store(self.hass, 1, f"{DOMAIN}.cleanup.{self.entry.entry_id}")
        self.absence: dict[str, float] | None = None
        self._last_observation: float | None = None
        self._consecutive_observations = 0
        self._next_review = 0.0
        self.retired: dict[str, tuple[bool, str]] = {}
        self.expiry_days = self.entry.options.get(
            CONF_TRACKER_EXPIRY_DAYS, DEFAULT_TRACKER_EXPIRY_DAYS
        )

    def pause(self) -> None:
        """Stop accumulating evidence until there is another complete inventory."""
        self._last_observation = None
        self._consecutive_observations = 0

    def _present_in_home_assistant(self, entity_id: str) -> bool:
        state = self.hass.states.get(entity_id)
        return state is not None and state.state not in (
            "not_home",
            "unavailable",
            "unknown",
        )

    def _trackers(self):
        """Yield only trackers this entry created for RouterOS clients."""
        prefix = f"{self.coordinator.name.lower()}-host-"
        registry = er.async_get(self.hass)
        for entity in er.async_entries_for_config_entry(registry, self.entry.entry_id):
            if (
                entity.platform == DOMAIN
                and entity.domain == "device_tracker"
                and entity.unique_id.startswith(prefix)
            ):
                yield entity, entity.unique_id.removeprefix(prefix)

    def stale_trackers(self) -> list[str]:
        """Return trackers with enough accumulated successful absence."""
        if (
            self._consecutive_observations < REQUIRED_INVENTORIES
            or self.absence is None
        ):
            return []
        seconds = timedelta(days=self.expiry_days).total_seconds()
        return [
            entity.entity_id
            for entity, _ in self._trackers()
            if self.absence.get(entity.id, 0) >= seconds
            and not self._present_in_home_assistant(entity.entity_id)
        ]

    async def async_observe(self, present: set[str] | None) -> None:
        """Advance tracker absence only between consecutive successful reads."""
        if present is None:
            self.pause()
            return
        if self.absence is None:
            self.absence = await self.store.async_load() or {}
        now = monotonic()
        elapsed = 0.0
        if self._last_observation is not None:
            gap = now - self._last_observation
            interval = self.coordinator.option_scan_interval.total_seconds()
            if gap <= 2 * interval:
                elapsed = min(interval, gap)
            else:
                self._consecutive_observations = 0
        self._last_observation = now
        self._consecutive_observations = min(
            REQUIRED_INVENTORIES, self._consecutive_observations + 1
        )
        updated = {
            entity.id: (
                self.absence[entity.id] + elapsed if entity.id in self.absence else 0
            )
            for entity, client in self._trackers()
            if client not in present
            and not self._present_in_home_assistant(entity.entity_id)
        }
        if updated != self.absence:
            self.absence = updated
            self.store.async_delay_save(lambda: self.absence, 300)

    def allow_rediscovery(self, unique_id: str) -> bool:
        """Only rediscover a retired entity once a fresh inventory sees it."""
        is_tracker, suffix = self.retired[unique_id]
        inventory = (
            self.coordinator._client_inventory
            if is_tracker
            else self.coordinator._interface_inventory
        )
        if inventory is None or suffix not in inventory:
            return False
        self.retired.pop(unique_id)
        return True

    async def async_remove_candidates(self) -> None:
        """Remove candidates without direct Home Assistant references."""
        if self.entry.state.value != "loaded" or monotonic() < self._next_review:
            return
        preview = async_cleanup_preview(
            self.hass, self.entry.entry_id, self.coordinator
        )
        tracker_ids = set(preview["stale_trackers"])
        interface_ready = (
            preview["consecutive_successful_inventories"] == REQUIRED_INVENTORIES
        )
        entity_ids = tracker_ids | set(preview["stale_interface_entities"])
        device_ids = set(preview["devices_emptied_by_entity_removal"])
        if interface_ready:
            device_ids.update(preview["empty_devices"])
        if not entity_ids and not device_ids:
            return

        self._next_review = monotonic() + 3600
        registry = er.async_get(self.hass)
        devices = dr.async_get(self.hass)
        linked_devices = {
            candidate.device_id
            for entity_id in entity_ids
            if (candidate := registry.async_get(entity_id)) and candidate.device_id
        }
        pattern = re.compile(
            r"(?<![w.])(?:"
            + "|".join(
                re.escape(value) for value in (entity_ids | device_ids | linked_devices)
            )
            + r")(?![w.])",
            re.IGNORECASE,
        )
        try:
            referenced = await self.hass.async_add_executor_job(
                _file_references, self.hass.config.config_dir, pattern
            )
        except (OSError, UnicodeError):
            _LOGGER.warning(
                "Automatic cleanup skipped because local references could not be checked"
            )
            return
        for entry in self.hass.config_entries.async_entries():
            if entry.entry_id != self.entry.entry_id:
                data = json.dumps([dict(entry.data), dict(entry.options)], default=str)
                referenced.update(
                    match.group().lower() for match in pattern.finditer(data)
                )
        for domain in ("person", "group"):
            for state in self.hass.states.async_all(domain):
                attributes = json.dumps(dict(state.attributes), default=str)
                referenced.update(
                    match.group().lower() for match in pattern.finditer(attributes)
                )

        preview = async_cleanup_preview(
            self.hass, self.entry.entry_id, self.coordinator
        )
        eligible = set(preview["stale_trackers"]) | set(
            preview["stale_interface_entities"]
        )
        count = 0
        for entity_id in sorted(entity_ids & eligible):
            entity = registry.async_get(entity_id)
            if (
                entity is None
                or entity.config_entry_id != self.entry.entry_id
                or entity_id.lower() in referenced
                or (entity.device_id and entity.device_id.lower() in referenced)
            ):
                continue
            is_tracker = entity.domain == "device_tracker"
            for key in ("host",) if is_tracker else _INTERFACE_KEYS[entity.domain]:
                prefix = f"{self.coordinator.name.lower()}-{key}-"
                if entity.unique_id.startswith(prefix):
                    self.retired[entity.unique_id] = (
                        is_tracker,
                        entity.unique_id.removeprefix(prefix),
                    )
                    break
            registry.async_remove(entity_id)
            count += 1

        device_count = 0
        empty_now = async_cleanup_preview(
            self.hass, self.entry.entry_id, self.coordinator
        )["empty_devices"]
        for device_id in sorted(device_ids.intersection(empty_now)):
            if device_id.lower() not in referenced:
                devices.async_remove_device(device_id)
                device_count += 1
        if count or device_count:
            _LOGGER.info(
                "Automatic cleanup removed %d entities and %d empty devices",
                count,
                device_count,
            )
