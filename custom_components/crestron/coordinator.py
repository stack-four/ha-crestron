"""Crestron data coordinator."""
from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import time
from typing import Any, Awaitable, Dict

import async_timeout

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed


from .api import (
    ApiAuthError,
    ApiError,
    ApiConnectionError,
    ApiTimeoutError,
    CrestronAPI,
    CLOSED_VALUE,
    OPEN_VALUE,
    ShadeState,
    convert_position_to_ha,
    convert_position_from_ha
)
from .const import (
    CONF_SCAN_INTERVAL,
    CONF_STOP_LEAD_TIME,
    DEFAULT_SCAN_INTERVAL,
    DEFAULT_STOP_LEAD_TIME,
    DOMAIN,
)
from .motion import ShadeMotion

_LOGGER = logging.getLogger(__name__)

# While a shade moves, ask the processor for positions this often (seconds)
TRACKING_INTERVAL = 1.0
MAX_TRACKING_TIME = 180

# A stop is only useful at once: give up on a slow request and send a new position
STOP_TIMEOUT = 5
STOP_ATTEMPTS = 3
STOP_SAMPLE_DELAY = 0.3


class CrestronCoordinator(DataUpdateCoordinator[Dict[str, Any]]):
    """Crestron coordinator."""

    def __init__(self, hass: HomeAssistant, api: CrestronAPI, options: Dict[str, Any]):
        """Initialize coordinator."""
        self.api = api
        self.options = options
        self.platforms = []
        self._shades = {}
        self._raw_positions: Dict[int, int] = {}
        self._motions: Dict[int, ShadeMotion] = {}
        self._speeds: Dict[int, float] = {}
        self._tracking_task: asyncio.Task | None = None
        scan_interval = options.get(CONF_SCAN_INTERVAL, DEFAULT_SCAN_INTERVAL)

        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=timedelta(seconds=scan_interval),
        )
        self._is_connected = False
        self._connection_errors = 0
        self._max_connection_errors = 3

    @property
    def shades(self) -> Dict[int, Dict[str, Any]]:
        """Return cached shades."""
        return self._shades

    @property
    def unique_id(self) -> str:
        """Return a unique ID."""
        return f"crestron_{self.api.host}"

    @property
    def is_connected(self) -> bool:
        """Return if api is connected."""
        return self._is_connected

    async def _async_update_data(self) -> Dict[str, Any]:
        """Fetch data from API endpoint."""
        try:
            async with async_timeout.timeout(30):
                # First try to ping to check connectivity
                if not await self.api.ping():
                    raise ApiConnectionError("Failed to ping API")

                # Fetch shades
                shade_states = await self.api.get_shades()

                self._process_shades(shade_states, time.monotonic())
                self._start_tracking()

                # If we got here, update was successful
                if not self._is_connected:
                    _LOGGER.info("Connection to Crestron API restored")
                self._is_connected = True
                self._connection_errors = 0

                # Return data
                return {
                    "shades": self._shades,
                    "connected": self._is_connected,
                }
        except ApiAuthError as err:
            self._is_connected = False
            # Raising ConfigEntryAuthFailed will cancel future updates
            # and start a config flow with SOURCE_REAUTH (async_step_reauth)
            raise ConfigEntryAuthFailed(f"Authentication failed: {err}") from err
        except ApiConnectionError as err:
            self._connection_errors += 1
            if self._connection_errors >= self._max_connection_errors:
                self._is_connected = False
                _LOGGER.error(
                    "Connection lost to Crestron API after %s consecutive errors",
                    self._connection_errors
                )
            _LOGGER.error("Connection error during update: %s", err)
            raise UpdateFailed(f"Error connecting to API: {err}") from err
        except ApiTimeoutError as err:
            self._connection_errors += 1
            if self._connection_errors >= self._max_connection_errors:
                self._is_connected = False
            _LOGGER.error("Timeout during update: %s", err)
            raise UpdateFailed(f"Timeout connecting to API: {err}") from err
        except ApiError as err:
            _LOGGER.error("API error during update: %s", err)
            raise UpdateFailed(f"Error communicating with API: {err}") from err
        except asyncio.TimeoutError as err:
            self._connection_errors += 1
            if self._connection_errors >= self._max_connection_errors:
                self._is_connected = False
            _LOGGER.error("Async timeout during update: %s", err)
            raise UpdateFailed(f"Timeout during update: {err}") from err
        except Exception as err:
            _LOGGER.exception("Unexpected error during update: %s", err)
            raise UpdateFailed(f"Unexpected error: {err}") from err

    def has_shade(self, shade_id: int) -> bool:
        """Check if shade exists."""
        return shade_id in self._shades

    @property
    def _stop_lead_time(self) -> float:
        """Return how far ahead of a moving shade to stop it, in seconds."""
        options = self.config_entry.options if self.config_entry else self.options
        return options.get(CONF_STOP_LEAD_TIME, DEFAULT_STOP_LEAD_TIME)

    def direction(self, shade_id: int) -> int:
        """Return 1 when the shade is opening, -1 when closing, otherwise 0."""
        motion = self._motions.get(shade_id)
        return motion.direction if motion else 0

    def _process_shades(self, shade_states: list[ShadeState], now: float) -> None:
        """Store the shades reported by the processor and follow their movement."""
        self._shades = {
            shade.id: {
                "id": shade.id,
                "name": shade.name,
                "position": convert_position_to_ha(shade.position),
                "connection_status": shade.connectionStatus,
                "room_id": shade.roomId,
                "type": shade.subType,
            }
            for shade in shade_states
        }

        for shade in shade_states:
            previous = self._raw_positions.get(shade.id)
            self._raw_positions[shade.id] = shade.position
            motion = self._motions.get(shade.id)

            if motion is None:
                # Moved by a keypad or the Crestron app: watch it until it rests
                if previous is not None and previous != shade.position:
                    self._motions[shade.id] = ShadeMotion(
                        now, shade.position, speed=self._speeds.get(shade.id)
                    )
                continue

            motion.add(now, shade.position)
            if motion.is_finished(now):
                _LOGGER.debug(
                    "Shade %s came to rest at %s (target %s)",
                    shade.id, shade.position, motion.target,
                )
                self._end_motion(shade.id)

        for shade_id in self._motions.keys() - self._shades.keys():
            del self._motions[shade_id]

    async def _read_shades(self) -> None:
        """Read the shades now, without the connectivity check of a full update."""
        sent = time.monotonic()
        shade_states = await self.api.get_shades()
        self._process_shades(shade_states, (sent + time.monotonic()) / 2)

    def _end_motion(self, shade_id: int) -> None:
        """Stop following a shade, but remember how fast it moves."""
        motion = self._motions.pop(shade_id, None)
        if motion and motion.measured_speed:
            self._speeds[shade_id] = motion.measured_speed

    def _start_tracking(self) -> None:
        """Poll quickly until no shade is moving."""
        if self._tracking_task and not self._tracking_task.done():
            return
        if not self._motions:
            return
        if self.config_entry:
            # Home Assistant cancels this when the entry is unloaded
            self._tracking_task = self.config_entry.async_create_background_task(
                self.hass, self._track_motion(), f"{DOMAIN} shade tracking"
            )
        else:
            self._tracking_task = self.hass.async_create_task(self._track_motion())

    async def _track_motion(self) -> None:
        """Follow moving shades, with one request at a time."""
        deadline = time.monotonic() + MAX_TRACKING_TIME
        failures = 0
        while self._motions and time.monotonic() < deadline:
            try:
                await self._read_shades()
                self.async_update_listeners()
                failures = 0
            except ApiError as err:
                failures += 1
                _LOGGER.debug("Could not follow the moving shades: %s", err)
                if failures >= 3:
                    # Leave it to the regular update to report the problem
                    break
            await asyncio.sleep(TRACKING_INTERVAL)

        self._motions.clear()
        self.async_update_listeners()

    async def open_shade(self, shade_id: int) -> bool:
        """Open a shade."""
        return await self._move_shade(shade_id, OPEN_VALUE)

    async def close_shade(self, shade_id: int) -> bool:
        """Close a shade."""
        return await self._move_shade(shade_id, CLOSED_VALUE)

    async def set_shade_position(self, shade_id: int, position: int) -> bool:
        """Set shade position (0-100)."""
        return await self._move_shade(shade_id, convert_position_from_ha(position))

    async def _move_shade(self, shade_id: int, target: int) -> bool:
        """Send a shade to a raw Crestron position and follow it there."""
        if not self.has_shade(shade_id):
            _LOGGER.error("Shade %s not found", shade_id)
            return False

        self._end_motion(shade_id)
        motion = ShadeMotion(
            time.monotonic(),
            self._raw_positions[shade_id],
            target,
            self._speeds.get(shade_id),
        )
        # Follow the shade from before the command is sent, so that a stop
        # pressed right after it already knows which way the shade goes
        self._motions[shade_id] = motion
        self._start_tracking()

        result = await self._send(shade_id, self.api.set_position(shade_id, target))
        if not result and self._motions.get(shade_id) is motion:
            del self._motions[shade_id]
        self.async_update_listeners()
        return result

    async def stop_shade(self, shade_id: int) -> bool:
        """Stop a shade.

        There is no stop command, so this sends the shade to the place where it
        will be by the time the command takes effect. See motion.py.
        """
        if not self.has_shade(shade_id):
            _LOGGER.error("Shade %s not found", shade_id)
            return False

        return await self._send(shade_id, self._stop_shade(shade_id))

    async def _stop_shade(self, shade_id: int) -> bool:
        """Send the stop position."""
        if not self.direction(shade_id):
            # Not started from here. Two quick readings show if and how it moves.
            await self._read_shades()
            self._motions[shade_id] = ShadeMotion(
                time.monotonic(),
                self._raw_positions[shade_id],
                speed=self._speeds.get(shade_id),
            )
            await asyncio.sleep(STOP_SAMPLE_DELAY)
            await self._read_shades()

        for attempt in range(STOP_ATTEMPTS):
            now = time.monotonic()
            motion = self._motions.get(shade_id)
            if motion:
                target = motion.stop_target(now, self._stop_lead_time)
                motion.retarget(now, target)
            else:
                target = self._raw_positions[shade_id]
            _LOGGER.debug(
                "Stopping shade %s at %s, last reported at %s",
                shade_id, target, self._raw_positions[shade_id],
            )
            try:
                # No retries in the API client, because those would send this
                # same position after the shade has moved past it
                result = await self.api.set_position(
                    shade_id, target, timeout=STOP_TIMEOUT, max_retries=0
                )
            except (ApiConnectionError, ApiTimeoutError):
                if attempt == STOP_ATTEMPTS - 1:
                    raise
                continue
            self._start_tracking()
            self.async_update_listeners()
            return result
        return False

    async def _send(self, shade_id: int, command: Awaitable[bool]) -> bool:
        """Run a command and log its failure."""
        try:
            return await command
        except ApiAuthError as err:
            _LOGGER.error("Authentication error for shade %s: %s", shade_id, err)
            # The regular update asks the user to sign in again
            await self.async_request_refresh()
        except ApiError as err:
            _LOGGER.error("Error controlling shade %s: %s", shade_id, err)
        except Exception as err:
            _LOGGER.exception("Unexpected error controlling shade %s: %s", shade_id, err)
        return False
