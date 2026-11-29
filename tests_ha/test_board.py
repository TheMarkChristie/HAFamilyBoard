"""The board in a real Home Assistant: coming up while its calendars are still starting, standing in with the board it
saved, missing entities as repair issues, points from completion times across a restart, the trip pattern checked in
Configure, and the 0.4.0 migration that keys people by their subentry."""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any

from freezegun.api import FrozenDateTimeFactory
from pytest_homeassistant_custom_component.common import MockConfigEntry, async_fire_time_changed

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er, issue_registry as ir
from homeassistant.util import dt as dt_util

from custom_components.family_board import const
from custom_components.family_board.account import AccountCoordinator

PERSON = {"name": "Robin", "colour": "#51cf66", "role": "child", "calendars": ["calendar.robin"], "chores": "todo.robin_chores"}


def board_entry(hass: HomeAssistant, options: dict[str, Any] | None = None, people: list[dict[str, Any]] | None = None,
                minor_version: int = 2) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=const.DOMAIN, title="Household", data={const.CONF_KIND: const.ENTRY_BOARD}, version=1, minor_version=minor_version,
        options={const.CONF_HOUSEHOLD: "Household", const.CONF_TRIP_PATTERN: const.TRIP_PATTERN_DEFAULT, **(options or {})},
        subentries_data=[{"data": p, "subentry_type": const.SUBENTRY_PERSON, "title": p["name"], "unique_id": p["name"].lower()}
                         for p in (people or [])])
    entry.add_to_hass(hass)
    return entry


def today_at(hour: int, minute: int = 0) -> str:
    return dt_util.now().replace(hour=hour, minute=minute, second=0, microsecond=0).isoformat()


async def setup(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()


async def test_the_board_comes_up_while_its_calendars_are_still_starting(hass: HomeAssistant, provider, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to("2026-10-19 08:00:00+02:00")
    # Alex's calendar is known (its account has set it up before) but not there yet: the account is still starting
    er.async_get(hass).async_get_or_create("calendar", "other", "alex-cal", suggested_object_id="alex")
    entry = board_entry(hass, {const.CONF_HOUSEHOLD_CALENDARS: ["calendar.alex"]})
    await setup(hass, entry)
    assert entry.state is ConfigEntryState.LOADED
    today = hass.states.get("sensor.family_board_today")
    assert today is not None and today.attributes["stale"] is True and today.attributes["last_good"] is None
    assert "updated" not in today.attributes
    # the account comes up: the board hears the calendar arrive and reads it, without waiting for its next read
    provider.events["calendar.alex"] = [{"start": today_at(17), "end": today_at(18), "summary": "Band practice"}]
    hass.states.async_set("calendar.alex", "off")
    await hass.async_block_till_done()
    today = hass.states.get("sensor.family_board_today")
    assert today.state == "1" and today.attributes["stale"] is False and "last_good" not in today.attributes
    assert [e["summary"] for e in today.attributes["everyone"]] == ["Band practice"]


async def test_after_a_restart_the_saved_board_stands_in_until_its_calendars_answer(hass: HomeAssistant, provider, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to("2026-10-19 08:00:00+02:00")
    provider.events["calendar.alex"] = [{"start": today_at(17), "end": today_at(18), "summary": "Band practice"}]
    er.async_get(hass).async_get_or_create("calendar", "other", "alex-cal", suggested_object_id="alex")   # its account's
    hass.states.async_set("calendar.alex", "off")
    entry = board_entry(hass, {const.CONF_HOUSEHOLD_CALENDARS: ["calendar.alex"]})
    await setup(hass, entry)
    assert hass.states.get("sensor.family_board_today").state == "1"
    freezer.tick(timedelta(seconds=61))
    async_fire_time_changed(hass)                      # the saved board is written
    await hass.async_block_till_done()
    assert await hass.config_entries.async_unload(entry.entry_id)
    # "restart": the calendar's account is not up yet
    hass.states.async_remove("calendar.alex")
    freezer.tick(timedelta(minutes=5))
    await setup(hass, entry)
    today = hass.states.get("sensor.family_board_today")
    assert today.state == "1" and today.attributes["stale"] is True                    # yesterday's view, not nothing
    assert today.attributes["last_good"].startswith("2026-10-19T08:00")
    assert [e["summary"] for e in today.attributes["everyone"]] == ["Band practice"]


async def test_an_entity_that_does_not_exist_is_a_repair_issue_not_a_stale_board(hass: HomeAssistant, provider) -> None:
    entry = board_entry(hass, {const.CONF_HOUSEHOLD_CALENDARS: ["calendar.gone"]})
    await setup(hass, entry)
    today = hass.states.get("sensor.family_board_today")
    assert today.attributes["stale"] is False
    issue = ir.async_get(hass).async_get_issue(const.DOMAIN, f"board_{entry.entry_id}_calendar_gone")
    assert issue is not None and issue.translation_key == "missing_entity"
    assert issue.translation_placeholders == {"entity": "calendar.gone", "where": "Household calendars"}
    # put right (the calendar exists after all): the issue goes on the next read
    provider.events["calendar.gone"] = []
    hass.states.async_set("calendar.gone", "off")
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(const.DOMAIN, f"board_{entry.entry_id}_calendar_gone") is None


async def test_a_read_that_fails_keeps_what_the_calendar_showed_and_marks_the_board_stale(hass: HomeAssistant, provider, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to("2026-10-19 08:00:00+02:00")
    for cal in ("calendar.alex", "calendar.alba"):
        hass.states.async_set(cal, "off")
    provider.events = {"calendar.alex": [{"start": today_at(17), "end": today_at(18), "summary": "Band practice"}],
                       "calendar.alba": [{"start": today_at(19), "end": today_at(20), "summary": "Choir"}]}
    entry = board_entry(hass, {const.CONF_HOUSEHOLD_CALENDARS: ["calendar.alex", "calendar.alba"]})
    await setup(hass, entry)
    assert hass.states.get("sensor.family_board_today").state == "2"
    # Alba's calendar goes unavailable: Alex's is still read, Alba's keeps what it showed
    hass.states.async_set("calendar.alba", "unavailable")
    await hass.async_block_till_done()
    today = hass.states.get("sensor.family_board_today")
    assert today.state == "2" and today.attributes["stale"] is True and today.attributes["last_good"].startswith("2026-10-19T08:00")


async def test_points_come_from_completion_times_so_a_tick_before_a_restart_still_counts(hass: HomeAssistant, provider, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to("2026-10-19 07:32:00+02:00")      # HA restarted at 07:32; Robin ticked the bins at 07:30
    hass.states.async_set("todo.robin_chores", "1", {"integration": const.NAME})
    hass.states.async_set("calendar.robin", "off")
    provider.events["calendar.robin"] = []
    provider.items["todo.robin_chores"] = [{"uid": "t1", "summary": "Take the bins out (2 pts)", "status": "completed"},
                                             {"uid": "t2", "summary": "Hoover", "status": "needs_action"}]

    class Account:                                      # a signed-in Microsoft account, as far as the board asks
        last_update_success = True

        def completions_for(self, entity_id: str) -> dict[str, str] | None:
            return {"t1": "2026-10-19T07:30:00+02:00"} if entity_id == "todo.robin_chores" else None

        async def async_tagged(self, start, end, tags):
            return [], True

        async def async_flush(self):
            return None

    account = MockConfigEntry(domain=const.DOMAIN, title="Alex", data={const.CONF_KIND: const.ENTRY_MICROSOFT}, version=1, minor_version=2,
                              state=ConfigEntryState.LOADED)
    account.add_to_hass(hass)
    account.runtime_data = Account()
    entry = board_entry(hass, people=[PERSON])
    await setup(hass, entry)
    points = hass.states.get("sensor.family_board_points_robin")
    assert points is not None and points.state == "2"
    chores = hass.states.get("sensor.family_board_chores_robin")
    assert chores.state == "1" and [c["title"] for c in chores.attributes["done_today"]] == ["Take the bins out"]
    # ticked off again by a parent: it no longer counts
    provider.items["todo.robin_chores"][0]["status"] = "needs_action"
    Account.completions_for = lambda self, entity_id: {}
    hass.states.async_set("todo.robin_chores", "2", {"integration": const.NAME})
    await hass.async_block_till_done()
    assert hass.states.get("sensor.family_board_points_robin").state == "0"


async def test_an_accounts_sign_in_failure_only_makes_the_board_stale(hass: HomeAssistant, provider) -> None:
    from homeassistant.exceptions import ConfigEntryAuthFailed

    class Account:
        last_update_success = True

        def completions_for(self, entity_id: str):
            return None

        async def async_tagged(self, start, end, tags):
            raise ConfigEntryAuthFailed("sign in again")

        async def async_flush(self):
            return None

    account = MockConfigEntry(domain=const.DOMAIN, title="Alba", data={const.CONF_KIND: const.ENTRY_MICROSOFT}, version=1, minor_version=2,
                              state=ConfigEntryState.LOADED)
    account.add_to_hass(hass)
    account.runtime_data = Account()
    entry = board_entry(hass, {const.CONF_EVENTS_TAGS: ["Concert"]})
    await setup(hass, entry)
    events = hass.states.get("sensor.family_board_events")
    assert events.state == "0" and events.attributes["stale"] is True
    assert not any(flow["context"].get("source") == "reauth" and flow["context"].get("entry_id") == entry.entry_id
                   for flow in hass.config_entries.flow.async_progress())


async def test_configure_refuses_a_trip_pattern_that_is_not_a_regular_expression(hass: HomeAssistant, provider) -> None:
    entry = board_entry(hass)
    await setup(hass, entry)
    result = await hass.config_entries.options.async_init(entry.entry_id)
    form = {**{k: v for k, v in entry.options.items()}, const.CONF_HOME_A_NAME: "Scotland", const.CONF_HOME_A_TZ: "Europe/London",
            const.CONF_HOME_B_NAME: "Norway", const.CONF_HOME_B_TZ: "Europe/Oslo", const.CONF_DAYS_AHEAD: 7, const.CONF_BOARD_DAYS: 365,
            const.CONF_TRIP_DAYS: 180, const.CONF_SCAN_MINUTES: 10, const.CONF_DEFAULT_POINTS: 1, const.CONF_COUNT_VANISHED: False}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**form, const.CONF_TRIP_PATTERN: "(flight|ferry"})
    assert result["type"] == "form" and result["errors"] == {const.CONF_TRIP_PATTERN: "invalid_pattern"}
    result = await hass.config_entries.options.async_configure(result["flow_id"], {**form, const.CONF_TRIP_PATTERN: "flight|ferry|hurtigruten"})
    assert result["type"] == "create_entry"


async def test_the_040_migration_keeps_entity_ids_and_points_and_moves_the_old_trip_pattern(hass: HomeAssistant, provider, hass_storage, freezer: FrozenDateTimeFactory) -> None:
    freezer.move_to("2026-10-19 09:00:00+02:00")
    entry = board_entry(hass, {const.CONF_TRIP_PATTERN: const.TRIP_PATTERN_OLD_DEFAULTS[0]}, people=[PERSON], minor_version=1)
    sub_id = next(iter(entry.subentries))
    entities, devices = er.async_get(hass), dr.async_get(hass)
    for kind in ("chores", "points"):
        entities.async_get_or_create("sensor", const.DOMAIN, f"{entry.entry_id}_{kind}_robin", config_entry=entry,
                                     suggested_object_id=f"family_board_{kind}_robin")
    device = devices.async_get_or_create(config_entry_id=entry.entry_id, config_subentry_id=sub_id,
                                         identifiers={(const.DOMAIN, f"{entry.entry_id}:robin")}, name="Robin")
    hass_storage[f"{const.DOMAIN}.{entry.entry_id}"] = {"version": 1, "key": f"{const.DOMAIN}.{entry.entry_id}", "data": {"ledger": [
        {"person": "robin", "uid": "x", "title": "Bins", "points": 3, "at": "2026-10-19T08:00:00+02:00", "date": "2026-10-19"}]}}
    await setup(hass, entry)
    assert entry.minor_version == 2 and entry.options[const.CONF_TRIP_PATTERN] == const.TRIP_PATTERN_DEFAULT
    for kind in ("chores", "points"):
        assert entities.async_get_entity_id("sensor", const.DOMAIN, f"{entry.entry_id}_{kind}_{sub_id}") == f"sensor.family_board_{kind}_robin"
        assert entities.async_get_entity_id("sensor", const.DOMAIN, f"{entry.entry_id}_{kind}_robin") is None
    assert devices.async_get(device.id).identifiers == {(const.DOMAIN, f"{entry.entry_id}:{sub_id}")}
    assert hass.states.get("sensor.family_board_points_robin").state == "3"              # the points came across
    assert not [s for s in hass.states.async_entity_ids("sensor") if s.startswith("sensor.family_board_points_robin_")]


async def test_a_calendar_or_list_gone_from_its_account_is_a_repair_not_a_stale_board(hass: HomeAssistant, provider) -> None:
    account_entry = MockConfigEntry(
        domain=const.DOMAIN, title="Alex", version=1, minor_version=2, state=ConfigEntryState.LOADED,
        data={const.CONF_KIND: const.ENTRY_MICROSOFT, const.CONF_TOKENS: {}, const.CONF_ACCOUNT: {"id": "me"}},
        options={const.CONF_ACCOUNT_NAME: "Alex", const.CONF_CALENDAR_IDS: ["c2"], const.CONF_LIST_IDS: ["l8", "l9"]})
    account_entry.add_to_hass(hass)

    class Graph:                                          # none of the three is in the account any more
        async def calendars(self):
            return []

        async def todo_lists(self):
            return []

    account = AccountCoordinator(hass, account_entry)
    account.client = Graph()
    await account.async_refresh()
    account_entry.runtime_data = account
    # their entities, unavailable, as calendar.py and todo.py leave them
    account.entity_ids["c2"] = "calendar.alex_clubs"
    account.list_entity_ids.update({"l8": "todo.alex_chores", "l9": "todo.alex_packing"})
    for entity_id in ("calendar.alex_clubs", "todo.alex_chores", "todo.alex_packing"):
        hass.states.async_set(entity_id, "unavailable")
    person = {**PERSON, "calendars": [], "chores": "todo.alex_chores"}
    entry = board_entry(hass, {const.CONF_HOUSEHOLD_CALENDARS: ["calendar.alex_clubs"], const.CONF_LISTS: ["todo.alex_packing"]},
                        people=[person])
    await setup(hass, entry)
    today = hass.states.get("sensor.family_board_today")
    assert today.attributes["stale"] is False
    for entity_id, where in (("calendar.alex_clubs", "Household calendars"), ("todo.alex_chores", "Robin's chores list"),
                             ("todo.alex_packing", "Lists board")):
        issue = ir.async_get(hass).async_get_issue(const.DOMAIN, f"board_{entry.entry_id}_{entity_id.replace('.', '_')}")
        assert issue is not None and issue.translation_key == "missing_entity"
        assert issue.translation_placeholders == {"entity": entity_id, "where": where}


async def test_an_entity_only_remembered_is_missing_once_what_provided_it_has_loaded(hass: HomeAssistant, provider, freezer: FrozenDateTimeFactory, caplog) -> None:
    freezer.move_to("2026-10-19 08:00:00+02:00")
    caplog.set_level(logging.INFO, logger="custom_components.family_board.coordinator")
    loaded = MockConfigEntry(domain="other", state=ConfigEntryState.LOADED)
    retrying = MockConfigEntry(domain="another", state=ConfigEntryState.SETUP_RETRY)   # say, an account still to sign in
    entities = er.async_get(hass)
    for entry_, name in ((loaded, "unticked"), (retrying, "starting")):
        entry_.add_to_hass(hass)
        entities.async_get_or_create("calendar", entry_.domain, name, config_entry=entry_, suggested_object_id=name)
        hass.states.async_set(f"calendar.{name}", "unavailable", {"restored": True})   # as Home Assistant writes it
    entry = board_entry(hass, {const.CONF_HOUSEHOLD_CALENDARS: ["calendar.unticked", "calendar.starting"]})
    await setup(hass, entry)
    unticked = f"board_{entry.entry_id}_calendar_unticked"
    # just started: either may still be on its way
    assert hass.states.get("sensor.family_board_today").attributes["stale"] is True
    assert ir.async_get(hass).async_get_issue(const.DOMAIN, unticked) is None
    freezer.tick(timedelta(minutes=const.RESTORE_MINUTES + 1))
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()
    assert ir.async_get(hass).async_get_issue(const.DOMAIN, unticked).translation_placeholders["where"] == "Household calendars"
    assert ir.async_get(hass).async_get_issue(const.DOMAIN, f"board_{entry.entry_id}_calendar_starting") is None
    assert hass.states.get("sensor.family_board_today").attributes["stale"] is True       # that one is still waited for
    await entry.runtime_data.async_refresh()
    said = [r.getMessage() for r in caplog.records
            if r.name == "custom_components.family_board.coordinator" and "calendar.starting" in r.getMessage()]
    assert len(said) == 1                                                                 # the log says which, once
    # it answers: the board is read in full again, and what it saves is renewed
    provider.events["calendar.starting"] = [{"start": today_at(17), "end": today_at(18), "summary": "Band practice"}]
    hass.states.async_set("calendar.starting", "off")
    await hass.async_block_till_done()
    today = hass.states.get("sensor.family_board_today")
    assert today.attributes["stale"] is False and today.state == "1"
    assert entry.runtime_data._saved_board["today"]["count"] == 1
