"""Fixtures: a simulated Crestron processor with shades that take time to move."""
from __future__ import annotations

import asyncio
from pathlib import Path
import time

from aiohttp import web
from aiohttp.test_utils import TestServer
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

DOMAIN = "crestron"
SPEED = 65535 / 18  # positions per second


class SimulatedProcessor:
    """Answers like the Crestron Home REST API and moves its shades in real time."""

    def __init__(self) -> None:
        self.command_delay = 0.4  # from receiving a command to the motor acting
        self.shades = {1: 0.0, 2: 65535.0}
        self.targets = {1: 0.0, 2: 65535.0}
        self.history: dict[int, list[float]] = {1: [], 2: []}
        self.commands: list[tuple[int, int]] = []
        self.timers: list[asyncio.TimerHandle] = []
        self.key = 0
        self.logins = 0
        self.login_status = 200
        self.ping_status = 200
        self.drop_commands = 0

    async def run(self) -> None:
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.01)
            now = time.monotonic()
            step, last = SPEED * (now - last), now
            for shade_id, position in self.shades.items():
                delta = self.targets[shade_id] - position
                self.shades[shade_id] += max(-step, min(step, delta))
                self.history[shade_id].append(self.shades[shade_id])

    def reversal(self, shade_id: int) -> float:
        """Return the furthest that the shade travelled back, in percent."""
        worst = 0.0
        moves = self.history[shade_id]
        sign = 1 if max(moves) - moves[0] > moves[0] - min(moves) else -1
        peak = moves[0] * sign
        for position in moves:
            peak = max(peak, position * sign)
            worst = max(worst, peak - position * sign)
        return worst / 655.35

    def _authorized(self, request: web.Request) -> bool:
        return request.headers.get("Crestron-RestAPI-AuthKey") == f"key{self.key}"

    async def ping(self, request: web.Request) -> web.Response:
        return web.Response(status=self.ping_status)

    async def login(self, request: web.Request) -> web.Response:
        if self.login_status != 200:
            return web.Response(status=self.login_status)
        self.logins += 1
        self.key += 1
        return web.json_response({"authkey": f"key{self.key}"})

    async def list_shades(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.Response(status=401)
        await asyncio.sleep(0.1)
        return web.json_response(
            {
                "shades": [
                    {"id": i, "name": f"Shade {i}", "position": round(p)}
                    for i, p in self.shades.items()
                ]
            }
        )

    async def set_state(self, request: web.Request) -> web.Response:
        if not self._authorized(request):
            return web.Response(status=401)
        if self.drop_commands:
            self.drop_commands -= 1
            request.transport.close()
            return web.Response()
        for shade in (await request.json())["shades"]:
            self.commands.append((shade["id"], shade["position"]))
            timer = asyncio.get_running_loop().call_later(
                self.command_delay,
                self.targets.__setitem__,
                shade["id"],
                shade["position"],
            )
            self.timers.append(timer)
        return web.json_response({"status": "success"})


@pytest.fixture(autouse=True)
def _custom_integrations(hass, enable_custom_integrations, monkeypatch):
    """Load the integration from this repository."""
    import custom_components

    monkeypatch.setattr(
        custom_components,
        "__path__",
        [str(Path(__file__).parent.parent / "custom_components")],
    )


@pytest.fixture
async def processor(hass, socket_enabled):
    """Run a simulated processor."""
    simulated = SimulatedProcessor()
    app = web.Application()
    app.router.add_get("/cws/api", simulated.ping)
    app.router.add_get("/cws/api/login", simulated.login)
    app.router.add_get("/cws/api/shades", simulated.list_shades)
    app.router.add_post("/cws/api/shades/setstate", simulated.set_state)
    server = TestServer(app)
    await server.start_server()
    simulated.host = f"127.0.0.1:{server.port}"
    task = asyncio.create_task(simulated.run())
    yield simulated
    task.cancel()
    for timer in simulated.timers:
        timer.cancel()
    await server.close()


@pytest.fixture
async def entry(hass, processor):
    """Set up the integration against the simulated processor."""
    config_entry = MockConfigEntry(
        domain=DOMAIN,
        data={"host": processor.host, "auth_token": "token"},
    )
    config_entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(config_entry.entry_id)
    await hass.async_block_till_done()
    yield config_entry
    await hass.config_entries.async_unload(config_entry.entry_id)
