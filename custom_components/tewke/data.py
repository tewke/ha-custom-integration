"""Custom types for the Tewke integration."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    import pytewke
    from homeassistant.config_entries import ConfigEntry
    from pytewke.data import HeatingData, Scene

    from .coordinator import TewkeCoordinator

type TewkeConfigEntry = ConfigEntry[TewkeData]


@dataclass
class ResourceHealthState:
    """Observation health, grace-window, and retry state for one CoAP resource."""

    desired: bool = False
    active: bool = False
    has_data: bool = False
    unhealthy_since: float | None = None
    attempt_count: int = 0
    post_grace_attempts: int = 0
    next_retry_at: float | None = None
    wake_requested: bool = False
    last_error: str | None = None


@dataclass
class PendingZoneCommand:
    """Tracks a recent Tap-originated command to prevent stale HA state echoes."""

    expires_at: float
    in_flight_count: int = 0
    system_mode: str | None = None
    prev_system_mode: str | None = None
    target_temperature: float | None = None
    deferred_temp_mode: str | None = None
    deferred_target_temp_low: float | None = None
    deferred_target_temp_high: float | None = None
    expected_low: float | None = None
    expected_high: float | None = None
    prior_effective_range: tuple[float | None, float | None] = (None, None)
    prev_targets: set[float] = field(default_factory=set)
    prev_lows: set[float] = field(default_factory=set)
    prev_highs: set[float] = field(default_factory=set)
    preset_mode: str | None = None
    prev_preset_modes: set[str | None] = field(default_factory=set)
    fan_mode: str | None = None
    prev_fan_modes: set[str | None] = field(default_factory=set)
    swing_mode: str | None = None
    prev_swing_modes: set[str | None] = field(default_factory=set)


@dataclass
class TewkeData:
    """Data for the Tewke integration."""

    host: str
    tap: pytewke.Tap
    coordinator: TewkeCoordinator
    scene_control_types: dict[str, str]
    pending_scenes: dict[str, Scene] = field(default_factory=dict)
    observe_active: bool = False
    resource_health: dict[str, ResourceHealthState] = field(default_factory=dict)
    heating_enabled: bool | None = None
    initial_heating_sync_done: bool = False
    climate_unsub: Callable[[], None] | None = None
    climate_unloaded: bool = False
    heating_reconcile_unsub: Callable[[], None] | None = None
    heating_commands_in_flight: int = 0
    pending_heating_commands: dict[str, PendingZoneCommand] = field(
        default_factory=dict
    )
    heating_zone_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    heating_push_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    heating_push_dirty: bool = False
    heating_push_result: HeatingData | None = None
    heating_push_debounce_unsub: Callable[[], None] | None = None
