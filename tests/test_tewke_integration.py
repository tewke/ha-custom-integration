"""Unit tests for the Tewke custom integration."""

# ruff: noqa: PLR2004, PT027, S101, SLF001

from __future__ import annotations

import unittest
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.components.sensor import SensorDeviceClass
from homeassistant.const import (
    CONF_HOST,
    CONF_NAME,
    EntityCategory,
    UnitOfTemperature,
)
from homeassistant.core import EVENT_STATE_CHANGED, HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryNotReady, HomeAssistantError
from homeassistant.helpers.entity import DATA_CUSTOMIZE, EntityPlatformState
from pytewke.data import (
    ConfigData,
    EnergyData,
    EnergyOverrideData,
    HeatingCommandData,
    HeatingData,
    RadarData,
    Scene,
    SensorData,
    Target,
    UpdateStatus,
)
from pytewke.error import PyTewkeCoapError, PyTewkeDiscoveryError

from custom_components.tewke import async_reload_entry, async_setup_entry
from custom_components.tewke.binary_sensor import TewkeScreenBinarySensor
from custom_components.tewke.button import TewkeRestartButton
from custom_components.tewke.config_flow import (
    TewkeConfigFlow,
    TewkeOptionsFlow,
    _build_unique_scene_labels,
)
from custom_components.tewke.const import (
    CONF_CLIMATE_ENTITIES,
    CONF_PRIMARY_CLIMATE_ENTITY,
    DOMAIN,
)
from custom_components.tewke.coordinator import TewkeCoordinator
from custom_components.tewke.data import TewkeData
from custom_components.tewke.diagnostics import async_get_config_entry_diagnostics
from custom_components.tewke.heating import (
    async_handle_heating_command,
    async_push_heating_state,
    async_setup_climate_state_listener,
    build_heating_zones,
    tap_supports_heating,
)
from custom_components.tewke.number import TewkeEnergyOverrideNumber
from custom_components.tewke.scene import (
    TewkeSceneFan,
    TewkeSceneLight,
    TewkeSceneSwitch,
)
from custom_components.tewke.sensor import (
    CONFIG_SENSOR_DESCRIPTIONS,
    RADAR_SENSOR_DESCRIPTIONS,
    TewkeConfigSensor,
    TewkeRadarSensor,
)
from custom_components.tewke.sensor import (
    async_setup_entry as async_setup_sensor_entry,
)
from custom_components.tewke.target import TewkeTargetLight
from custom_components.tewke.util import (
    _ha_to_tewke_brightness,
    _sync_device_metadata,
    _tewke_to_ha_brightness,
    async_setup_observe,
)


def _make_mock_entry(
    *,
    entry_id: str = "entry_1",
    unique_id: str = "dock_123",
    host: str = "192.168.1.50",
    name: str = "Living Room Tap",
    scene_control_types: dict[str, str] | None = None,
) -> MagicMock:
    entry = MagicMock()
    entry.entry_id = entry_id
    entry.unique_id = unique_id
    entry.title = name
    entry.data = {
        CONF_HOST: host,
        CONF_NAME: name,
        "room_name": "Living Room",
        "scene_control_types": scene_control_types or {"s1": "light", "s2": "fan"},
    }
    entry.options = {}
    return entry


class TestBrightnessAndLabels(unittest.TestCase):
    """Test utility functions and scene label deduplication."""

    def test_brightness_conversions(self) -> None:
        """Test converting brightness between Tewke (0-100) and HA (0-255)."""
        assert _tewke_to_ha_brightness(0) == 0
        assert _tewke_to_ha_brightness(100) == 255
        assert _ha_to_tewke_brightness(0) == 0
        assert _ha_to_tewke_brightness(255) == 100

    def test_unique_scene_labels_disambiguates_duplicates(self) -> None:
        """Test duplicate scene names get unique suffixes."""
        scenes = {
            "aaaa1111": Scene(
                id="aaaa1111", name="Evening", isActive=False, brightness=50
            ),
            "bbbb2222": Scene(
                id="bbbb2222", name="Evening", isActive=True, brightness=80
            ),
            "cccc3333": Scene(
                id="cccc3333", name="Bright", isActive=False, brightness=100
            ),
        }
        labels = _build_unique_scene_labels(scenes)
        assert labels["Evening (1111)"] == "aaaa1111"
        assert labels["Evening (2222)"] == "bbbb2222"
        assert labels["Bright"] == "cccc3333"


class TestSetupAndCoordinator(unittest.IsolatedAsyncioTestCase):
    """Test entry setup, coordinator refresh, and observation deduplication."""

    async def test_setup_entry_timeout_closes_tap_and_raises_not_ready(self) -> None:
        """Verify TimeoutError during discover closes tap and raises not-ready."""
        hass = MagicMock()
        entry = _make_mock_entry()

        with patch("custom_components.tewke.pytewke.Tap") as mock_tap_cls:
            mock_tap = mock_tap_cls.return_value
            mock_tap.discover = AsyncMock(side_effect=TimeoutError("timed out"))
            mock_tap.close = AsyncMock()

            with self.assertRaises(ConfigEntryNotReady):
                await async_setup_entry(hass, entry)

            mock_tap.close.assert_awaited_once()

    async def test_reload_entry_updates_listeners_without_full_reload(self) -> None:
        """Verify async_reload_entry updates coordinator listeners in-place."""
        hass = MagicMock()
        entry = _make_mock_entry()
        entry.runtime_data = SimpleNamespace(
            host="192.168.1.50", coordinator=MagicMock()
        )

        await async_reload_entry(hass, entry)

        entry.runtime_data.coordinator.async_update_listeners.assert_called_once()
        hass.config_entries.async_schedule_reload.assert_not_called()

    async def test_reload_entry_schedules_reload_when_host_changes(self) -> None:
        """Verify async_reload_entry schedules a full reload when CONF_HOST changes."""
        hass = MagicMock()
        entry = _make_mock_entry(host="192.168.1.99")
        entry.data = MappingProxyType(entry.data)
        entry.runtime_data = SimpleNamespace(
            host="192.168.1.50", coordinator=MagicMock()
        )

        await async_reload_entry(hass, entry)

        hass.config_entries.async_schedule_reload.assert_called_once_with(
            entry.entry_id
        )
        entry.runtime_data.coordinator.async_update_listeners.assert_not_called()

    def test_sync_device_metadata_passes_entry_id_to_identifier_lookup(self) -> None:
        """Verify _sync_device_metadata passes entry_id to identifier lookup."""
        hass = MagicMock()
        entry = _make_mock_entry()
        mock_tap = MagicMock(wall_dock_id="dock_123")
        entry.runtime_data = SimpleNamespace(tap=mock_tap)
        mock_device = SimpleNamespace(id="dev_1", sw_version="1.0.0")
        mock_registry = MagicMock()
        mock_registry.async_get_device_by_identifier = MagicMock(
            return_value=mock_device
        )

        config_data = ConfigData(
            roomId="r1",
            roomName="Bedroom",
            deviceName="Bedroom Tap",
            hardwareId="dock_123",
            tewkeOsVersion="1.3.0",
        )

        with patch(
            "custom_components.tewke.util.dr.async_get",
            return_value=mock_registry,
        ):
            _sync_device_metadata(hass, entry, config_data)

        mock_registry.async_get_device_by_identifier.assert_called_once_with(
            (DOMAIN, "dock_123"), entry.entry_id
        )
        mock_registry.async_update_device.assert_any_call("dev_1", name="Bedroom Tap")
        mock_registry.async_update_device.assert_any_call("dev_1", sw_version="1.3.0")

    async def test_coordinator_recovers_from_failed_state(self) -> None:
        """Verify _async_update_data polls when last_update_success is False."""
        hass = MagicMock()
        entry = _make_mock_entry(scene_control_types={"s1": "light"})
        mock_tap = MagicMock()
        mock_tap.wall_dock_id = "dock_123"
        mock_tap.tewke_os_version = "1.2.0"
        mock_tap.ensure_active_observations = AsyncMock(return_value=True)
        mock_tap.get_scenes = AsyncMock(
            return_value={
                "s1": Scene(id="s1", name="Relax", isActive=True, brightness=60)
            }
        )
        mock_tap.get_targets = AsyncMock(
            return_value={
                0: Target(
                    index=0,
                    name="Ceiling",
                    isDimmable=True,
                    isOn=True,
                    brightness=75,
                )
            }
        )
        mock_tap.get_sensors = AsyncMock(side_effect=TimeoutError())
        mock_tap.get_radar = AsyncMock(
            return_value=RadarData(proximity="near", screenOn=True)
        )
        mock_tap.get_energy = AsyncMock(
            return_value=EnergyData(
                power=12.5, actualPower=12.5, override=None, hasOverride=False
            )
        )
        mock_tap.get_energy_override = AsyncMock(
            return_value=EnergyOverrideData(override=None, active=False)
        )
        mock_tap.get_config = AsyncMock(
            return_value=ConfigData(
                roomId="r1",
                roomName="Living Room",
                deviceName="Living Room Tap",
                hardwareId="dock_123",
                tewkeOsVersion="1.2.0",
            )
        )

        def _noop_init(*_args: object, **_kwargs: object) -> None:
            return None

        with patch.object(TewkeCoordinator, "__init__", _noop_init):
            coordinator = TewkeCoordinator(hass=hass, logger=MagicMock(), name=DOMAIN)
            coordinator.hass = hass
            coordinator.logger = MagicMock()
            coordinator.config_entry = entry
            lock_mock = MagicMock()
            lock_mock.__aenter__ = AsyncMock()
            lock_mock.__aexit__ = AsyncMock()
            coordinator._observe_setup_lock = lock_mock
            prev_sensor = SensorData(
                iaq=50,
                rawGas=1000.0,
                staticIaq=50,
                iaqAccuracy=3,
                rawHumidity=45.0,
                rawPressure=101325.0,
                runInStatus=True,
                co2Equivalent=500,
                gasPercentage=10,
                rawTemperature=21.0,
                breathVocEquivalent=0.5,
                compensatedHumidity=45.0,
                stabilisationStatus=True,
                compensatedTemperature=21.0,
            )
            coordinator.data = {"sensors": prev_sensor}
            coordinator.last_update_success = False

            entry.runtime_data = TewkeData(
                host="192.168.1.50",
                tap=mock_tap,
                coordinator=coordinator,
                scene_control_types={"s1": "light"},
                observe_active=True,
            )

            data = await coordinator._async_update_data()

            # Polled scenes/targets and preserved previous sensor data on timeout
            mock_tap.get_scenes.assert_awaited_once()
            mock_tap.get_targets.assert_awaited_once()
            assert data["sensors"] is prev_sensor
            assert data["scenes"]["s1"].brightness == 60

    async def test_sensor_observe_deduplicates_unchanged_data(self) -> None:
        """Verify _on_sensor_update resets timeout and skips unchanged state push."""
        hass = MagicMock()
        entry = _make_mock_entry()
        mock_tap = MagicMock()
        mock_tap.close_observations = AsyncMock()
        mock_tap.observe = AsyncMock()

        coordinator = MagicMock()
        sensor = SensorData(
            iaq=50,
            rawGas=1000.0,
            staticIaq=50,
            iaqAccuracy=3,
            rawHumidity=45.0,
            rawPressure=101325.0,
            runInStatus=True,
            co2Equivalent=500,
            gasPercentage=10,
            rawTemperature=21.0,
            breathVocEquivalent=0.5,
            compensatedHumidity=45.0,
            stabilisationStatus=True,
            compensatedTemperature=21.0,
        )
        coordinator.data = {"sensors": sensor}
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=mock_tap,
            coordinator=coordinator,
            scene_control_types={},
        )

        await async_setup_observe(coordinator, hass, entry)
        sensor_cb = mock_tap.observe.call_args.kwargs["sensor_callback"]

        coordinator.reset_observation_timeout.reset_mock()
        coordinator.async_set_updated_data.reset_mock()

        # Identical sensor data resets timeout without firing async_set_updated_data
        sensor_cb(sensor)
        coordinator.reset_observation_timeout.assert_called_once()
        coordinator.async_set_updated_data.assert_not_called()

        # Updated sensor data fires both
        updated_sensor = sensor.model_copy(update={"iaq": 75})
        sensor_cb(updated_sensor)
        assert coordinator.reset_observation_timeout.call_count == 2
        coordinator.async_set_updated_data.assert_called_once()


class TestEntitiesAndDiagnostics(unittest.IsolatedAsyncioTestCase):
    """Test entities, optimistic state updates, error handling, and diagnostics."""

    def _make_coordinator(self) -> tuple[MagicMock, MagicMock]:
        entry = _make_mock_entry()
        mock_tap = MagicMock()
        mock_tap.wall_dock_id = "dock_123"
        mock_tap.tewke_os_version = "1.2.0"
        mock_tap.resources = {}

        scene1 = Scene(id="s1", name="Movie", isActive=False, brightness=40)
        scene2 = Scene(id="s2", name="Fan Scene", isActive=True, brightness=100)
        target0 = Target(index=0, name=None, isDimmable=True, isOn=False, brightness=0)

        coordinator = MagicMock()
        coordinator.config_entry = entry
        coordinator.is_retrying_observe = False
        coordinator.data = {
            "scenes": {"s1": scene1, "s2": scene2},
            "scenes_all": {"s1": scene1, "s2": scene2},
            "targets": {0: target0},
            "sensors": None,
            "radar": RadarData(proximity="near", screenOn=True),
            "energy": None,
            "energy_override": EnergyOverrideData(override=150.0, active=True),
            "config": None,  # Verify entities work even when config is None!
        }
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=mock_tap,
            coordinator=coordinator,
            scene_control_types={"s1": "light", "s2": "fan"},
            observe_active=True,
        )
        return coordinator, mock_tap

    async def test_entities_initialise_when_config_is_none(self) -> None:
        """Entities must not crash when coordinator.data['config'] is None."""
        coordinator, _ = self._make_coordinator()
        scene_light = TewkeSceneLight(coordinator, coordinator.data["scenes"]["s1"])
        scene_switch = TewkeSceneSwitch(coordinator, coordinator.data["scenes"]["s1"])
        scene_fan = TewkeSceneFan(
            coordinator, coordinator.data["scenes"]["s2"], default_dimming=55
        )
        target_light = TewkeTargetLight(coordinator, coordinator.data["targets"][0])
        screen_sensor = TewkeScreenBinarySensor(coordinator)
        override_num = TewkeEnergyOverrideNumber(coordinator)
        restart_btn = TewkeRestartButton(coordinator)
        update_sensor = TewkeConfigSensor(coordinator, CONFIG_SENSOR_DESCRIPTIONS[0])

        assert scene_light.unique_id == "dock_123_s1"
        assert not scene_switch.is_on
        assert scene_fan.is_on
        assert scene_fan.percentage == 55
        assert target_light.name == "Target 1"
        assert screen_sensor.is_on
        assert override_num.native_value == 150.0
        assert restart_btn.unique_id == "dock_123_restart"
        assert update_sensor.unique_id == "dock_123_update_status"
        assert update_sensor.native_value is None
        assert (
            update_sensor.entity_description.entity_category
            == EntityCategory.DIAGNOSTIC
        )
        assert update_sensor.entity_description.device_class == SensorDeviceClass.ENUM

    async def test_software_update_status_sensor_and_backwards_compatibility(
        self,
    ) -> None:
        """Software update status sensor handles old firmware and late discovery."""
        coordinator, _ = self._make_coordinator()
        # Simulate older switch-ui firmware that sends /config without updateStatus
        coordinator.data["config"] = ConfigData(
            roomId="r1",
            roomName="Living Room",
            deviceName="Living Room Tap",
            hardwareId="dock_123",
            tewkeOsVersion="1.2.0",
        )
        added: list[object] = []
        listeners: list[object] = []
        coordinator.async_add_listener = lambda cb: (
            listeners.append(cb) or (lambda: None)
        )

        await async_setup_sensor_entry(
            MagicMock(), coordinator.config_entry, added.extend
        )

        # Radar sensors were added, but update_status was skipped because it is None
        assert not any(isinstance(e, TewkeConfigSensor) for e in added)
        assert len(listeners) == 1

        # Simulate Tap upgrading to new switch-ui that emits updateStatus in /config
        cfg_with_status = ConfigData(
            roomId="r1",
            roomName="Living Room",
            deviceName="Living Room Tap",
            hardwareId="dock_123",
            tewkeOsVersion="1.2.0",
            updateStatus="downloading",
        )
        coordinator.data["config"] = cfg_with_status
        listeners[0]()

        config_sensors = [e for e in added if isinstance(e, TewkeConfigSensor)]
        assert len(config_sensors) == 1
        assert config_sensors[0].native_value == "downloading"

        # Transition to pending_reboot and complete
        cfg_with_status.update_status = UpdateStatus.PENDING_REBOOT
        assert config_sensors[0].native_value == "pending_reboot"
        cfg_with_status.update_status = UpdateStatus.COMPLETE
        assert config_sensors[0].native_value == "complete"

    async def test_radar_channel_diagnostic_sensor(self) -> None:
        """Radar channel sensor returns channel or None on old firmware."""
        coordinator, _ = self._make_coordinator()
        channel_desc = next(
            d for d in RADAR_SENSOR_DESCRIPTIONS if d.key == "radar_channel"
        )
        channel_sensor = TewkeRadarSensor(coordinator, channel_desc)

        assert channel_sensor.unique_id == "dock_123_radar_channel"
        assert (
            channel_sensor.entity_description.entity_category
            == EntityCategory.DIAGNOSTIC
        )
        assert not channel_sensor.entity_description.entity_registry_enabled_default
        # Old firmware without channel reports None
        assert channel_sensor.native_value is None

        # New firmware with channel reports 1-based channel index
        coordinator.data["radar"] = RadarData(proximity="near", channel=4)
        assert channel_sensor.native_value == 4

    async def test_scene_light_optimistic_state_preserved(self) -> None:
        """Turning on a scene light updates _scene in-place before writing state."""
        coordinator, mock_tap = self._make_coordinator()
        mock_tap.set_scene = AsyncMock()
        scene_light = TewkeSceneLight(coordinator, coordinator.data["scenes"]["s1"])
        scene_light.async_write_ha_state = MagicMock()

        await scene_light.async_turn_on(brightness=255)

        assert scene_light.is_on
        assert scene_light.brightness == 255
        assert coordinator.data["scenes"]["s1"].is_active
        assert coordinator.data["scenes"]["s1"].brightness == 100

    async def test_scene_and_target_revert_ha_state_on_coap_error(self) -> None:
        """Verify failed scene and target commands revert and emit state_changed."""
        coordinator, mock_tap = self._make_coordinator()
        mock_tap.set_scene = AsyncMock(
            side_effect=PyTewkeCoapError("5.03 Service Unavailable", MagicMock())
        )
        mock_tap.set_target = AsyncMock(
            side_effect=PyTewkeCoapError("5.03 Service Unavailable", MagicMock())
        )

        hass = HomeAssistant(".")
        hass.data[DATA_CUSTOMIZE] = {}
        state_changed_events: list[object] = []

        @callback
        def _record_state_changed(event: object) -> None:
            state_changed_events.append(event)

        hass.bus.async_listen(EVENT_STATE_CHANGED, _record_state_changed)

        scene_light = TewkeSceneLight(coordinator, coordinator.data["scenes"]["s1"])
        scene_light.hass = hass
        scene_light.platform = MagicMock()
        scene_light.entity_id = "light.relax"
        scene_light._platform_state = EntityPlatformState.ADDED
        scene_light.async_write_ha_state()
        assert len(state_changed_events) == 1

        with self.assertRaises(HomeAssistantError):
            await scene_light.async_turn_on(brightness=200)

        mock_tap.set_scene.assert_awaited_once_with(
            scene_id="s1",
            state=True,
            brightness=_ha_to_tewke_brightness(200),
        )
        assert not scene_light.is_on
        assert scene_light.brightness == _tewke_to_ha_brightness(40)
        assert len(state_changed_events) == 2
        assert hass.states.get("light.relax").state == "off"

        target_light = TewkeTargetLight(coordinator, coordinator.data["targets"][0])
        target_light.hass = hass
        target_light.platform = MagicMock()
        target_light.entity_id = "light.spot"
        target_light._platform_state = EntityPlatformState.ADDED
        target_light.async_write_ha_state()
        assert len(state_changed_events) == 3

        with self.assertRaises(HomeAssistantError):
            await target_light.async_turn_on(brightness=200)

        mock_tap.set_target.assert_awaited_once_with(
            target=0,
            brightness=_ha_to_tewke_brightness(200),
        )
        assert not target_light.is_on
        assert len(state_changed_events) == 4
        assert hass.states.get("light.spot").state == "off"

    async def test_number_and_button_error_handling(self) -> None:
        """Number and button entities wrap CoAP failures in HomeAssistantError."""
        coordinator, mock_tap = self._make_coordinator()
        mock_tap.set_energy_override = AsyncMock(
            side_effect=PyTewkeCoapError("fail", MagicMock())
        )
        mock_tap.restart = AsyncMock(side_effect=PyTewkeCoapError("fail", MagicMock()))

        override_num = TewkeEnergyOverrideNumber(coordinator)
        restart_btn = TewkeRestartButton(coordinator)

        with self.assertRaises(HomeAssistantError):
            await override_num.async_set_native_value(100.0)

        with self.assertRaises(HomeAssistantError):
            await restart_btn.async_press()

    async def test_diagnostics_redacts_host(self) -> None:
        """Diagnostics output redacts sensitive host and hardwareId fields."""
        coordinator, _ = self._make_coordinator()
        hass = MagicMock()
        diag = await async_get_config_entry_diagnostics(hass, coordinator.config_entry)
        assert diag["entry"]["data"][CONF_HOST] == "**REDACTED**"
        assert diag["device"]["observe_active"]


class TestConfigFlowUserStep(unittest.IsolatedAsyncioTestCase):
    """Test manual user config flow step."""

    async def test_user_step_connection_error_shows_form_error(self) -> None:
        """Test that a connection failure in async_step_user sets cannot_connect."""
        flow = TewkeConfigFlow()
        flow.hass = MagicMock()

        with patch("custom_components.tewke.config_flow.pytewke.Tap") as mock_tap_cls:
            mock_tap = mock_tap_cls.return_value
            mock_tap.discover = AsyncMock(side_effect=PyTewkeDiscoveryError("boom"))
            mock_tap.close = AsyncMock()

            result = await flow.async_step_user({CONF_HOST: "192.168.1.99"})

            assert result["type"] == "form"
            assert result["errors"] == {"base": "cannot_connect"}
            mock_tap.close.assert_awaited_once()


class TestHeatingBridgeAndFlows(unittest.IsolatedAsyncioTestCase):
    """Test Home Assistant heating bridge, config/options flows, and compatibility."""

    async def test_backwards_compatibility_when_heating_not_supported(self) -> None:
        """Verify older Tap firmware without /heating skips heating calls and steps."""
        hass = MagicMock()
        entry = _make_mock_entry()
        mock_tap = MagicMock()
        mock_tap.resources = {"config": MagicMock()}
        mock_tap.close_observations = AsyncMock()
        mock_tap.observe = AsyncMock()
        mock_tap.set_heating = AsyncMock()
        mock_tap.clear_heating = AsyncMock()

        coordinator = MagicMock()
        coordinator.data = {}
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=mock_tap,
            coordinator=coordinator,
            scene_control_types={},
        )

        assert not tap_supports_heating(mock_tap)
        assert await async_push_heating_state(hass, entry) is None
        mock_tap.set_heating.assert_not_called()
        mock_tap.clear_heating.assert_not_called()

        await async_setup_observe(coordinator, hass, entry)
        assert "heating_callback" not in mock_tap.observe.call_args.kwargs

        # Options flow aborts with no_fan_scenes when neither fan scenes nor /heating
        entry.data = {"scene_control_types": {"s1": "light"}}
        options_flow = TewkeOptionsFlow()
        options_flow.hass = hass
        with patch.object(TewkeOptionsFlow, "config_entry", new=entry):
            res = await options_flow.async_step_init()
            assert res["type"] == "abort"
            assert res["reason"] == "no_fan_scenes"

    async def test_heating_zones_push_and_command_handling(self) -> None:
        """Verify HA climate states build HeatingZoneData and commands call HA."""
        hass = MagicMock()
        hass.services.async_call = AsyncMock()
        lr_state = SimpleNamespace(
            state="cool",
            attributes={
                "friendly_name": "Living Room Thermostat",
                "current_temperature": 24.5,
                "temperature": 21.0,
                "hvac_action": "cooling",
                "hvac_modes": ("heat", "cool", "dry", "fan_only", "auto", "off"),
                "min_temp": 7.0,
                "max_temp": 30.0,
                "preset_mode": "comfort",
                "preset_modes": ["none", "eco", "comfort", "boost"],
                "fan_mode": "auto",
                "fan_modes": ("auto", "low", "medium", "high"),
            },
        )
        br_state = SimpleNamespace(
            state="dry",
            attributes={
                "friendly_name": "Bedroom Thermostat",
                "current_temperature": 18.0,
                "temperature": 19.0,
                "hvac_action": "drying",
                "hvac_modes": ["cool", "dry", "fan_only", "off"],
            },
        )
        states_map = {
            "climate.living_room": lr_state,
            "climate.bedroom": br_state,
        }
        hass.states.get = MagicMock(side_effect=states_map.get)

        entry = _make_mock_entry()
        entry.data[CONF_CLIMATE_ENTITIES] = [
            "climate.living_room",
            "climate.bedroom",
        ]
        entry.data[CONF_PRIMARY_CLIMATE_ENTITY] = "climate.living_room"

        zones = build_heating_zones(hass, entry)
        assert len(zones) == 2
        assert zones["climate.living_room"].name == "Living Room Thermostat"
        assert zones["climate.living_room"].current_temperature == 24.5
        assert zones["climate.living_room"].target_temperature == 21.0
        assert zones["climate.living_room"].system_mode == "cool"
        assert not zones["climate.living_room"].actively_heating
        assert zones["climate.living_room"].actively_cooling
        assert zones["climate.living_room"].is_this_room
        assert zones["climate.living_room"].min_temp == 7.0
        assert zones["climate.living_room"].max_temp == 30.0
        assert zones["climate.living_room"].system_modes == [
            "heat",
            "cool",
            "dry",
            "fan_only",
            "auto",
            "off",
        ]
        assert zones["climate.living_room"].preset_mode == "comfort"
        assert zones["climate.living_room"].preset_modes == [
            "none",
            "eco",
            "comfort",
            "boost",
        ]
        assert zones["climate.living_room"].fan_mode == "auto"
        assert zones["climate.living_room"].fan_modes == [
            "auto",
            "low",
            "medium",
            "high",
        ]

        assert zones["climate.bedroom"].system_mode == "dry"
        assert zones["climate.bedroom"].system_modes == [
            "cool",
            "dry",
            "fan_only",
            "off",
        ]
        assert not zones["climate.bedroom"].actively_heating
        assert not zones["climate.bedroom"].actively_cooling
        assert not zones["climate.bedroom"].is_this_room

        mock_tap = MagicMock()
        mock_tap.resources = {"heating": MagicMock()}
        mock_tap.set_heating = AsyncMock(
            return_value=HeatingData(active=True, zones=zones)
        )
        coordinator = MagicMock()
        coordinator.data = {}
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=mock_tap,
            coordinator=coordinator,
            scene_control_types={},
        )

        pushed = await async_push_heating_state(hass, entry)
        assert pushed is not None
        assert pushed.active
        mock_tap.set_heating.assert_awaited_once_with(zones, active=True)

        # Command from Tap triggers climate service calls
        cmd = HeatingCommandData(
            zone_id="climate.living_room",
            target_temperature=19.5,
            system_mode="cool",
            preset_mode="boost",
            fan_mode="high",
        )
        await async_handle_heating_command(hass, entry, cmd)
        assert hass.services.async_call.await_count == 4
        hass.services.async_call.assert_any_await(
            "climate",
            "set_hvac_mode",
            {"entity_id": "climate.living_room", "hvac_mode": "cool"},
            blocking=True,
        )
        hass.services.async_call.assert_any_await(
            "climate",
            "set_temperature",
            {"entity_id": "climate.living_room", "temperature": 19.5},
            blocking=True,
        )
        hass.services.async_call.assert_any_await(
            "climate",
            "set_preset_mode",
            {"entity_id": "climate.living_room", "preset_mode": "boost"},
            blocking=True,
        )
        hass.services.async_call.assert_any_await(
            "climate",
            "set_fan_mode",
            {"entity_id": "climate.living_room", "fan_mode": "high"},
            blocking=True,
        )

    async def test_config_and_options_flow_with_heating_support(self) -> None:
        """Verify config flow steps through heating when /heating is advertised."""
        flow = TewkeConfigFlow()
        flow.hass = MagicMock()
        flow._discovered_host = "192.168.1.50"
        flow._discovered_name = "Living Room Tap"
        flow._room_name = "Living Room"

        mock_tap = MagicMock()
        mock_tap.resources = {"heating": MagicMock()}
        mock_tap.get_scenes = AsyncMock(return_value={})
        mock_tap.get_heating = AsyncMock(
            return_value=HeatingData(active=False, zones={})
        )
        mock_tap.close = AsyncMock()
        flow._tap = mock_tap

        # No scenes -> proceeds directly to heating step because /heating is present
        step_res = await flow.async_step_confirm_control_types()
        assert step_res["type"] == "form"
        assert step_res["step_id"] == "heating"

        # Submit heating entities -> proceeds to confirmation
        step_res2 = await flow.async_step_heating(
            {
                CONF_CLIMATE_ENTITIES: ["climate.living_room"],
                CONF_PRIMARY_CLIMATE_ENTITY: "climate.living_room",
            }
        )
        assert step_res2["type"] == "form"
        assert step_res2["step_id"] == "confirmation"

        # Submit confirmation -> creates entry with climate entities
        create_res = await flow.async_step_confirmation({})
        assert create_res["type"] == "create_entry"
        assert create_res["data"][CONF_CLIMATE_ENTITIES] == ["climate.living_room"]
        assert create_res["data"][CONF_PRIMARY_CLIMATE_ENTITY] == "climate.living_room"

    async def test_reconfigure_flow_updates_climate_entities(self) -> None:
        """Verify reconfigure flow allows changing and saving climate entities."""
        entry = _make_mock_entry()
        entry.data[CONF_CLIMATE_ENTITIES] = ["climate.living_room"]
        entry.data[CONF_PRIMARY_CLIMATE_ENTITY] = "climate.living_room"
        entry.options = {
            CONF_CLIMATE_ENTITIES: ["climate.old_option"],
            CONF_PRIMARY_CLIMATE_ENTITY: "climate.old_option",
        }

        flow = TewkeConfigFlow()
        flow.hass = MagicMock()
        flow.context = {"source": "reconfigure", "entry_id": entry.entry_id}
        flow._get_reconfigure_entry = MagicMock(return_value=entry)

        mock_tap = MagicMock()
        mock_tap.resources = {"heating": MagicMock()}
        mock_tap.get_scenes = AsyncMock(return_value={})
        mock_tap.close = AsyncMock()
        flow._tap = mock_tap

        step_res = await flow.async_step_reconfigure()
        assert step_res["type"] == "form"
        assert step_res["step_id"] == "heating"

        await flow.async_step_heating(
            {
                CONF_CLIMATE_ENTITIES: ["climate.bedroom", "climate.kitchen"],
                CONF_PRIMARY_CLIMATE_ENTITY: "climate.bedroom",
            }
        )
        abort_res = await flow.async_step_confirmation({})
        assert abort_res["reason"] == "reconfigure_successful"
        updated_data = flow.hass.config_entries.async_update_entry.call_args.kwargs[
            "data"
        ]
        updated_options = flow.hass.config_entries.async_update_entry.call_args.kwargs[
            "options"
        ]
        flow.hass.config_entries.async_schedule_reload.assert_called_once_with(
            entry.entry_id
        )
        assert updated_data[CONF_CLIMATE_ENTITIES] == [
            "climate.bedroom",
            "climate.kitchen",
        ]
        assert updated_data[CONF_PRIMARY_CLIMATE_ENTITY] == "climate.bedroom"
        assert CONF_CLIMATE_ENTITIES not in updated_options
        assert CONF_PRIMARY_CLIMATE_ENTITY not in updated_options

    async def test_options_flow_can_clear_all_climate_entities(self) -> None:
        """Verify options flow allows clearing all climate entities to empty list."""
        hass = MagicMock()
        entry = _make_mock_entry(scene_control_types={"s1": "light"})
        entry.data[CONF_CLIMATE_ENTITIES] = ["climate.living_room"]
        entry.data[CONF_PRIMARY_CLIMATE_ENTITY] = "climate.living_room"
        mock_tap = MagicMock()
        mock_tap.resources = {"heating": MagicMock()}
        mock_tap.clear_heating = AsyncMock(
            return_value=HeatingData(active=False, zones={})
        )
        coordinator = MagicMock()
        coordinator.data = {"scenes": {}}
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=mock_tap,
            coordinator=coordinator,
            scene_control_types={"s1": "light"},
        )

        options_flow = TewkeOptionsFlow()
        options_flow.hass = hass
        with patch.object(TewkeOptionsFlow, "config_entry", new=entry):
            # User clears CONF_CLIMATE_ENTITIES (even if primary was still filled)
            res = await options_flow.async_step_init(
                {
                    CONF_CLIMATE_ENTITIES: [],
                    CONF_PRIMARY_CLIMATE_ENTITY: "climate.living_room",
                }
            )
            assert res["type"] == "create_entry"
            assert res["data"][CONF_CLIMATE_ENTITIES] == []
            assert res["data"][CONF_PRIMARY_CLIMATE_ENTITY] is None

            entry.options = res["data"]
            await async_push_heating_state(hass, entry)
            mock_tap.clear_heating.assert_awaited_once()

    async def test_auto_heat_cool_swing_and_range_deadband(self) -> None:
        """Verify auto/heat_cool active actions, rigid range deadbands, and swing."""
        hass = MagicMock()
        hass.services.async_call = AsyncMock()
        hass.async_create_task = MagicMock(side_effect=lambda coro: coro.close())

        range_ac = SimpleNamespace(
            state="heat_cool",
            attributes={
                "friendly_name": "Lounge Heat Pump",
                "current_temperature": 22.0,
                "temperature": None,
                "target_temp_low": 20.0,
                "target_temp_high": 21.5,
                "target_temp_step": 0.5,
                "hvac_action": "cooling",
                "hvac_modes": [
                    "off",
                    "heat",
                    "cool",
                    "heat_cool",
                    "auto",
                    "dry",
                    "fan_only",
                ],
                "min_temp": 16.0,
                "max_temp": 30.0,
                "supported_features": (
                    ClimateEntityFeature.TARGET_TEMPERATURE
                    | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
                    | ClimateEntityFeature.SWING_MODE
                ),
                "swing_mode": "vertical",
                "swing_modes": ["off", "vertical", "both"],
            },
        )
        sched_auto = SimpleNamespace(
            state="auto",
            attributes={
                "friendly_name": "Hall Schedule",
                "current_temperature": 19.5,
                "temperature": None,
                "hvac_action": "heating",
                "hvac_modes": ["off", "heat", "auto"],
                "supported_features": ClimateEntityFeature.TARGET_TEMPERATURE,
            },
        )
        states_map = {"climate.lounge": range_ac, "climate.hall": sched_auto}
        hass.states.get = MagicMock(side_effect=states_map.get)

        entry = _make_mock_entry()
        entry.data[CONF_CLIMATE_ENTITIES] = ["climate.lounge", "climate.hall"]
        entry.data[CONF_PRIMARY_CLIMATE_ENTITY] = "climate.lounge"
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=MagicMock(resources={"heating": MagicMock()}),
            coordinator=MagicMock(data={}),
            scene_control_types={},
        )

        zones = build_heating_zones(hass, entry)
        lounge, hall = zones["climate.lounge"], zones["climate.hall"]
        assert (
            lounge.system_mode,
            lounge.actively_cooling,
            lounge.actively_heating,
            lounge.can_set_temperature,
            lounge.target_temperature,
            lounge.target_temp_low,
            lounge.target_temp_high,
            lounge.min_temp_gap,
            lounge.min_temp,
            lounge.max_temp,
        ) == ("heat_cool", True, False, True, 21.0, 20.0, 21.5, 1.5, 16.0, 30.0)
        assert (lounge.swing_mode, lounge.swing_modes) == (
            "vertical",
            ["off", "vertical", "both"],
        )
        assert (
            hall.system_mode,
            hall.actively_heating,
            hall.can_set_temperature,
            hall.target_temperature,
            hall.target_temp_low,
            hall.target_temp_high,
        ) == ("auto", True, False, 19.5, None, None)

        # Native dual-setpoint command dispatches exact bounds + swing
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                target_temp_low=19.5,
                target_temp_high=22.0,
                swing_mode="both",
            ),
        )
        hass.services.async_call.assert_any_await(
            "climate",
            "set_temperature",
            {
                "entity_id": "climate.lounge",
                "target_temp_low": 19.5,
                "target_temp_high": 22.0,
            },
            blocking=True,
        )
        hass.services.async_call.assert_any_await(
            "climate",
            "set_swing_mode",
            {"entity_id": "climate.lounge", "swing_mode": "both"},
            blocking=True,
        )

        # Split-leg Z-Wave update keeps high masked at 22.0
        range_ac.attributes["target_temp_low"] = 19.5
        split_zones = build_heating_zones(hass, entry)
        assert (
            split_zones["climate.lounge"].target_temp_low,
            split_zones["climate.lounge"].target_temp_high,
        ) == (19.5, 22.0)
        assert split_zones["climate.lounge"].target_temperature == 21.0
        assert split_zones["climate.lounge"].swing_mode == "both"

        # Legacy scalar-only command on range entity preserves live span (2.5C)
        range_ac.attributes["target_temp_high"] = 22.0
        build_heating_zones(hass, entry)
        hass.services.async_call.reset_mock()
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                target_temperature=21.5,
                swing_mode="off",
            ),
        )
        hass.services.async_call.assert_any_await(
            "climate",
            "set_temperature",
            {
                "entity_id": "climate.lounge",
                "target_temp_low": 20.0,
                "target_temp_high": 22.5,
            },
            blocking=True,
        )
        # Delayed intermediate "both" swing report does not clear newer pending "off"
        range_ac.attributes["swing_mode"] = "both"
        assert build_heating_zones(hass, entry)["climate.lounge"].swing_mode == "off"

        range_ac.attributes["target_temp_low"] = 23.0
        range_ac.attributes["target_temp_high"] = 25.0
        settled_lounge = build_heating_zones(hass, entry)["climate.lounge"]
        assert (settled_lounge.target_temp_low, settled_lounge.target_temp_high) == (
            23.0,
            25.0,
        )
        assert settled_lounge.target_temperature == 24.0

        # Schedule-only auto -> heat masks can_set_temperature and clears active flame
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(zone_id="climate.hall", system_mode="heat"),
        )
        unconfirmed_hall = build_heating_zones(hass, entry)["climate.hall"]
        assert unconfirmed_hall.system_mode == "heat"
        assert unconfirmed_hall.can_set_temperature is True
        assert unconfirmed_hall.actively_heating is False

    async def test_range_clamping_wake_observe_and_diagnostics(self) -> None:
        """Verify deferred range wake, dry-mode setpoint, and swing rejection."""
        scheduled_tasks: list[object] = []
        hass = MagicMock()
        hass.services.async_call = AsyncMock()
        hass.async_create_task = MagicMock(side_effect=scheduled_tasks.append)

        range_ac = SimpleNamespace(
            state="off",
            attributes={
                "friendly_name": "Lounge Heat Pump",
                "current_temperature": 22.0,
                "temperature": 20.0,
                "target_temp_low": None,
                "target_temp_high": None,
                "target_temp_step": 1.0,
                "hvac_modes": ["off", "heat_cool"],
                "min_temp": 16.0,
                "max_temp": 30.0,
                "supported_features": (
                    ClimateEntityFeature.TARGET_TEMPERATURE
                    | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
                    | ClimateEntityFeature.SWING_MODE
                ),
                "swing_mode": "off",
                "swing_modes": ["off", "vertical"],
            },
        )
        single_ac = SimpleNamespace(
            state="dry",
            attributes={
                "friendly_name": "Study Split AC",
                "current_temperature": 21.0,
                "temperature": 20.5,
                "hvac_modes": ["off", "heat_cool", "auto", "dry"],
                "supported_features": ClimateEntityFeature.TARGET_TEMPERATURE,
            },
        )
        states_map = {"climate.lounge": range_ac, "climate.study": single_ac}
        hass.states.get = MagicMock(side_effect=states_map.get)

        entry = _make_mock_entry()
        entry.data[CONF_CLIMATE_ENTITIES] = ["climate.lounge", "climate.study"]
        entry.data[CONF_PRIMARY_CLIMATE_ENTITY] = "climate.lounge"
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=MagicMock(
                resources={"heating": MagicMock()},
                set_heating=AsyncMock(
                    side_effect=lambda zones, active=True: HeatingData(
                        active=active, zones=zones
                    )
                ),
            ),
            coordinator=MagicMock(data={}),
            scene_control_types={},
        )

        # Wake off -> heat_cool defers range set_temperature until HA reports heat_cool
        with patch(
            "custom_components.tewke.heating.async_track_state_change_event",
            return_value=MagicMock(),
        ) as mock_track:
            async_setup_climate_state_listener(hass, entry)
            state_listener = mock_track.call_args.args[2]

        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                system_mode="heat_cool",
                target_temp_low=16.5,
                target_temp_high=19.0,
            ),
        )
        hass.services.async_call.assert_awaited_once_with(
            "climate",
            "set_hvac_mode",
            {"entity_id": "climate.lounge", "hvac_mode": "heat_cool"},
            blocking=True,
        )
        # HA enters heat_cool (20..22); deferred write quantises 16.5..19.0 -> 17..19
        hass.services.async_call.reset_mock()
        for task_coro in scheduled_tasks:
            task_coro.close()
        scheduled_tasks.clear()
        old_lounge = SimpleNamespace(state="off", attributes=dict(range_ac.attributes))
        range_ac.state = "heat_cool"
        range_ac.attributes["target_temp_low"] = 20.0
        range_ac.attributes["target_temp_high"] = 22.0
        state_listener(
            SimpleNamespace(
                data={
                    "entity_id": "climate.lounge",
                    "old_state": old_lounge,
                    "new_state": range_ac,
                }
            )
        )
        for task_coro in scheduled_tasks:
            await task_coro
        scheduled_tasks.clear()
        hass.services.async_call.assert_awaited_once_with(
            "climate",
            "set_temperature",
            {
                "entity_id": "climate.lounge",
                "target_temp_low": 17.0,
                "target_temp_high": 19.0,
            },
            blocking=True,
        )
        # Fahrenheit instance uses 3.0F min_temp_gap and quantises onto 1.0F step
        hass.config.units.temperature_unit = UnitOfTemperature.FAHRENHEIT
        range_ac.attributes["min_temp"] = 60.0
        range_ac.attributes["max_temp"] = 90.0
        range_ac.attributes["target_temp_low"] = 68.0
        range_ac.attributes["target_temp_high"] = 72.0
        us_zone = build_heating_zones(hass, entry)["climate.lounge"]
        assert us_zone.min_temp_gap == 3.0
        assert us_zone.as_dict()["minTempGap"] == 3.0
        hass.services.async_call.reset_mock()
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                target_temp_low=70.0,
                target_temp_high=71.5,
            ),
        )
        hass.services.async_call.assert_awaited_once_with(
            "climate",
            "set_temperature",
            {
                "entity_id": "climate.lounge",
                "target_temp_low": 70.0,
                "target_temp_high": 73.0,
            },
            blocking=True,
        )

        # Dry-mode entity with TARGET_TEMPERATURE receives scalar set_temperature
        hass.services.async_call.reset_mock()
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(zone_id="climate.study", target_temperature=22.0),
        )
        hass.services.async_call.assert_awaited_once_with(
            "climate",
            "set_temperature",
            {"entity_id": "climate.study", "temperature": 22.0},
            blocking=True,
        )

        # Rejected swing service clears pending swing mask immediately
        hass.services.async_call = AsyncMock(side_effect=RuntimeError("invalid swing"))
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(zone_id="climate.lounge", swing_mode="invalid"),
        )
        assert build_heating_zones(hass, entry)["climate.lounge"].swing_mode == "off"
        for task_coro in scheduled_tasks:
            task_coro.close()

    async def test_command_only_observe_fixed_reconcile_and_diagnostics(self) -> None:
        """Verify command-only observe preservation, fixed-clock reconcile, and diag."""
        scheduled_tasks: list[object] = []
        hass = MagicMock()
        hass.services.async_call = AsyncMock()
        hass.async_create_task = MagicMock(side_effect=scheduled_tasks.append)

        states_map = {
            "climate.lounge": SimpleNamespace(
                state="cool",
                attributes={
                    "friendly_name": "Lounge",
                    "current_temperature": 22.0,
                    "temperature": 20.0,
                    "hvac_modes": ["off", "cool"],
                    "swing_mode": "off",
                    "swing_modes": ["off", "vertical"],
                },
            ),
            "climate.study": SimpleNamespace(
                state="auto",
                attributes={
                    "friendly_name": "Study",
                    "current_temperature": 21.0,
                    "temperature": 20.5,
                    "hvac_modes": ["off", "auto"],
                },
            ),
        }
        hass.states.get = MagicMock(side_effect=states_map.get)

        entry = _make_mock_entry()
        entry.data[CONF_CLIMATE_ENTITIES] = ["climate.lounge", "climate.study"]
        entry.data[CONF_PRIMARY_CLIMATE_ENTITY] = "climate.lounge"
        mock_tap = MagicMock(
            wall_dock_id="dock-1",
            tewke_os_version="2.0.0",
            update_status=UpdateStatus.IDLE,
            resources={"heating": MagicMock()},
            observe=AsyncMock(),
            close_observations=AsyncMock(),
            discover=AsyncMock(),
        )
        coordinator = MagicMock(is_retrying_observe=False, data={})
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=mock_tap,
            coordinator=coordinator,
            scene_control_types={},
        )

        zones = build_heating_zones(hass, entry)
        coordinator.data = {"heating": HeatingData(active=True, zones=zones)}
        await async_setup_observe(coordinator, hass, entry)
        heating_cb = mock_tap.observe.call_args.kwargs["heating_callback"]
        heating_cb(
            HeatingData(
                active=True,
                zones={},
                command=HeatingCommandData(
                    zone_id="climate.study",
                    system_mode="off",
                ),
            )
        )
        pushed = coordinator.async_set_updated_data.call_args.args[0]["heating"]
        assert set(pushed.zones.keys()) == {"climate.lounge", "climate.study"}

        hass.loop = MagicMock()
        with (
            patch(
                "custom_components.tewke.heating.time.monotonic",
                return_value=100.0,
            ),
            patch(
                "custom_components.tewke.heating.async_call_later",
                return_value=MagicMock(),
            ) as mock_call_later,
        ):
            await async_handle_heating_command(
                hass,
                entry,
                HeatingCommandData(zone_id="climate.lounge", swing_mode="vertical"),
            )
            entry.runtime_data.pending_heating_commands[
                "climate.lounge"
            ].expires_at = 105.0
            await async_handle_heating_command(
                hass,
                entry,
                HeatingCommandData(zone_id="climate.study", system_mode="off"),
            )
            assert abs(mock_call_later.call_args.args[1] - 5.1) < 1e-6

            diag = await async_get_config_entry_diagnostics(hass, entry)
            assert diag["heating"]["configured_climate_entities"] == [
                "climate.lounge",
                "climate.study",
            ]
            assert diag["heating"]["primary_climate_entity"] == "climate.lounge"
            assert "climate.lounge" in diag["heating"]["pending_heating_command_zones"]

        for task_coro in scheduled_tasks:
            task_coro.close()

    async def test_superseded_bounds_off_scalar_and_rejected_mode_guards(
        self,
    ) -> None:
        """Verify superseded range acks, off scalar writes, and rejected mode guards."""
        scheduled_tasks: list[object] = []
        hass = MagicMock()
        hass.services.async_call = AsyncMock()
        hass.async_create_task = MagicMock(side_effect=scheduled_tasks.append)

        range_ac = SimpleNamespace(
            state="heat_cool",
            attributes={
                "friendly_name": "Lounge",
                "current_temperature": 22.0,
                "temperature": None,
                "target_temp_low": 20.0,
                "target_temp_high": 21.5,
                "target_temp_step": 0.5,
                "hvac_modes": ["off", "heat_cool"],
                "min_temp": 16.0,
                "max_temp": 30.0,
                "supported_features": (
                    ClimateEntityFeature.TARGET_TEMPERATURE
                    | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
                ),
            },
        )
        mqtt_off = SimpleNamespace(
            state="off",
            attributes={
                "friendly_name": "MQTT Heater",
                "current_temperature": 18.0,
                "temperature": 19.0,
                "hvac_modes": ["off", "heat"],
                "supported_features": ClimateEntityFeature.TARGET_TEMPERATURE,
            },
        )
        states_map = {"climate.lounge": range_ac, "climate.mqtt": mqtt_off}
        hass.states.get = MagicMock(side_effect=states_map.get)

        entry = _make_mock_entry()
        entry.data[CONF_CLIMATE_ENTITIES] = ["climate.lounge", "climate.mqtt"]
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=MagicMock(
                resources={"heating": MagicMock()},
                set_heating=AsyncMock(
                    side_effect=lambda zones, active=True: HeatingData(
                        active=active, zones=zones
                    )
                ),
            ),
            coordinator=MagicMock(data={}),
            scene_control_types={},
        )

        # 1. Request 20.5 (19.5..21.0) then 22.0 (21.5..23.0); delayed 19.5 stays masked
        build_heating_zones(hass, entry)
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(zone_id="climate.lounge", target_temperature=20.5),
        )
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(zone_id="climate.lounge", target_temperature=22.0),
        )
        range_ac.attributes["target_temp_low"] = 19.5
        assert (
            build_heating_zones(hass, entry)["climate.lounge"].target_temperature
            == 22.0
        )

        # 2. Temperature-only scalar write while MQTT entity is off still dispatches
        hass.services.async_call.reset_mock()
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(zone_id="climate.mqtt", target_temperature=21.0),
        )
        hass.services.async_call.assert_awaited_once_with(
            "climate",
            "set_temperature",
            {"entity_id": "climate.mqtt", "temperature": 21.0},
            blocking=True,
        )

        # 3. Switching range entity to cool mode clears target_temp_low/high
        range_ac.state = "cool"
        range_ac.attributes["temperature"] = 21.5
        cool_lounge = build_heating_zones(hass, entry)["climate.lounge"]
        assert cool_lounge.system_mode == "cool"
        assert cool_lounge.target_temp_low is None
        assert cool_lounge.target_temp_high is None
        assert cool_lounge.target_temperature == 21.5

        # 4. Rejected off -> heat_cool clears dependent setpoint rather than deferring
        range_ac.state = "off"
        range_ac.attributes["target_temp_low"] = None
        range_ac.attributes["target_temp_high"] = None
        hass.services.async_call = AsyncMock(side_effect=RuntimeError("mode failed"))
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                system_mode="heat_cool",
                target_temperature=23.0,
            ),
        )
        assert "climate.lounge" not in entry.runtime_data.pending_heating_commands
        for task_coro in scheduled_tasks:
            task_coro.close()

    async def test_range_reconciliation_retains_confirmed_leg_gap_and_effective_span(
        self,
    ) -> None:
        """Confirmed leg stays masked, mixed gap violations clear, and span holds."""
        hass = MagicMock()
        hass.config.units.temperature_unit = UnitOfTemperature.CELSIUS
        hass.services.async_call = AsyncMock()
        scheduled_tasks: list[object] = []
        hass.async_create_task = MagicMock(side_effect=scheduled_tasks.append)

        range_ac = SimpleNamespace(
            state="heat_cool",
            attributes={
                "friendly_name": "Lounge AC",
                "current_temperature": 21.0,
                "target_temp_low": 20.0,
                "target_temp_high": 21.5,
                "hvac_modes": ["off", "heat_cool"],
                "min_temp": 16.0,
                "max_temp": 30.0,
                "supported_features": (
                    ClimateEntityFeature.TARGET_TEMPERATURE
                    | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
                ),
            },
        )
        hass.states.get = MagicMock(return_value=range_ac)

        entry = _make_mock_entry()
        entry.data[CONF_CLIMATE_ENTITIES] = ["climate.lounge"]
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=MagicMock(
                resources={"heating": MagicMock()},
                set_heating=AsyncMock(
                    side_effect=lambda zones, active=True: HeatingData(
                        active=active, zones=zones
                    )
                ),
            ),
            coordinator=MagicMock(data={}),
            scene_control_types={},
        )

        # 1. Split 19.5..21.5 confirms low while protecting against delayed 20..21.5
        build_heating_zones(hass, entry)
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                target_temp_low=19.5,
                target_temp_high=22.0,
            ),
        )
        range_ac.attributes["target_temp_low"] = 19.5
        z1 = build_heating_zones(hass, entry)["climate.lounge"]
        assert (z1.target_temp_low, z1.target_temp_high) == (19.5, 22.0)

        range_ac.attributes["target_temp_low"] = 20.0
        z2 = build_heating_zones(hass, entry)["climate.lounge"]
        assert (z2.target_temp_low, z2.target_temp_high) == (19.5, 22.0)

        # Complete settlement clears pending expectations
        range_ac.attributes["target_temp_low"] = 19.5
        range_ac.attributes["target_temp_high"] = 22.0
        z3 = build_heating_zones(hass, entry)["climate.lounge"]
        assert (z3.target_temp_low, z3.target_temp_high) == (19.5, 22.0)

        # 2. Mixed 22..22.5 would violate 1.5°C min_temp_gap -> accept external 20..22.5
        range_ac.attributes["target_temp_low"] = 20.0
        range_ac.attributes["target_temp_high"] = 24.0
        build_heating_zones(hass, entry)
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                target_temp_low=22.0,
                target_temp_high=26.0,
            ),
        )
        range_ac.attributes["target_temp_low"] = 20.0
        range_ac.attributes["target_temp_high"] = 20.5
        z_ext = build_heating_zones(hass, entry)["climate.lounge"]
        assert (z_ext.target_temp_low, z_ext.target_temp_high) == (20.0, 21.5)

        # 3. Split high report (raw 20..26); scalar 25.0 keeps effective 4°C -> 23..27
        range_ac.attributes["target_temp_low"] = 20.0
        range_ac.attributes["target_temp_high"] = 24.0
        build_heating_zones(hass, entry)
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                target_temp_low=22.0,
                target_temp_high=26.0,
            ),
        )
        range_ac.attributes["target_temp_high"] = 26.0
        hass.services.async_call.reset_mock()
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(zone_id="climate.lounge", target_temperature=25.0),
        )
        hass.services.async_call.assert_awaited_once_with(
            "climate",
            "set_temperature",
            {
                "entity_id": "climate.lounge",
                "target_temp_low": 23.0,
                "target_temp_high": 27.0,
            },
            blocking=True,
        )
        for task_coro in scheduled_tasks:
            task_coro.close()

    async def test_range_reconciliation_partial_leg_dynamic_bounds_and_tight_grid(
        self,
    ) -> None:
        """Partial updates keep cleared legs, bound shifts drop pairs, grids fit."""
        hass = MagicMock()
        hass.config.units.temperature_unit = UnitOfTemperature.CELSIUS
        hass.services.async_call = AsyncMock()
        scheduled_tasks: list[object] = []
        hass.async_create_task = MagicMock(side_effect=scheduled_tasks.append)

        range_ac = SimpleNamespace(
            state="heat_cool",
            attributes={
                "friendly_name": "Lounge AC",
                "current_temperature": 23.0,
                "target_temp_low": 20.0,
                "target_temp_high": 24.0,
                "hvac_modes": ["off", "heat_cool"],
                "min_temp": 16.0,
                "max_temp": 30.0,
                "supported_features": (
                    ClimateEntityFeature.TARGET_TEMPERATURE
                    | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
                ),
            },
        )
        hass.states.get = MagicMock(return_value=range_ac)

        entry = _make_mock_entry()
        entry.data[CONF_CLIMATE_ENTITIES] = ["climate.lounge"]
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=MagicMock(
                resources={"heating": MagicMock()},
                set_heating=AsyncMock(
                    side_effect=lambda zones, active=True: HeatingData(
                        active=active, zones=zones
                    )
                ),
            ),
            coordinator=MagicMock(data={}),
            scene_control_types={},
        )

        # 1. Cleared leg keeps reported raw endpoint across non-partial & partial ticks
        build_heating_zones(hass, entry)
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                target_temp_low=18.0,
                target_temp_high=22.0,
            ),
        )
        range_ac.attributes["target_temp_high"] = 21.0
        z_ext_high = build_heating_zones(hass, entry)["climate.lounge"]
        assert (z_ext_high.target_temp_low, z_ext_high.target_temp_high) == (
            18.0,
            21.0,
        )
        range_ac.attributes["current_temperature"] = 22.5
        z_followup = build_heating_zones(hass, entry)["climate.lounge"]
        assert (z_followup.target_temp_low, z_followup.target_temp_high) == (
            18.0,
            21.0,
        )
        range_ac.attributes["target_temp_low"] = None
        z_partial = build_heating_zones(hass, entry)["climate.lounge"]
        assert (z_partial.target_temp_low, z_partial.target_temp_high) == (
            18.0,
            21.0,
        )

        # 2. Dynamic min_temp increase clears out-of-bounds pending range permanently
        range_ac.attributes["min_temp"] = 16.0
        range_ac.attributes["max_temp"] = 30.0
        range_ac.attributes["target_temp_low"] = 20.0
        range_ac.attributes["target_temp_high"] = 24.0
        build_heating_zones(hass, entry)
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                target_temp_low=22.0,
                target_temp_high=26.0,
            ),
        )
        range_ac.attributes["min_temp"] = 23.0
        z_bounds = build_heating_zones(hass, entry)["climate.lounge"]
        assert z_bounds.min_temp == 23.0
        assert (z_bounds.target_temp_low, z_bounds.target_temp_high) == (23.0, 24.5)
        range_ac.attributes["min_temp"] = 16.0
        z_restored = build_heating_zones(hass, entry)["climate.lounge"]
        assert (z_restored.target_temp_low, z_restored.target_temp_high) == (20.0, 24.0)

        # 3. Non-grid-aligned tight bounds (16.1..17.6 at 0.5 step) advertise 1.0 gap
        range_ac.attributes["min_temp"] = 16.1
        range_ac.attributes["max_temp"] = 17.6
        range_ac.attributes["current_temperature"] = 17.0
        range_ac.attributes["target_temp_low"] = None
        range_ac.attributes["target_temp_high"] = None
        z_tight = build_heating_zones(hass, entry)["climate.lounge"]
        assert z_tight.min_temp_gap == 1.0
        assert (z_tight.target_temp_low, z_tight.target_temp_high) == (16.5, 17.5)

        for task_coro in scheduled_tasks:
            task_coro.close()

    async def test_upward_non_overlapping_range_and_single_point_grid(self) -> None:
        """Upward range moves avoid swap; single-point grids keep step gap."""
        hass = MagicMock()
        hass.config.units.temperature_unit = UnitOfTemperature.CELSIUS
        hass.services.async_call = AsyncMock()
        scheduled_tasks: list[object] = []
        hass.async_create_task = MagicMock(side_effect=scheduled_tasks.append)

        range_ac = SimpleNamespace(
            state="heat_cool",
            attributes={
                "friendly_name": "Lounge AC",
                "current_temperature": 19.0,
                "target_temp_low": 18.0,
                "target_temp_high": 20.0,
                "hvac_modes": ["off", "heat_cool"],
                "min_temp": 16.0,
                "max_temp": 30.0,
                "supported_features": (
                    ClimateEntityFeature.TARGET_TEMPERATURE
                    | ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
                ),
            },
        )
        hass.states.get = MagicMock(return_value=range_ac)

        entry = _make_mock_entry()
        entry.data[CONF_CLIMATE_ENTITIES] = ["climate.lounge"]
        entry.runtime_data = TewkeData(
            host="192.168.1.50",
            tap=MagicMock(
                resources={"heating": MagicMock()},
                set_heating=AsyncMock(
                    side_effect=lambda zones, active=True: HeatingData(
                        active=active, zones=zones
                    )
                ),
            ),
            coordinator=MagicMock(data={}),
            scene_control_types={},
        )

        # 1. Upward non-overlapping move (18..20 -> 22..25, new_low > old_high)
        build_heating_zones(hass, entry)
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                target_temp_low=22.0,
                target_temp_high=25.0,
            ),
        )
        z_up = build_heating_zones(hass, entry)["climate.lounge"]
        assert (z_up.target_temp_low, z_up.target_temp_high) == (22.0, 25.0)
        assert z_up.target_temperature == 23.5

        # 2. Single-point grid (16.1..16.9 at 0.5 step) keeps 0.5 gap and holds pending
        range_ac.attributes["min_temp"] = 16.1
        range_ac.attributes["max_temp"] = 16.9
        range_ac.attributes["current_temperature"] = 16.5
        range_ac.attributes["target_temp_low"] = 16.2
        range_ac.attributes["target_temp_high"] = 16.8
        z_single = build_heating_zones(hass, entry)["climate.lounge"]
        assert z_single.min_temp_gap == 0.5

        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(
                zone_id="climate.lounge",
                target_temp_low=16.5,
                target_temp_high=16.5,
            ),
        )
        z_single_pending = build_heating_zones(hass, entry)["climate.lounge"]
        assert (
            z_single_pending.target_temp_low,
            z_single_pending.target_temp_high,
        ) == (16.5, 16.5)
        range_ac.attributes["target_temp_low"] = 16.5
        range_ac.attributes["target_temp_high"] = 16.5
        z_single_settled = build_heating_zones(hass, entry)["climate.lounge"]
        assert (
            z_single_settled.target_temp_low,
            z_single_settled.target_temp_high,
        ) == (16.5, 16.5)

        # 3. Sub-step zero-grid interval (16.1..16.4 at 1.0 step) keeps scalar span
        range_ac.attributes["min_temp"] = 16.1
        range_ac.attributes["max_temp"] = 16.4
        range_ac.attributes["target_temp_step"] = 1.0
        range_ac.attributes["supported_features"] = (
            ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        )
        range_ac.attributes["target_temp_low"] = 16.15
        range_ac.attributes["target_temp_high"] = 16.35
        hass.services.async_call.reset_mock()
        await async_handle_heating_command(
            hass,
            entry,
            HeatingCommandData(zone_id="climate.lounge", target_temperature=16.25),
        )
        hass.services.async_call.assert_awaited_once_with(
            "climate",
            "set_temperature",
            {
                "entity_id": "climate.lounge",
                "target_temp_low": 16.1,
                "target_temp_high": 16.4,
            },
            blocking=True,
        )
        z_substep = build_heating_zones(hass, entry)["climate.lounge"]
        assert (z_substep.target_temp_low, z_substep.target_temp_high) == (16.1, 16.4)

        for task_coro in scheduled_tasks:
            task_coro.close()


if __name__ == "__main__":
    unittest.main()
