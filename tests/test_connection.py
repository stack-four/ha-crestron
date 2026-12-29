"""Staying connected to the processor."""
from homeassistant.config_entries import SOURCE_REAUTH


async def test_expired_session_logs_in_again(hass, processor, entry):
    coordinator = hass.data["crestron"][entry.entry_id]
    processor.key += 1  # the processor forgot our session
    await coordinator.async_refresh()
    assert coordinator.last_update_success
    assert processor.logins == 2

    processor.key += 1
    assert await coordinator.set_shade_position(1, 50)
    assert processor.commands == [(1, 32768)]


async def test_one_failed_ping_keeps_shades_available(hass, processor, entry):
    coordinator = hass.data["crestron"][entry.entry_id]
    processor.ping_status = 503
    await coordinator.async_refresh()
    await coordinator.async_refresh()
    assert coordinator.is_connected
    await coordinator.async_refresh()
    assert not coordinator.is_connected
    processor.ping_status = 200
    await coordinator.async_refresh()
    assert coordinator.is_connected


async def test_restarting_processor_does_not_ask_for_a_new_token(
    hass, processor, entry
):
    coordinator = hass.data["crestron"][entry.entry_id]
    processor.key += 1
    processor.login_status = 503
    await coordinator.async_refresh()
    assert not coordinator.last_update_success
    assert not hass.config_entries.flow.async_progress()

    processor.login_status = 200
    await coordinator.async_refresh()
    assert coordinator.last_update_success


async def test_rejected_token_asks_for_a_new_one(hass, processor, entry):
    coordinator = hass.data["crestron"][entry.entry_id]
    processor.key += 1
    processor.login_status = 401
    await coordinator.async_refresh()
    await hass.async_block_till_done()
    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_REAUTH]


async def test_options_form_saves_the_stop_lead_time(hass, processor, entry):
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {"scan_interval": 30, "stop_lead_time": 1.5}
    )
    assert hass.data["crestron"][entry.entry_id]._stop_lead_time == 1.5
