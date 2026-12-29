"""Track moving shades so that they can be stopped without reversing.

The Crestron Home API has no stop command. The only way to stop a shade is to
send it a new target position. By the time that command takes effect the shade
has moved on, so a target equal to the last reported position makes the shade
travel back. ShadeMotion estimates where the shade will be instead.

Positions here are raw Crestron positions (0-65535) and times are seconds from
a monotonic clock.
"""
from __future__ import annotations

from collections import deque

MIN_POSITION = 0
MAX_POSITION = 65535

# Used until a shade's real speed has been measured: full travel in 20 seconds.
# Too fast makes the shade run on a little, too slow makes it travel back.
DEFAULT_SPEED = MAX_POSITION / 20

# A shade within 1% of its target has arrived.
ARRIVED_TOLERANCE = MAX_POSITION // 100

# A shade that was moving and has not changed for this long has stopped.
SETTLE_TIME = 3.0

# Reports lag behind the shade, but one that has not changed for longer than this
# may have stopped by itself, so do not guess further ahead.
MAX_REPORT_AGE = 1.5

# A commanded shade that has not started to move after this long will not move.
START_TIME = 6.0


class ShadeMotion:
    """One movement of one shade."""

    def __init__(
        self,
        now: float,
        position: int,
        target: int | None = None,
        speed: float | None = None,
    ) -> None:
        """Start tracking. Without a target the movement was not started by us."""
        self.target = target
        self._started = now
        self._known_speed = speed
        self._changes = 0
        self._last_change = now
        self._last_at_rest = now
        # The fastest speed seen, because the last reports include slowing down
        self.measured_speed: float | None = None
        # Each distinct position with the time it was first reported.
        self._samples: deque[tuple[float, int]] = deque([(now, position)], maxlen=5)

    @property
    def position(self) -> int:
        """Return the last reported position."""
        return self._samples[-1][1]

    @property
    def direction(self) -> int:
        """Return 1 when opening, -1 when closing and 0 when not known."""
        if self.target is not None:
            delta = self.target - self.position
        elif self._changes:
            delta = self._samples[-1][1] - self._samples[-2][1]
        else:
            delta = 0
        return (delta > 0) - (delta < 0)

    @property
    def speed(self) -> float | None:
        """Return the measured speed in positions per second, if there is one."""
        if self._changes == 0:
            return self._known_speed
        if self._changes == 1:
            # It started somewhere after the last report at rest, so it moves at
            # least this fast
            (_, start), (moved_at, position) = self._samples
            slowest = 0.0
            if moved_at > self._last_at_rest:
                slowest = abs(position - start) / (moved_at - self._last_at_rest)
            return max(slowest, self._known_speed or DEFAULT_SPEED)
        # The first sample predates the movement, so it says nothing about speed
        samples = list(self._samples)[-min(self._changes, len(self._samples)) :]
        direction = self.direction
        first = len(samples) - 1
        while first and (samples[first][1] - samples[first - 1][1]) * direction > 0:
            first -= 1
        elapsed = samples[-1][0] - samples[first][0]
        if elapsed <= 0:
            return self._known_speed
        return abs(samples[-1][1] - samples[first][1]) / elapsed

    def add(self, now: float, position: int) -> None:
        """Add a position reported by the processor."""
        if not self._changes and position == self.position:
            self._last_at_rest = now
        if position != self.position and now > self._samples[-1][0]:
            self._samples.append((now, position))
            self._changes += 1
            self._last_change = now
            if self._changes >= 2 and (speed := self.speed):
                self.measured_speed = max(self.measured_speed or 0, speed)

    def retarget(self, now: float, target: int) -> None:
        """Note that the moving shade was sent to a new target."""
        self.target = target
        self._last_change = max(self._last_change, now)

    def is_finished(self, now: float) -> bool:
        """Return True when the shade has arrived or come to rest."""
        if (
            self.target is not None
            and abs(self.target - self.position) <= ARRIVED_TOLERANCE
        ):
            return True
        limit = SETTLE_TIME if self._changes else START_TIME
        return now - self._last_change >= limit

    def stop_target(self, now: float, lead_time: float) -> int:
        """Return the position to send so that the shade stops without reversing.

        This is where the shade will be lead_time seconds from now, and never
        beyond the target that it is already travelling to.
        """
        reported_at, position = self._samples[-1]
        direction = self.direction
        speed = self.speed or DEFAULT_SPEED
        age = min(now - reported_at, MAX_REPORT_AGE)
        ahead = position + direction * speed * (age + lead_time)
        if self.target is not None:
            if direction > 0:
                ahead = min(ahead, max(self.target, position))
            elif direction < 0:
                ahead = max(ahead, min(self.target, position))
        return round(min(max(ahead, MIN_POSITION), MAX_POSITION))
