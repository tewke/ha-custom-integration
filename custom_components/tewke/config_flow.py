"""Config flow for the Tewke integration."""

from __future__ import annotations

import copy
from typing import TYPE_CHECKING

import pytewke
import voluptuous as vol
from aiocoap import Code as coapCode
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.const import CONF_HOST, CONF_NAME
from homeassistant.core import callback
from homeassistant.data_entry_flow import section
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import selector
from pytewke.data import Scene
from pytewke.error import BasePyTewkeError, PyTewkeCoapError

from .const import (
    CONF_CLIMATE_ENTITIES,
    CONF_DEFAULT_SCENE_FAN_DIMMING,
    CONF_DISABLED_SCENES,
    CONF_PRIMARY_CLIMATE_ENTITY,
    DEFAULT_SCENE_FAN_DIMMING,
    DOMAIN,
    LOGGER,
)
from .heating import (
    async_fetch_and_resolve_heating_enabled,
    get_configured_climate_entities,
    get_configured_primary_climate_entity,
    set_heating_enabled,
    tap_supports_heating,
)
from .util import _get_default_scene_fan_dimming

if TYPE_CHECKING:
    from typing import Any

    from homeassistant.config_entries import ConfigEntry
    from homeassistant.helpers.service_info.zeroconf import ZeroconfServiceInfo
    from pytewke.data import HeatingData

    from .coordinator import TewkeCoordinator

_CONTROL_TYPE_OPTIONS = [
    selector.SelectOptionDict(value="light", label="Light"),
    selector.SelectOptionDict(value="switch", label="Switch"),
    selector.SelectOptionDict(value="fan", label="Fan"),
]

_FAN_SPEED_SELECTOR = selector.NumberSelector(
    selector.NumberSelectorConfig(
        min=1,
        max=100,
        step=1,
        mode=selector.NumberSelectorMode.SLIDER,
    )
)

_CLIMATE_ENTITIES_SELECTOR = selector.EntitySelector(
    selector.EntitySelectorConfig(
        domain="climate",
        multiple=True,
    )
)

_PRIMARY_CLIMATE_ENTITY_SELECTOR = selector.EntitySelector(
    selector.EntitySelectorConfig(
        domain="climate",
        multiple=False,
    )
)


def _build_unique_scene_labels(scenes: dict[str, Scene]) -> dict[str, str]:
    """Return a mapping of unique form field label -> scene_id."""
    name_counts: dict[str, int] = {}
    for scene in scenes.values():
        name_counts[scene.name] = name_counts.get(scene.name, 0) + 1

    label_to_id: dict[str, str] = {}
    for scene_id, scene in scenes.items():
        label = (
            f"{scene.name} ({scene_id[-4:]})"
            if name_counts[scene.name] > 1
            else scene.name
        )
        label_to_id[label] = scene_id
    return label_to_id


def _parse_climate_selection(
    user_input: dict[str, Any],
    existing_entities: list[str],
) -> tuple[list[str], str | None]:
    """Normalise selected climate entities and primary room entity from form input."""
    raw_entities = user_input.get(CONF_CLIMATE_ENTITIES) or []
    cleaned_entities = (
        [str(e) for e in raw_entities if isinstance(e, str)]
        if isinstance(raw_entities, list)
        else []
    )
    raw_primary = user_input.get(CONF_PRIMARY_CLIMATE_ENTITY)
    primary_entity = (
        raw_primary if isinstance(raw_primary, str) and raw_primary else None
    )
    if not cleaned_entities:
        if not existing_entities and primary_entity:
            cleaned_entities = [primary_entity]
        else:
            primary_entity = None
    elif primary_entity and primary_entity not in cleaned_entities:
        primary_entity = None
    return cleaned_entities, primary_entity


class TewkeConfigFlow(ConfigFlow, domain=DOMAIN):
    """Handle a config flow for Tewke."""

    VERSION = 1

    _discovered_host: str
    _discovered_name: str
    _room_name: str | None = None
    _scene_control_types: dict[str, str]
    _default_scene_fan_dimming: dict[str, int]
    _disabled_scenes: list[str]
    _climate_entities: list[str]
    _primary_climate_entity: str | None = None
    _tap_heating_data: HeatingData | None = None
    _scenes: dict[str, Scene]
    _tap: pytewke.Tap | None = None

    @staticmethod
    @callback
    def async_get_options_flow(_config_entry: ConfigEntry) -> TewkeOptionsFlow:
        """Return the Options flow handler."""
        return TewkeOptionsFlow()

    async def async_step_user(
        self,
        _user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Show automatic discovery instructions before manual setup."""
        return self.async_show_menu(
            step_id="user",
            menu_options=["auto_discovery", "manual"],
        )

    async def async_step_auto_discovery(
        self,
        _user_input: dict[str, Any] | None = None,
    ) -> ConfigFlowResult:
        """Close user-initiated setup so Home Assistant can auto-discover Taps."""
        return self.async_abort(reason="auto_discovery")

    async def async_step_manual(
        self,
        user_input: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Handle manual IP address or hostname entry as an advanced fallback."""
        errors: dict[str, str] = {}
        if user_input is not None:
            host = user_input[CONF_HOST].strip()
            if not host:
                errors["base"] = "cannot_connect"
            else:
                tap = pytewke.Tap(host)
                try:
                    await tap.discover()
                    config = await tap.get_config()
                except (BasePyTewkeError, TimeoutError) as err:
                    LOGGER.debug(
                        "Failed to connect to Tewke device at %s: %s", host, err
                    )
                    await tap.close()
                    errors["base"] = "cannot_connect"
                else:
                    unique_id = config.hardware_id or tap.wall_dock_id
                    if not unique_id:
                        await tap.close()
                        return self.async_abort(reason="cannot_identify")

                    await self.async_set_unique_id(unique_id, raise_on_progress=False)
                    self._abort_if_unique_id_configured(
                        updates={CONF_HOST: host},
                        reload_on_update=False,
                    )

                    self._tap = tap
                    self._discovered_host = host
                    self._discovered_name = config.device_name or f"Tewke ({host})"
                    self._room_name = config.room_name
                    return await self.async_step_confirm_control_types()

        return self.async_show_form(
            step_id="manual",
            data_schema=vol.Schema({vol.Required(CONF_HOST): str}),
            errors=errors,
            last_step=False,
        )

    async def async_step_reconfigure(
        self,
        _user_input: dict[str, str] | None = None,
    ) -> ConfigFlowResult:
        """Handle a reconfiguration flow initialised by the user."""
        entry = self._get_reconfigure_entry()
        self._discovered_host = entry.data[CONF_HOST]
        self._discovered_name = entry.data[CONF_NAME]
        self._room_name = entry.data.get("room_name")
        self._scene_control_types = entry.data.get("scene_control_types", {})
        self._disabled_scenes = list(entry.data.get(CONF_DISABLED_SCENES, []))
        self._default_scene_fan_dimming = _get_default_scene_fan_dimming(entry)
        self._climate_entities = get_configured_climate_entities(entry)
        self._primary_climate_entity = get_configured_primary_climate_entity(entry)
        return await self.async_step_confirm_control_types()

    async def async_step_zeroconf(
        self, discovery_info: ZeroconfServiceInfo
    ) -> ConfigFlowResult:
        """Handle zeroconf discovery."""
        LOGGER.debug("Zeroconf discovery: %s", discovery_info)

        unique_id = discovery_info.properties.get("hardwareId")
        if not unique_id:
            LOGGER.error("Failed to get unique ID from mDNS TXT records")
            return self.async_abort(reason="cannot_identify")

        await self.async_set_unique_id(unique_id)
        self._abort_if_unique_id_configured(
            updates={CONF_HOST: discovery_info.host},
            reload_on_update=False,
        )

        self._discovered_host = discovery_info.host
        self._discovered_name = discovery_info.properties.get(
            "name"
        ) or discovery_info.name.replace("._tewke-coap._udp.local.", "")
        self._room_name = discovery_info.properties.get("room") or None

        display_name = (
            f"{self._discovered_name} ({self._room_name})"
            if self._room_name
            else self._discovered_name
        )
        self.context["title_placeholders"] = {"name": display_name}
        return await self.async_step_zeroconf_confirm()

    async def async_step_zeroconf_confirm(
        self, user_input: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Confirm the discovered device and proceed to scene setup."""
        if user_input is not None:
            return await self.async_step_confirm_control_types()

        room_suffix = f", in room **{self._room_name}**" if self._room_name else ""
        return self.async_show_form(
            step_id="zeroconf_confirm",
            description_placeholders={
                "name": self._discovered_name,
                "room_suffix": room_suffix,
            },
            last_step=False,
        )

    async def _async_close_tap(self) -> None:
        """Close the temporary Tap client if one was created during the flow."""
        if self._tap is not None:
            await self._tap.close()
            self._tap = None

    async def _async_fetch_scenes_for_flow(
        self, tap: pytewke.Tap
    ) -> dict[str, Scene] | None:
        """Discover resources and fetch scenes, tolerating offline 5.03/timeout."""
        try:
            if not tap.resources:
                await tap.discover()
        except (BasePyTewkeError, TimeoutError) as err:
            LOGGER.error(
                "Error communicating with Tewke device at %s: %s",
                self._discovered_host,
                err,
            )
            await self._async_close_tap()
            return None

        try:
            return await tap.get_scenes()
        except (PyTewkeCoapError, TimeoutError) as err:
            if isinstance(err, TimeoutError) or (
                err.response_code == coapCode.SERVICE_UNAVAILABLE
            ):
                LOGGER.warning(
                    "Scenes unavailable on %s during config flow (%s); "
                    "continuing with local setup",
                    self._discovered_host,
                    err,
                )
                return {}
            LOGGER.error(
                "Error communicating with Tewke device at %s: %s",
                self._discovered_host,
                err,
            )
            await self._async_close_tap()
            return None
        except BasePyTewkeError as err:
            LOGGER.error(
                "Error communicating with Tewke device at %s: %s",
                self._discovered_host,
                err,
            )
            await self._async_close_tap()
            return None

    async def async_step_confirm_control_types(
        self, user_input: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Assign a Home Assistant platform type to each scene."""
        tap = self._tap if self._tap is not None else pytewke.Tap(self._discovered_host)
        self._tap = tap

        if user_input is None:
            fetched_scenes = await self._async_fetch_scenes_for_flow(tap)
            if fetched_scenes is None:
                return self.async_abort(reason="cannot_connect")
            scenes = fetched_scenes
            self._scenes = scenes
        else:
            scenes = getattr(self, "_scenes", None) or {}

        LOGGER.debug("Discovered scenes: %s", scenes)
        label_to_id = _build_unique_scene_labels(scenes)

        if user_input is not None:
            scene_configs = user_input.items()
            self._scene_control_types = {}
            self._disabled_scenes = []

            for name, config in scene_configs:
                if name not in label_to_id:
                    continue

                if not isinstance(config, dict) or not all(
                    isinstance(k, str) and isinstance(v, (str, bool))
                    for k, v in config.items()
                ):
                    continue

                scene_id = label_to_id[name]
                self._scene_control_types[scene_id] = config["Control type"]
                if not config["Enabled"]:
                    self._disabled_scenes.append(scene_id)

            if "fan" in self._scene_control_types.values() and [
                sceneid
                for sceneid, scene_type in self._scene_control_types.items()
                if scene_type == "fan" and sceneid not in self._disabled_scenes
            ]:
                return await self.async_step_fan_default_speeds()

            self._default_scene_fan_dimming = {}
            return await self._async_next_after_scenes()

        if not scenes:
            return await self._async_next_after_scenes()

        fields: dict = {}
        existing_types = getattr(self, "_scene_control_types", {})
        existing_disabled = getattr(self, "_disabled_scenes", [])
        for label, scene_id in label_to_id.items():
            fields[vol.Required(label)] = section(
                vol.Schema(
                    {
                        vol.Optional(
                            "Enabled", default=scene_id not in existing_disabled
                        ): selector.BooleanSelector(),
                        vol.Required(
                            "Control type",
                            default=existing_types.get(scene_id, "light"),
                        ): selector.SelectSelector(
                            selector.SelectSelectorConfig(
                                options=_CONTROL_TYPE_OPTIONS,
                                mode=selector.SelectSelectorMode.DROPDOWN,
                            )
                        ),
                    }
                )
            )
        return self.async_show_form(
            step_id="confirm_control_types",
            data_schema=vol.Schema(fields),
            last_step=False,
        )

    async def async_step_fan_default_speeds(
        self, user_input: dict[str, float] | None = None
    ) -> ConfigFlowResult:
        """Set a default scene dimming value for each fan scene."""
        fan_scenes = {
            scene_id: self._scenes[scene_id]
            for scene_id, ct in self._scene_control_types.items()
            if ct == "fan"
            and scene_id in self._scenes
            and scene_id not in self._disabled_scenes
        }
        label_to_id = _build_unique_scene_labels(fan_scenes)

        if user_input is not None:
            self._default_scene_fan_dimming = {
                label_to_id[name]: int(value)
                for name, value in user_input.items()
                if name in label_to_id
            }
            return await self._async_next_after_scenes()

        existing_dimming = getattr(self, "_default_scene_fan_dimming", {})

        return self.async_show_form(
            step_id="fan_default_speeds",
            data_schema=vol.Schema(
                {
                    vol.Required(
                        label,
                        default=existing_dimming.get(
                            scene_id, DEFAULT_SCENE_FAN_DIMMING
                        ),
                    ): _FAN_SPEED_SELECTOR
                    for label, scene_id in label_to_id.items()
                }
            ),
            last_step=False,
        )

    async def _async_next_after_scenes(self) -> ConfigFlowResult:
        """Proceed to heating setup if enabled on the Tap, else confirmation."""
        if self._tap is not None and tap_supports_heating(self._tap):
            (
                resolved,
                tap_heating,
                had_error,
            ) = await async_fetch_and_resolve_heating_enabled(self._tap)
            self._tap_heating_data = tap_heating
            show_heating = (
                resolved
                if isinstance(resolved, bool)
                else (
                    bool(getattr(self, "_climate_entities", None))
                    if had_error
                    else True
                )
            )
            if show_heating:
                return await self.async_step_heating()
        return await self.async_step_confirmation()

    async def async_step_heating(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Select HA climate entities to display on the Tap Heating Screen."""
        existing_entities: list[str] = getattr(self, "_climate_entities", [])
        existing_primary: str | None = getattr(self, "_primary_climate_entity", None)

        if user_input is not None:
            (
                self._climate_entities,
                self._primary_climate_entity,
            ) = _parse_climate_selection(user_input, existing_entities)
            return await self.async_step_confirmation()

        if not existing_entities and self._tap is not None:
            tap_heating = getattr(self, "_tap_heating_data", None)
            if tap_heating is None:
                try:
                    tap_heating = await self._tap.get_heating()
                except BasePyTewkeError, TimeoutError:
                    LOGGER.debug("Unable to read existing heating state from Tap")
            if tap_heating is not None and tap_heating.active and tap_heating.zones:
                existing_entities = list(tap_heating.zones.keys())
                existing_primary = next(
                    (z.id for z in tap_heating.zones.values() if z.is_this_room),
                    None,
                )
                self._climate_entities = existing_entities
                self._primary_climate_entity = existing_primary

        schema_fields: dict[Any, Any] = {
            vol.Optional(
                CONF_CLIMATE_ENTITIES,
                default=[],
                description={"suggested_value": existing_entities},
            ): _CLIMATE_ENTITIES_SELECTOR,
            vol.Optional(
                CONF_PRIMARY_CLIMATE_ENTITY,
                description={"suggested_value": existing_primary},
            ): _PRIMARY_CLIMATE_ENTITY_SELECTOR,
        }

        return self.async_show_form(
            step_id="heating",
            data_schema=vol.Schema(schema_fields),
            last_step=False,
        )

    async def async_step_confirmation(
        self, user_input: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Show confirmation before creating or updating the config entry."""
        if user_input is not None:
            await self._async_close_tap()
            data = {
                CONF_HOST: self._discovered_host,
                CONF_NAME: self._discovered_name,
                "room_name": self._room_name,
                "scene_control_types": getattr(self, "_scene_control_types", None)
                or {},
                CONF_DEFAULT_SCENE_FAN_DIMMING: getattr(
                    self, "_default_scene_fan_dimming", {}
                ),
                CONF_DISABLED_SCENES: getattr(self, "_disabled_scenes", []),
                CONF_CLIMATE_ENTITIES: getattr(self, "_climate_entities", []),
                CONF_PRIMARY_CLIMATE_ENTITY: getattr(
                    self, "_primary_climate_entity", None
                ),
            }

            if self.source == SOURCE_RECONFIGURE:
                entry = self._get_reconfigure_entry()
                options = dict(entry.options)
                options.pop(CONF_DEFAULT_SCENE_FAN_DIMMING, None)
                options.pop(CONF_CLIMATE_ENTITIES, None)
                options.pop(CONF_PRIMARY_CLIMATE_ENTITY, None)

                self.hass.config_entries.async_update_entry(
                    entry,
                    data=data,
                    options=options,
                )
                self.hass.config_entries.async_schedule_reload(entry.entry_id)
                return self.async_abort(reason="reconfigure_successful")

            return self.async_create_entry(
                title=self._discovered_name,
                data=data,
            )

        step_id = (
            "reconfigure_confirmation"
            if self.source == SOURCE_RECONFIGURE
            else "confirmation"
        )
        return self.async_show_form(
            step_id=step_id,
            description_placeholders={"name": self._discovered_name},
            last_step=True,
        )

    async def async_step_reconfigure_confirmation(
        self, user_input: dict[str, str] | None = None
    ) -> ConfigFlowResult:
        """Show confirmation before saving reconfiguration changes."""
        return await self.async_step_confirmation(user_input)


class TewkeOptionsFlow(OptionsFlow):
    """Handle options for the Tewke integration."""

    def _resolve_fan_scenes(
        self,
        entry: ConfigEntry,
        scenes: dict[str, Scene],
        scene_control_types: dict[str, str],
        disabled_scenes: list[str],
        tap: pytewke.Tap | None,
    ) -> dict[str, Scene]:
        """Return enabled fan scenes, falling back to EntityRegistry names offline."""
        fan_scenes = {
            scene_id: scene
            for scene_id, scene in scenes.items()
            if scene_control_types.get(scene_id) == "fan"
            and scene_id not in disabled_scenes
        }
        if fan_scenes:
            return fan_scenes
        configured_fan_ids = [
            sid
            for sid, stype in scene_control_types.items()
            if stype == "fan" and sid not in disabled_scenes
        ]
        if not configured_fan_ids:
            return fan_scenes
        ent_reg = (
            er.async_get(self.hass) if getattr(self, "hass", None) is not None else None
        )
        hardware_id = (
            getattr(tap, "wall_dock_id", None) if tap is not None else None
        ) or entry.unique_id
        for sid in configured_fan_ids:
            stored_name = sid
            if ent_reg is not None and hardware_id:
                ent_id = ent_reg.async_get_entity_id(
                    "fan", DOMAIN, f"{hardware_id}_{sid}"
                )
                reg_entry = ent_reg.async_get(ent_id) if ent_id else None
                if reg_entry is not None and reg_entry.original_name:
                    stored_name = reg_entry.original_name
            fan_scenes[sid] = Scene(
                id=sid, name=stored_name, isActive=False, brightness=0
            )
        return fan_scenes

    async def _async_resolve_options_heating(
        self,
        entry: ConfigEntry,
        tap: Any,
        coordinator: TewkeCoordinator | None,
        runtime_data: Any,
    ) -> tuple[bool, HeatingData | None]:
        """Re-check heating enablement when opening the options flow."""
        if tap is None or not tap_supports_heating(tap):
            return False, None

        config_data = (
            coordinator.data.get("config") if coordinator and coordinator.data else None
        )
        prior_enabled = getattr(runtime_data, "heating_enabled", None)
        (
            resolved,
            fresh_heating,
            had_error,
        ) = await async_fetch_and_resolve_heating_enabled(tap, config_data=config_data)
        if (
            fresh_heating is not None
            and coordinator is not None
            and coordinator.data is not None
        ):
            coordinator.data = {**coordinator.data, "heating": copy.copy(fresh_heating)}
        if isinstance(resolved, bool):
            set_heating_enabled(self.hass, entry, enabled=resolved)
            return resolved, fresh_heating
        if had_error:
            fallback = (
                prior_enabled
                if isinstance(prior_enabled, bool)
                else bool(get_configured_climate_entities(entry))
            )
            return fallback, fresh_heating
        return prior_enabled is not False, fresh_heating

    def _build_heating_options_fields(
        self,
        entry: ConfigEntry,
        coordinator: TewkeCoordinator | None,
    ) -> dict[Any, Any]:
        """Build climate entity selector schema fields with live/cached defaults."""
        existing_entities = get_configured_climate_entities(entry)
        existing_primary = get_configured_primary_climate_entity(entry)
        if (
            not existing_entities
            and CONF_CLIMATE_ENTITIES not in entry.options
            and CONF_CLIMATE_ENTITIES not in entry.data
        ):
            tap_heating = getattr(self, "_fresh_heating", None) or (
                coordinator.data.get("heating")
                if coordinator is not None and coordinator.data
                else None
            )
            if tap_heating is not None and tap_heating.active and tap_heating.zones:
                existing_entities = list(tap_heating.zones.keys())
                existing_primary = next(
                    (z.id for z in tap_heating.zones.values() if z.is_this_room),
                    None,
                )
        return {
            vol.Optional(
                CONF_CLIMATE_ENTITIES,
                default=[],
                description={"suggested_value": existing_entities},
            ): _CLIMATE_ENTITIES_SELECTOR,
            vol.Optional(
                CONF_PRIMARY_CLIMATE_ENTITY,
                description={"suggested_value": existing_primary},
            ): _PRIMARY_CLIMATE_ENTITY_SELECTOR,
        }

    async def async_step_init(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage fan default speed and heating climate entity options."""
        return await self._async_handle_options(user_input)

    async def async_step_fan_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage default fan scene dimming options."""
        return await self._async_handle_options(user_input)

    async def async_step_heating_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Manage Tap climate entity options."""
        return await self._async_handle_options(user_input)

    async def _async_handle_options(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Render and save the active options step for this Tap."""
        entry = self.config_entry
        scene_control_types: dict[str, str] = entry.data.get("scene_control_types", {})
        disabled_scenes = entry.data.get(CONF_DISABLED_SCENES, [])

        runtime_data = getattr(entry, "runtime_data", None)
        coordinator: TewkeCoordinator | None = getattr(
            runtime_data, "coordinator", None
        )
        tap = getattr(runtime_data, "tap", None)
        if user_input is None:
            supports_heating, fresh_heating = await self._async_resolve_options_heating(
                entry, tap, coordinator, runtime_data
            )
            self._supports_heating = supports_heating
            self._fresh_heating = fresh_heating
        else:
            cached_supports = getattr(self, "_supports_heating", None)
            supports_heating = (
                cached_supports
                if isinstance(cached_supports, bool)
                else (
                    tap is not None
                    and tap_supports_heating(tap)
                    and getattr(runtime_data, "heating_enabled", None) is not False
                )
            )

        scenes: dict[str, Scene] = (
            coordinator.data["scenes"] if coordinator and coordinator.data else {}
        )
        fan_scenes = self._resolve_fan_scenes(
            entry, scenes, scene_control_types, disabled_scenes, tap
        )

        if not fan_scenes and not supports_heating:
            return self.async_abort(reason="no_fan_scenes")

        current_speeds = _get_default_scene_fan_dimming(entry)
        label_to_id = _build_unique_scene_labels(fan_scenes)

        if user_input is not None:
            options_data: dict[str, Any] = dict(entry.options)
            if fan_scenes:
                options_data[CONF_DEFAULT_SCENE_FAN_DIMMING] = {
                    label_to_id[name]: int(value)
                    for name, value in user_input.items()
                    if name in label_to_id
                }
            if supports_heating:
                (
                    options_data[CONF_CLIMATE_ENTITIES],
                    options_data[CONF_PRIMARY_CLIMATE_ENTITY],
                ) = _parse_climate_selection(
                    user_input,
                    get_configured_climate_entities(entry),
                )
            return self.async_create_entry(data=options_data)

        schema_fields: dict[Any, Any] = {
            vol.Required(
                label,
                default=current_speeds.get(scene_id, DEFAULT_SCENE_FAN_DIMMING),
            ): _FAN_SPEED_SELECTOR
            for label, scene_id in label_to_id.items()
        }

        if supports_heating:
            schema_fields.update(self._build_heating_options_fields(entry, coordinator))

        if fan_scenes and supports_heating:
            step_id = "init"
        elif supports_heating:
            step_id = "heating_options"
        else:
            step_id = "fan_options"

        return self.async_show_form(
            step_id=step_id,
            data_schema=vol.Schema(schema_fields),
            last_step=True,
        )
