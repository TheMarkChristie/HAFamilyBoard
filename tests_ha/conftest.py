"""Family Board against a real Home Assistant (pytest-homeassistant-custom-component). Run from the repository root,
with a Python that has the harness installed:

    python -m pytest -c tests_ha/pytest.ini tests_ha -q

The cards' serving needs Home Assistant's frontend, which the harness does not install, so the integration is set up
without its dependencies and without its async_setup (which only serves the cards). The calendar and to-do actions the
board reads through are stood in for by test services; a Microsoft account is its coordinator with a stand-in Graph."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

if sys.platform == "win32":
    # Home Assistant does not run on Windows; its harness does, almost. asyncio's own loop needs a local socket pair
    # there, which the harness's socket guard refuses. Nothing here goes on the network (Graph is stood in for).
    import pytest_socket

    pytest_socket.disable_socket = lambda *args, **kwargs: None

from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse  # noqa: E402
from homeassistant.loader import async_get_integration  # noqa: E402

DOMAIN = "family_board"


@pytest.fixture(autouse=True)
async def light_setup(hass: HomeAssistant, enable_custom_integrations: None):
    await hass.config.async_set_time_zone("Europe/Oslo")
    integration = await async_get_integration(hass, DOMAIN)
    integration.__dict__["dependencies"] = []          # http, frontend, lovelace: only for serving the cards
    with patch("custom_components.family_board.async_setup", AsyncMock(return_value=True)):
        yield


class Provider:
    """calendar.get_events and todo.get_items as a provider would answer them: events and items per entity, and the
    entities whose read fails outright."""

    def __init__(self, hass: HomeAssistant) -> None:
        self.events: dict[str, list[dict[str, Any]]] = {}
        self.items: dict[str, list[dict[str, Any]]] = {}
        self.failing: set[str] = set()
        self.calls: list[tuple[str, list[str]]] = []

        async def get_events(call: ServiceCall) -> dict[str, Any]:
            ids = call.data["entity_id"]
            ids = [ids] if isinstance(ids, str) else list(ids)
            self.calls.append(("calendar", ids))
            if self.failing & set(ids):
                raise RuntimeError("provider down")
            return {e: {"events": self.events.get(e, [])} for e in ids if e in self.events}

        async def get_items(call: ServiceCall) -> dict[str, Any]:
            ids = call.data["entity_id"]
            ids = [ids] if isinstance(ids, str) else list(ids)
            self.calls.append(("todo", ids))
            if self.failing & set(ids):
                raise RuntimeError("provider down")
            return {e: {"items": self.items.get(e, [])} for e in ids if e in self.items}

        hass.services.async_register("calendar", "get_events", get_events, supports_response=SupportsResponse.ONLY)
        hass.services.async_register("todo", "get_items", get_items, supports_response=SupportsResponse.ONLY)


@pytest.fixture
def provider(hass: HomeAssistant) -> Provider:
    return Provider(hass)
