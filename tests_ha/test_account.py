"""A Microsoft account's coordinator in a real Home Assistant, with Graph stood in for: a calendar or list that has gone
is left out and raised as a repair issue, one that fails keeps what it showed, To Do lists are read through their
changes, the board's week is answered from the last read, and an expired sign-in asks the account itself to sign in."""
from __future__ import annotations

from dataclasses import asdict
from datetime import date, datetime, timedelta
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.components.todo import TodoItem, TodoItemStatus
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.family_board import const
from custom_components.family_board.account import AccountCoordinator
from custom_components.family_board.calendar import GraphCalendar
from custom_components.family_board.todo import GraphTodoList
from custom_components.family_board.graph import GraphAuthError, GraphError


def event(subject: str, start: str, end: str) -> dict[str, Any]:
    return {"id": subject, "subject": subject, "isAllDay": False, "start": {"dateTime": start, "timeZone": "Europe/Oslo"},
            "end": {"dateTime": end, "timeZone": "Europe/Oslo"}}


def task(task_id: str, title: str, status: str = "notStarted", completed: str | None = None) -> dict[str, Any]:
    out = {"id": task_id, "title": title, "status": status}
    if completed:
        out["completedDateTime"] = {"dateTime": completed, "timeZone": "UTC"}
    return out


class Graph:
    """Graph as the account sees it: its calendars and lists, each calendar's events, each list's changes feed."""

    def __init__(self) -> None:
        self.calendars_list = [{"id": "c1", "name": "Calendar", "isDefaultCalendar": True}]
        self.lists = [{"id": "l1", "displayName": "Chores"}, {"id": "l2", "displayName": "Tesco"}]
        self.events: dict[str, list[dict[str, Any]]] = {"c1": [event("Band practice", "2026-10-19T17:00:00", "2026-10-19T18:00:00")]}
        self.feeds: dict[str, list[Any]] = {}            # list id -> answers, in turn: (changed, removed, link) or an exception
        self.failing: dict[str, Exception] = {}
        self.views: list[tuple[str, datetime, datetime]] = []
        self.delta_calls: list[tuple[str, str | None]] = []

    async def calendars(self):
        return self.calendars_list

    async def calendar_view(self, cal_id, start, end, tz):
        self.views.append((cal_id, start, end))
        if cal_id in self.failing:
            raise self.failing[cal_id]
        return self.events.get(cal_id, [])

    async def todo_lists(self):
        return self.lists

    async def tasks_delta(self, list_id, link):
        self.delta_calls.append((list_id, link))
        if list_id in self.failing:
            raise self.failing[list_id]
        answer = self.feeds[list_id].pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def tasks(self, list_id):
        return []


@pytest.fixture
async def account(hass: HomeAssistant, freezer: FrozenDateTimeFactory):
    freezer.move_to("2026-10-19 08:00:00+02:00")
    entry = MockConfigEntry(domain=const.DOMAIN, title="Alex", version=1, minor_version=2,
                            data={const.CONF_KIND: const.ENTRY_MICROSOFT, const.CONF_TOKENS: {}, const.CONF_ACCOUNT: {"id": "me", "upn": "alex@example.invalid"}},
                            options={const.CONF_ACCOUNT_NAME: "Alex", const.CONF_CALENDAR_IDS: ["c1", "c2"], const.CONF_LIST_IDS: ["l1", "l2"]})
    entry.add_to_hass(hass)
    coordinator = AccountCoordinator(hass, entry)
    coordinator.client = Graph()
    return coordinator


async def test_a_calendar_that_has_gone_is_left_out_and_raised_not_a_failed_read(hass: HomeAssistant, account) -> None:
    graph = account.client
    graph.feeds = {"l1": [([task("t1", "Bins")], [], "L1")], "l2": [([task("m1", "Milk")], [], "L2")]}
    await account.async_refresh()
    assert account.last_update_success
    assert [e.summary for e in account.data["calendars"]["c1"]["events"]] == ["Band practice"]
    assert account.data["calendars"]["c2"]["missing"] and account.data["calendars"]["c2"]["events"] == []
    issues = [i for (d, i) in ir.async_get(hass).issues if d == const.DOMAIN]
    assert len(issues) == 1 and issues[0].startswith(f"account_{account.entry.entry_id}_calendar_")
    assert GraphCalendar(account, "c1").available and not GraphCalendar(account, "c2").available   # gone: unavailable, not empty
    # shared again: the issue goes
    graph.calendars_list.append({"id": "c2", "name": "Family"})
    graph.feeds = {"l1": [([], [], "L1b")], "l2": [([], [], "L2b")]}
    await account.async_refresh()
    assert not [i for (d, i) in ir.async_get(hass).issues if d == const.DOMAIN]


async def test_a_list_never_read_is_unavailable_not_empty(hass: HomeAssistant, account) -> None:
    graph = account.client
    graph.calendars_list.append({"id": "c2", "name": "Family"})
    graph.feeds = {"l1": [([task("t1", "Bins")], [], "L1")]}
    graph.failing["l2"] = GraphError("busy", 503)
    await account.async_refresh()
    assert account.last_update_success
    assert GraphTodoList(account, "l1").available and not GraphTodoList(account, "l2").available


async def test_one_list_failing_keeps_what_it_showed_and_only_all_failing_fails_the_read(hass: HomeAssistant, account) -> None:
    graph = account.client
    graph.calendars_list.append({"id": "c2", "name": "Family"})
    graph.feeds = {"l1": [([task("t1", "Bins")], [], "L1")], "l2": [([task("m1", "Milk")], [], "L2")]}
    await account.async_refresh()
    graph.failing["l2"] = GraphError("busy", 503)
    graph.feeds["l1"] = [([task("t2", "Hoover")], [], "L1b")]
    await account.async_refresh()
    assert account.last_update_success
    assert [i.summary for i in account.data["lists"]["l1"]["items"]] == ["Bins", "Hoover"]
    assert [i.summary for i in account.data["lists"]["l2"]["items"]] == ["Milk"]                  # kept
    for resource in ("c1", "c2", "l1"):
        graph.failing[resource] = GraphError("busy", 503)
    await account.async_refresh()
    assert not account.last_update_success


async def test_lists_are_read_through_their_changes_and_start_over_when_the_link_expires(hass: HomeAssistant, account, freezer: FrozenDateTimeFactory) -> None:
    graph = account.client
    graph.feeds = {
        "l1": [([task("t1", "Bins"), task("t2", "Hoover")], [], "L1"),
               ([task("t2", "Hoover", "completed", "2026-10-19T06:10:00")], ["t1"], "L1b"),
               GraphError("sync state not found", 410),
               ([task("t3", "Dishes")], [], "L1c")],
        "l2": [([], [], "L2"), ([], [], "L2b"), ([], [], "L2c")],
    }
    await account.async_refresh()
    assert graph.delta_calls[-2:] == [("l1", None), ("l2", None)]                                # first: everything
    await account.async_refresh()
    assert ("l1", "L1") in graph.delta_calls                                                     # then only the changes
    items = account.data["lists"]["l1"]["items"]
    assert [(i.uid, i.status.value) for i in items] == [("t2", "completed")]
    assert account.data["lists"]["l1"]["completed"] == {"t2": "2026-10-19T06:10:00+00:00"}
    await account.async_refresh()                                                                # the link has expired
    assert graph.delta_calls[-3:] == [("l1", "L1b"), ("l1", None), ("l2", "L2b")]
    assert [i.summary for i in account.data["lists"]["l1"]["items"]] == ["Dishes"]


async def test_the_boards_week_is_answered_from_the_last_read(hass: HomeAssistant, account) -> None:
    graph = account.client
    graph.calendars_list.append({"id": "c2", "name": "Family"})
    graph.feeds = {"l1": [([], [], "L1")], "l2": [([], [], "L2")]}
    await account.async_refresh()
    views = len(graph.views)
    day = dt_util.start_of_local_day(dt_util.now().date() - timedelta(days=1))
    week = await account.async_events("c1", day, day + timedelta(days=9))
    assert [e.summary for e in week] == ["Band practice"] and len(graph.views) == views               # no new request
    await account.async_events("c1", day, day + timedelta(days=60))                             # a month view: Graph
    assert len(graph.views) == views + 1


async def test_an_expired_sign_in_asks_the_account_to_sign_in_not_whoever_asked(hass: HomeAssistant, account) -> None:
    account.client.failing["c1"] = GraphAuthError("invalid_grant")
    day = dt_util.start_of_local_day(dt_util.now().date())
    with pytest.raises(HomeAssistantError) as raised:
        await account.async_raw_events("c1", day, day + timedelta(days=200))
    assert type(raised.value) is HomeAssistantError
    await hass.async_block_till_done()
    flows = [f for f in hass.config_entries.flow.async_progress() if f["context"].get("source") == "reauth"]
    assert [f["context"].get("entry_id") for f in flows] == [account.entry.entry_id]


# ---- unticking what has gone, under the account's Configure -----------------------------------------------------------


def boxes(result: dict[str, Any], key: str) -> tuple[dict[str, str], list[str]]:
    """One tick list of the Configure form as the frontend has it: the boxes it draws (value -> label) and what it
    holds as ticked, which it sends back with the form."""
    marker, selector = next((m, s) for m, s in result["data_schema"].schema.items() if m.schema == key)
    return {o["value"]: o["label"] for o in selector.config["options"]}, marker.default()


async def read_everything_then_lose_c2_and_l2(account) -> None:
    graph = account.client
    graph.calendars_list.append({"id": "c2", "name": "Family"})
    graph.feeds = {"l1": [([], [], "L1")], "l2": [([], [], "L2")]}
    await account.async_refresh()
    del graph.calendars_list[1], graph.lists[1]
    graph.feeds = {"l1": [([], [], "L1b")]}


def issue_names(hass: HomeAssistant) -> list[str]:
    return sorted(i.translation_placeholders["name"] for (d, _), i in ir.async_get(hass).issues.items() if d == const.DOMAIN)


async def test_configure_can_untick_a_calendar_and_a_list_that_have_gone(hass: HomeAssistant, account) -> None:
    await read_everything_then_lose_c2_and_l2(account)
    await account.async_refresh()
    entry = account.entry
    entry.runtime_data = account
    result = await hass.config_entries.options.async_init(entry.entry_id)
    for key in (const.CONF_CALENDAR_IDS, const.CONF_LIST_IDS):
        drawn, ticked = boxes(result, key)
        assert set(ticked) <= set(drawn), f"{key}: something is ticked that has no box to untick"
    assert boxes(result, const.CONF_CALENDAR_IDS)[0]["c2"] == "Family (gone)"
    assert boxes(result, const.CONF_LIST_IDS)[0]["l2"] == "Tesco (gone)"
    form = {const.CONF_ACCOUNT_NAME: "Alex", const.CONF_CALENDAR_IDS: ["c1"], const.CONF_LIST_IDS: ["l1"], const.CONF_ACCOUNT_SCAN: 5}
    result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["type"] == "create_entry"
    assert entry.options[const.CONF_CALENDAR_IDS] == ["c1"] and entry.options[const.CONF_LIST_IDS] == ["l1"]


async def test_the_form_as_it_opens_can_be_saved_while_something_has_gone(hass: HomeAssistant, account) -> None:
    await read_everything_then_lose_c2_and_l2(account)
    await account.async_refresh()
    account.entry.runtime_data = account
    result = await hass.config_entries.options.async_init(account.entry.entry_id)
    form = {const.CONF_ACCOUNT_NAME: "Alex", const.CONF_CALENDAR_IDS: boxes(result, const.CONF_CALENDAR_IDS)[1],
            const.CONF_LIST_IDS: boxes(result, const.CONF_LIST_IDS)[1], const.CONF_ACCOUNT_SCAN: 10}
    result = await hass.config_entries.options.async_configure(result["flow_id"], form)
    assert result["type"] == "create_entry" and account.entry.options[const.CONF_LIST_IDS] == ["l1", "l2"]


async def test_what_has_gone_is_still_named_after_a_restart(hass: HomeAssistant, account) -> None:
    await read_everything_then_lose_c2_and_l2(account)
    await account.async_flush()
    for _ in range(2):                                        # and after the next restart too
        graph = account.client
        graph.feeds = {"l1": [([], [], "L1c")]}
        restarted = AccountCoordinator(hass, account.entry)
        restarted.client = graph
        await restarted._async_setup()
        await restarted.async_refresh()
        assert issue_names(hass) == ["Family", "Tesco"]
        await restarted.async_flush()
    # the account not loaded at all: the form still names them
    with patch("custom_components.family_board.config_flow.GraphClient", return_value=account.client):
        result = await hass.config_entries.options.async_init(account.entry.entry_id)
    assert boxes(result, const.CONF_CALENDAR_IDS)[0]["c2"] == "Family (gone)"
    assert boxes(result, const.CONF_LIST_IDS)[0]["l2"] == "Tesco (gone)"


async def test_something_gone_before_names_were_kept_is_called_by_its_entity_id(hass: HomeAssistant, account) -> None:
    entities = er.async_get(hass)
    entities.async_get_or_create("todo", const.DOMAIN, f"{account.entry.entry_id}_l2", suggested_object_id="alex_packing")
    entities.async_get_or_create("calendar", const.DOMAIN, f"{account.entry.entry_id}_c2", suggested_object_id="alex_clubs")
    del account.client.lists[1]
    account.client.feeds = {"l1": [([], [], "L1")]}
    await account.async_refresh()
    assert issue_names(hass) == ["calendar.alex_clubs", "todo.alex_packing"]
    account.entry.runtime_data = account
    result = await hass.config_entries.options.async_init(account.entry.entry_id)
    assert boxes(result, const.CONF_LIST_IDS)[0]["l2"] == "todo.alex_packing (gone)"
    assert boxes(result, const.CONF_CALENDAR_IDS)[0]["c2"] == "calendar.alex_clubs (gone)"
    assert GraphTodoList(account, "l2").name == "Alex List"                           # not renamed after its own id


# ---- what a change made here sends to To Do ---------------------------------------------------------------------------


async def test_a_tick_sends_only_the_status_and_an_edit_only_what_changed(hass: HomeAssistant, account) -> None:
    graph = account.client
    graph.calendars_list.append({"id": "c2", "name": "Family"})
    bins = {**task("t1", "Bins"), "dueDateTime": {"dateTime": "2026-11-14T23:00:00.0000000", "timeZone": "UTC"},
            "body": {"content": "Blue bin", "contentType": "text"}}
    graph.feeds = {"l1": [([bins], [], "L1")], "l2": [([], [], "L2")]}
    await account.async_refresh()
    entity = GraphTodoList(account, "l1")
    graph.update_task = AsyncMock()
    account.async_refresh_list = AsyncMock()
    shown = entity.todo_items[0]
    assert shown.due == date(2026, 11, 15)                     # set on a phone in Norway, for the 15th

    async def sent(**change: Any) -> dict[str, Any]:
        # as Home Assistant's todo.update_item does: the whole item as shown, with the change laid over it
        await entity.async_update_todo_item(TodoItem(**{**asdict(shown), **change}))
        return graph.update_task.await_args.args[2]

    assert await sent(status=TodoItemStatus.COMPLETED) == {"status": "completed"}
    assert await sent(summary="Bins out") == {"status": "notStarted", "title": "Bins out"}
    assert await sent(due=date(2026, 11, 20)) == {
        "status": "notStarted", "dueDateTime": {"dateTime": "2026-11-20T00:00:00", "timeZone": "UTC"}}
    assert await sent(due=None) == {"status": "notStarted", "dueDateTime": None}
    assert await sent(description="Green bin") == {"status": "notStarted", "body": {"content": "Green bin", "contentType": "text"}}
    assert await sent(description=None) == {"status": "notStarted", "body": {"content": "", "contentType": "text"}}
