"""Stopping a shade, end to end against the simulated processor."""
import asyncio

import pytest

from homeassistant.helpers import entity_registry as er


async def call(hass, service, shade_id=1, **data):
    entity_id = er.async_get(hass).async_get_entity_id(
        "cover", "crestron", f"crestron_shade_{shade_id}"
    )
    await hass.services.async_call(
        "cover", service, {"entity_id": entity_id, **data}, blocking=True
    )
    return entity_id


@pytest.mark.parametrize("wait", [0.1, 0.7, 2.5, 4.2])
@pytest.mark.parametrize(
    ("shade_id", "service"), [(1, "open_cover"), (2, "close_cover")]
)
async def test_stop_does_not_reverse(hass, processor, entry, wait, shade_id, service):
    await call(hass, service, shade_id)
    await asyncio.sleep(wait)
    pressed_at = processor.shades[shade_id]
    await call(hass, "stop_cover", shade_id)
    await asyncio.sleep(2.5)

    assert processor.reversal(shade_id) < 0.3
    # It stopped soon after: within 1.5 seconds of travel at 5.6% per second
    assert abs(processor.shades[shade_id] - pressed_at) / 655.35 < 8.5
    assert processor.shades[shade_id] == pytest.approx(processor.targets[shade_id])


async def test_stop_shade_moved_by_a_keypad(hass, processor, entry):
    processor.targets[1] = 65535
    await asyncio.sleep(1)
    await call(hass, "stop_cover")
    await asyncio.sleep(2)
    assert processor.reversal(1) < 0.3
    assert processor.shades[1] < 65535 * 0.25


async def test_stop_leaves_a_resting_shade_alone(hass, processor, entry):
    processor.shades[1] = processor.targets[1] = 30000
    await call(hass, "stop_cover")
    assert processor.commands == [(1, 30000)]


async def test_second_stop_does_not_reverse(hass, processor, entry):
    await call(hass, "open_cover")
    await asyncio.sleep(2)
    await call(hass, "stop_cover")
    await asyncio.sleep(0.3)
    await call(hass, "stop_cover")
    await asyncio.sleep(2)
    assert processor.reversal(1) < 0.3


async def test_stop_near_the_end_stays_within_the_target(hass, processor, entry):
    await call(hass, "set_cover_position", position=10)
    await asyncio.sleep(1.9)
    await call(hass, "stop_cover")
    assert processor.commands[-1][1] <= 6554


async def test_stop_after_dropped_connection_sends_a_new_position(
    hass, processor, entry
):
    await call(hass, "open_cover")
    await asyncio.sleep(2)
    processor.drop_commands = 1
    await call(hass, "stop_cover")
    await asyncio.sleep(2)
    assert processor.reversal(1) < 0.3
    assert processor.shades[1] < 65535 * 0.25


async def test_state_follows_the_movement(hass, processor, entry):
    entity_id = await call(hass, "set_cover_position", position=20)
    await asyncio.sleep(2)
    state = hass.states.get(entity_id)
    assert state.state == "opening"
    assert 0 < state.attributes["current_position"] < 20
    await asyncio.sleep(4.5)
    state = hass.states.get(entity_id)
    assert state.state == "open"
    assert state.attributes["current_position"] == 20
