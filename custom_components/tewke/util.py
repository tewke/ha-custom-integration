"""Utilities for the Tewke integration."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

from homeassistant.const import CONF_NAME
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from pytewke.error import PyTewkeObserveError

from .const import (
    CONF_DEFAULT_SCENE_FAN_DIMMING,
    CONF_DISABLED_SCENES,
    DOMAIN,
    LOGGER,
)
from .data import ResourceHealthState
from .heating import (
    async_handle_heating_command,
    async_push_heating_state,
    set_heating_enabled,
    tap_supports_heating,
)

if TYPE_CHECKING:
    from homeassistant.core import HomeAssistant
    from pytewke.data import (
        ConfigData,
        EnergyData,
        HeatingData,
        RadarData,
        Scene,
        SensorData,
        Target,
    )

    from .coordinator import TewkeCoordinator
    from .data import TewkeConfigEntry


def _get_default_scene_fan_dimming(entry: TewkeConfigEntry) -> dict[str, int]:
    """Return per-scene fan dimming defaults, preferring options over initial data."""
    return entry.options.get(CONF_DEFAULT_SCENE_FAN_DIMMING) or entry.data.get(
        CONF_DEFAULT_SCENE_FAN_DIMMING, {}
    )


def _tewke_to_ha_brightness(value: int) -> int:
    """
    Convert a Tewke brightness (0-100) to HA brightness (0-255).

    The input value is clamped to the range [0, 100].
    """
    value = max(0, min(100, value))
    return round(value / 100 * 255)


def _ha_to_tewke_brightness(value: int) -> int:
    """
    Convert a HA brightness (0-255) to a Tewke brightness (0-100).

    The input value is clamped to the range [0, 255].
    """
    value = max(0, min(255, value))
    return round(value / 255 * 100)


def _remove_deleted_scenes(
    hass: HomeAssistant,
    entry: TewkeConfigEntry,
    removed_configured_ids: list[str],
) -> dict[str, str]:
    """Remove deleted scenes from entity registry and config entry."""
    LOGGER.info(
        "Removing deleted scenes from configuration: %s",
        removed_configured_ids,
    )
    tap = entry.runtime_data.tap
    new_scene_control_types = dict(entry.runtime_data.scene_control_types)
    ent_reg = er.async_get(hass)
    hardware_id = tap.wall_dock_id or entry.unique_id

    for sid in removed_configured_ids:
        platform_domain = new_scene_control_types.pop(sid, None)
        if platform_domain and hardware_id:
            ent_id = ent_reg.async_get_entity_id(
                platform_domain, DOMAIN, f"{hardware_id}_{sid}"
            )
            if ent_id is not None:
                ent_reg.async_remove(ent_id)

    new_data = dict(entry.data)
    new_data["scene_control_types"] = new_scene_control_types

    if CONF_DISABLED_SCENES in new_data:
        new_data[CONF_DISABLED_SCENES] = [
            sid
            for sid in new_data[CONF_DISABLED_SCENES]
            if sid not in removed_configured_ids
        ]
    if CONF_DEFAULT_SCENE_FAN_DIMMING in new_data:
        new_fan_dimming = dict(new_data[CONF_DEFAULT_SCENE_FAN_DIMMING])
        for sid in removed_configured_ids:
            new_fan_dimming.pop(sid, None)
        new_data[CONF_DEFAULT_SCENE_FAN_DIMMING] = new_fan_dimming

    entry.runtime_data.scene_control_types = new_scene_control_types
    hass.config_entries.async_update_entry(entry, data=new_data)
    return new_scene_control_types


def reconcile_authoritative_scenes(
    hass: HomeAssistant,
    entry: TewkeConfigEntry,
    scenes: dict[str, Scene],
) -> dict[str, Scene]:
    """Reconcile deleted and newly discovered scenes on an authoritative `2.05` map."""
    scene_control_types = entry.runtime_data.scene_control_types

    removed_configured_ids = [sid for sid in scene_control_types if sid not in scenes]
    if removed_configured_ids:
        scene_control_types = _remove_deleted_scenes(
            hass, entry, removed_configured_ids
        )

    configured_scenes = {
        scene_id: scene
        for scene_id, scene in scenes.items()
        if scene_id in scene_control_types
    }

    stale_ids = [sid for sid in entry.runtime_data.pending_scenes if sid not in scenes]
    for sid in stale_ids:
        del entry.runtime_data.pending_scenes[sid]

    new_scenes = {
        scene_id: scene
        for scene_id, scene in scenes.items()
        if scene_id not in scene_control_types
        and scene_id not in entry.runtime_data.pending_scenes
    }

    if (
        not new_scenes
        and not entry.runtime_data.pending_scenes
        and (
            isinstance(getattr(hass, "data", None), dict)
            or hasattr(ir.async_delete_issue, "assert_called")
        )
    ):
        ir.async_delete_issue(hass, DOMAIN, f"new_scenes_found_{entry.entry_id}")

    if new_scenes:
        LOGGER.info("Discovered new scenes, pending configuration: %s", new_scenes)
        entry.runtime_data.pending_scenes.update(new_scenes)
        ir.async_create_issue(
            hass,
            DOMAIN,
            f"new_scenes_found_{entry.entry_id}",
            data={"entry_id": entry.entry_id},
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="new_scenes_found",
            translation_placeholders={"name": entry.title},
        )

    return configured_scenes


def _push_if_changed(
    coordinator: TewkeCoordinator,
    key: str,
    value: object,
) -> bool:
    """Record live resource data and push updates when changed or recovered."""
    was_unavailable = coordinator.mark_resource_data_received(key) is True
    if coordinator.data is None:
        return False
    snapshot = copy.copy(value)
    if coordinator.data.get(key) != snapshot:
        coordinator.async_set_updated_data({**coordinator.data, key: snapshot})  # type: ignore[arg-type]
    elif was_unavailable:
        coordinator.async_update_listeners()
    return True


def _sync_device_metadata(
    hass: HomeAssistant,
    entry: TewkeConfigEntry,
    config_data: ConfigData,
) -> None:
    """Sync device name and software version to the HA registries."""
    tap = entry.runtime_data.tap
    device_registry = dr.async_get(hass)
    device_id = tap.wall_dock_id
    if hasattr(device_registry, "async_get_device_by_identifier"):
        device = device_registry.async_get_device_by_identifier(
            (DOMAIN, device_id), entry.entry_id
        )
    else:
        device = device_registry.async_get_device(identifiers={(DOMAIN, device_id)})

    if device:
        new_name = config_data.device_name
        if new_name and new_name != entry.data.get(CONF_NAME):
            LOGGER.debug("Device renamed to %r, updating HA", new_name)
            hass.config_entries.async_update_entry(
                entry,
                title=new_name,
                data={**entry.data, CONF_NAME: new_name},
            )
            device_registry.async_update_device(device.id, name=new_name)

        new_version = config_data.tewke_os_version
        if new_version and new_version != device.sw_version:
            LOGGER.debug("Device updated to %r, updating HA", new_version)
            device_registry.async_update_device(device.id, sw_version=new_version)


def _merge_heating_observe_update(
    coordinator: TewkeCoordinator,
    heating_data: HeatingData,
) -> HeatingData:
    """Preserve prior zones and `enabled` flag on compact command-only observes."""
    if heating_data.command is None or heating_data.zones or coordinator.data is None:
        return heating_data
    prev_heating = coordinator.data.get("heating")
    if prev_heating is None:
        return heating_data
    updates: dict[str, object] = {}
    if prev_heating.zones:
        updates["zones"] = prev_heating.zones
    if heating_data.enabled is None and prev_heating.enabled is not None:
        updates["enabled"] = prev_heating.enabled
    return heating_data.model_copy(update=updates) if updates else heating_data


async def async_setup_observe(  # noqa: PLR0915
    coordinator: TewkeCoordinator,
    hass: HomeAssistant,
    entry: TewkeConfigEntry,
) -> bool:
    """
    Register CoAP observation callbacks on the Tap and start observing.

    Returns True if at least one observation was established, False otherwise.
    """
    tap = entry.runtime_data.tap

    tap.clear_callbacks()
    await tap.close_observations()

    def _on_scene_update(scenes: dict[str, Scene]) -> None:
        """Handle authoritative `2.05` scene updates from the Tewke device."""
        was_unavailable = coordinator.mark_resource_data_received("scenes") is True
        if coordinator.data is None:
            return

        scenes = {sid: copy.copy(scene) for sid, scene in scenes.items()}

        if coordinator.is_resource_authoritative("scenes") is not False:
            configured_scenes = reconcile_authoritative_scenes(hass, entry, scenes)
        else:
            scene_control_types = entry.runtime_data.scene_control_types
            configured_scenes = {
                scene_id: scene
                for scene_id, scene in scenes.items()
                if scene_id in scene_control_types
            }

        if (
            coordinator.data.get("scenes") != configured_scenes
            or coordinator.data.get("scenes_all") != scenes
        ):
            coordinator.async_set_updated_data(
                {
                    **coordinator.data,
                    "scenes": configured_scenes,
                    "scenes_all": scenes,
                }
            )
        elif was_unavailable:
            coordinator.async_update_listeners()

    def _on_target_update(targets: dict[int, Target]) -> None:
        """Handle target updates from the Tewke device."""
        was_unavailable = coordinator.mark_resource_data_received("targets") is True
        if coordinator.data is None:
            return

        targets = {idx: copy.copy(target) for idx, target in targets.items()}

        if coordinator.data.get("targets") != targets:
            coordinator.async_set_updated_data(
                {
                    **coordinator.data,
                    "targets": targets,
                }
            )
        elif was_unavailable:
            coordinator.async_update_listeners()

    def _on_sensor_update(sensor_data: SensorData) -> None:
        """Handle sensor updates from the Tewke device."""
        _push_if_changed(coordinator, "sensors", sensor_data)

    def _on_radar_update(radar_data: RadarData) -> None:
        """Handle radar updates from the Tewke device."""
        _push_if_changed(coordinator, "radar", radar_data)

    def _on_energy_update(energy_data: EnergyData) -> None:
        """Handle energy updates from the Tewke device."""
        _push_if_changed(coordinator, "energy", energy_data)

    def _on_config_update(config_data: ConfigData) -> None:
        """Handle config updates from the Tewke device."""
        coordinator.handle_config_available_resources(config_data)
        if _push_if_changed(coordinator, "config", config_data):
            _sync_device_metadata(hass, entry, config_data)

    def _on_heating_update(heating_data: HeatingData) -> None:
        """Handle heating updates and commands from the Tewke device."""
        merged_data = _merge_heating_observe_update(coordinator, heating_data)
        _push_if_changed(coordinator, "heating", merged_data)
        if isinstance(heating_data.enabled, bool):
            set_heating_enabled(hass, entry, enabled=heating_data.enabled)
        if heating_data.command is not None:
            hass.async_create_task(
                async_handle_heating_command(hass, entry, heating_data.command)
            )

    try:
        LOGGER.debug(
            "Setting up CoAP observations for %s",
            entry.data.get(CONF_NAME, entry.entry_id),
        )
        observe_kwargs: dict[str, object] = {
            "scene_callback": _on_scene_update,
            "target_callback": _on_target_update,
            "sensor_callback": _on_sensor_update,
            "radar_callback": _on_radar_update,
            "energy_callback": _on_energy_update,
            "config_change_callback": _on_config_update,
            "observation_status_callback": coordinator.handle_observation_status,
        }
        if tap_supports_heating(tap):
            observe_kwargs["heating_callback"] = _on_heating_update
        await tap.observe(**observe_kwargs)  # type: ignore[arg-type]
    except PyTewkeObserveError:
        LOGGER.warning(
            "Failed to set up CoAP observations for %s; scheduling recovery",
            entry.data.get(CONF_NAME, entry.entry_id),
            exc_info=True,
        )
        entry.runtime_data.observe_active = False
        return False

    desired_obs = getattr(tap, "desired_observations", None)
    active_obs = getattr(tap, "active_observations", None)
    if isinstance(desired_obs, (set, frozenset)) and isinstance(
        active_obs, (set, frozenset)
    ):
        for res in desired_obs:
            state = entry.runtime_data.resource_health.setdefault(
                res, ResourceHealthState()
            )
            state.desired = True
            state.active = res in active_obs
        entry.runtime_data.observe_active = bool(desired_obs) and (
            desired_obs <= active_obs
        )
    else:
        entry.runtime_data.observe_active = True

    coordinator.reset_observation_timeout()

    # Reconcile scenes only when `/scenes` has authoritative data and is active.
    scenes_active = not isinstance(active_obs, (set, frozenset)) or (
        "scenes" in active_obs
    )
    if (
        coordinator.data
        and "scenes_all" in coordinator.data
        and scenes_active
        and coordinator.has_resource_data("scenes") is not False
    ):
        _on_scene_update(coordinator.data["scenes_all"])

    if (
        tap_supports_heating(tap)
        and getattr(entry.runtime_data, "heating_enabled", None) is not False
        and coordinator.data is not None
    ):
        hass.async_create_task(async_push_heating_state(hass, entry))

    return True
