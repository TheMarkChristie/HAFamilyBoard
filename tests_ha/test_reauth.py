"""Signing a Microsoft account in again: a try that does not work comes back to the same screen with what went wrong.
Home Assistant deletes the re-authentication repair when the flow ends, so the flow must not end until it has worked."""
from __future__ import annotations

import asyncio
import logging
from contextlib import contextmanager
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import SOURCE_REAUTH
from homeassistant.core import HomeAssistant
from homeassistant.helpers import issue_registry as ir

from custom_components.family_board import const
from custom_components.family_board.graph import GraphAuthError, GraphError, Tokens

FLOW = "custom_components.family_board.config_flow"
REFUSAL = "AADSTS50199: this tenant does not allow the device code sign-in.\r\nTrace ID: 1\r\nCorrelation ID: 2"
CHALLENGE = {"device_code": "d", "user_code": "ABCD", "verification_uri": "https://example.invalid", "interval": 1, "expires_in": 900}


def account_entry(hass: HomeAssistant, account_id: str = "me") -> MockConfigEntry:
    entry = MockConfigEntry(domain=const.DOMAIN, title="Alex", unique_id=f"account:{account_id}", version=1, minor_version=2,
                            data={const.CONF_KIND: const.ENTRY_MICROSOFT, const.CONF_TOKENS: {}, const.CONF_ACCOUNT: {"id": account_id}})
    entry.add_to_hass(hass)
    return entry


class Me:
    """Graph just after a sign-in: who it was. Signing in again has no use for the calendars and lists."""

    def __init__(self, answer: Any) -> None:
        self.answer = answer
        self.tokens = Tokens("new-access", "new-refresh", 9e9)

    async def me(self):
        if isinstance(self.answer, Exception):
            raise self.answer
        return {"id": self.answer, "displayName": "Alex", "userPrincipalName": "alex@example.invalid"}

    async def calendars(self):
        raise GraphError("not asked for when signing in again", 503)

    async def todo_lists(self):
        raise GraphError("not asked for when signing in again", 503)


async def start_reauth(hass: HomeAssistant, entry: MockConfigEntry) -> str:
    entry.async_start_reauth(hass)
    await hass.async_block_till_done()
    return next(f["flow_id"] for f in hass.config_entries.flow.async_progress()
                if f["context"].get("source") == SOURCE_REAUTH and f["context"].get("entry_id") == entry.entry_id)


def repair(hass: HomeAssistant, entry: MockConfigEntry):
    return ir.async_get(hass).async_get_issue("homeassistant", f"config_entry_reauth_{const.DOMAIN}_{entry.entry_id}")


@contextmanager
def microsoft(poll: Any, me: Any = "me", start: Any = None):
    """The login service and Graph for one try. poll: what waiting for the phone ends in (None: signed in)."""
    approved = asyncio.Event()

    async def wait_for_the_phone(*args: Any, **kwargs: Any) -> Tokens:
        await approved.wait()
        if poll is not None:
            raise poll
        return Tokens("access", "refresh", 9e9)

    begin = AsyncMock(side_effect=start) if start is not None else AsyncMock(return_value=CHALLENGE)
    with patch(f"{FLOW}.start_device_login", begin), patch(f"{FLOW}.poll_device_login", wait_for_the_phone), \
            patch(f"{FLOW}.GraphClient", return_value=Me(me)), patch(f"{FLOW}.async_get_clientsession"):
        yield approved


async def attempt(hass: HomeAssistant, flow_id: str, approved: asyncio.Event) -> dict[str, Any]:
    """Press Submit, finish on the phone, and give what the flow shows then."""
    result = await hass.config_entries.flow.async_configure(flow_id, {})
    if result["type"] != "progress":
        return result
    approved.set()
    await hass.async_block_till_done(wait_background_tasks=True)
    flow = hass.config_entries.flow._progress.get(flow_id)
    if flow is not None and flow.cur_step["type"] == "progress_done":
        result = await hass.config_entries.flow.async_configure(flow_id)      # as the frontend does
    else:
        result = flow.cur_step if flow is not None else None
    assert flow_id in hass.config_entries.flow._progress, \
        f"the flow ended, and Home Assistant's re-authentication repair with it ({result and result.get('reason')})"
    return result


@pytest.mark.parametrize(("poll", "me", "error"), [
    (GraphAuthError("expired_token"), "me", "signin_expired"),
    (GraphAuthError("authorization_declined"), "me", "signin_declined"),
    (GraphError(REFUSAL, 400), "me", "signin_refused"),
    (None, "somebody-else", "wrong_account"),
    (None, "other", "wrong_account"),                     # an account that has its own sign-in waiting
    (None, GraphError("Graph timed out"), "cannot_connect"),
])
async def test_a_try_that_fails_keeps_the_flow_and_its_repair(hass: HomeAssistant, poll, me, error, caplog) -> None:
    entry, other = account_entry(hass), account_entry(hass, "other")
    flow_id = await start_reauth(hass, entry)
    await start_reauth(hass, other)
    assert repair(hass, entry) is not None
    with caplog.at_level(logging.WARNING, logger=FLOW), microsoft(poll, me) as approved:
        shown = await attempt(hass, flow_id, approved)
    assert shown["type"] == "form" and shown["step_id"] == "reauth_confirm" and shown["errors"] == {"base": error}
    assert shown["description_placeholders"]["account"] == "Alex"
    assert repair(hass, entry) is not None
    if error == "signin_refused":
        assert shown["description_placeholders"]["error"] == "AADSTS50199: this tenant does not allow the device code sign-in."
        assert "AADSTS50199" in caplog.text and "Correlation ID" in caplog.text
    # and Submit gets a new code, which works
    with microsoft(None) as approved:
        result = await hass.config_entries.flow.async_configure(flow_id, {})
        assert result["type"] == "progress"
        approved.set()
        await hass.async_block_till_done(wait_background_tasks=True)
        if hass.config_entries.flow._progress.get(flow_id):
            await hass.config_entries.flow.async_configure(flow_id)
        await hass.async_block_till_done()
    assert entry.data[const.CONF_TOKENS]["refresh_token"] == "new-refresh"
    assert flow_id not in hass.config_entries.flow._progress and repair(hass, entry) is None


@pytest.mark.parametrize(("failure", "error"), [
    (GraphError(REFUSAL, 401), "signin_refused"),
    (GraphError("login service unreachable: timed out"), "cannot_connect"),
    (GraphError("login service answered HTTP 503 without JSON", 503), "cannot_connect"),
])
async def test_a_code_that_cannot_be_had_is_told_on_the_same_screen(hass: HomeAssistant, failure, error, caplog) -> None:
    entry = account_entry(hass)
    flow_id = await start_reauth(hass, entry)
    with caplog.at_level(logging.WARNING, logger=FLOW), microsoft(None, start=failure):
        shown = await hass.config_entries.flow.async_configure(flow_id, {})
    assert shown["type"] == "form" and shown["step_id"] == "reauth_confirm" and shown["errors"] == {"base": error}
    assert repair(hass, entry) is not None and str(failure).splitlines()[0] in caplog.text


def test_every_error_the_sign_in_screen_can_show_has_words() -> None:
    import json
    from pathlib import Path

    folder = Path(__file__).resolve().parents[1] / "custom_components" / "family_board"
    strings = json.loads((folder / "strings.json").read_text(encoding="utf-8"))
    assert strings == json.loads((folder / "translations" / "en.json").read_text(encoding="utf-8"))
    errors = strings["config"]["error"]
    for key in ("cannot_connect", "signin_expired", "signin_declined", "signin_refused", "wrong_account"):
        assert errors.get(key), key
    assert "{error}" in errors["signin_refused"]
