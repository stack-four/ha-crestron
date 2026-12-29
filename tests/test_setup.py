"""Setting up the integration."""
from homeassistant.helpers import device_registry as dr


async def test_shades_are_linked_to_the_controller(hass, processor, entry):
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
    hub = [device for device in devices if device.via_device_id is None]
    shades = [device for device in devices if device.via_device_id]
    assert len(hub) == 1
    assert [shade.via_device_id for shade in shades] == [hub[0].id] * 2


async def test_setup_uses_no_deprecated_calls(hass, processor, entry, caplog):
    messages = [record.getMessage() for record in caplog.get_records("setup")]
    assert not [message for message in messages if "will stop working" in message]
