"""One coordinator per signed-in Microsoft account: keeps the tracked calendars' coming events and the tracked To Do
lists' items current, renews the tokens and stores them back on the entry, and asks for a fresh sign-in when Microsoft
will no longer refresh them.

One calendar or list that cannot be read keeps what it showed last; one that is no longer in the account (deleted, or
no longer shared) is left out and named in a repair issue. Only the account itself failing (its list of calendars or
lists, the sign-in, or every calendar and list at once) fails the read. To Do lists are read through Graph's delta
query: in full every few hours, and only what changed in between (the changes are kept in a store, so a restart does
not read every list again)."""
from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.components.calendar import CalendarEvent
from homeassistant.components.todo import TodoItem, TodoItemStatus
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.util import dt as dt_util

from .const import (
    ACCOUNT_DAYS_AHEAD,
    CONF_ACCOUNT,
    CONF_ACCOUNT_NAME,
    CONF_ACCOUNT_SCAN,
    CONF_CALENDAR_IDS,
    CONF_CLIENT_ID,
    CONF_LIST_IDS,
    CONF_TENANT,
    CONF_TOKENS,
    DEFAULT_ACCOUNT_SCAN,
    DEFAULT_CLIENT_ID,
    DEFAULT_TENANT,
    DOMAIN,
    FULL_SYNC_HOURS,
    STORAGE_VERSION,
)
from .graph import GraphAuthError, GraphClient, GraphError, Tokens, parse_event, parse_task, slim_task
from .issues import sync_issues

_LOGGER = logging.getLogger(__name__)
LIVE_CACHE_SECONDS = 120     # a calendar panel asking for the same window twice in two minutes gets the same answer
SAVE_DELAY = 30              # seconds: the lists' store is written this long after a change, so changes come together
EXPIRED_LINK = (400, 404, 410)   # what Graph answers for a delta link it no longer knows


def to_calendar_event(ev: dict[str, Any]) -> CalendarEvent:
    return CalendarEvent(start=ev["start"], end=ev["end"], summary=ev["summary"], description=ev.get("description"),
                         location=ev.get("location"), uid=ev.get("uid") or None)


def to_todo_item(task: dict[str, Any]) -> TodoItem:
    return TodoItem(summary=task["summary"], uid=task["uid"],
                    status=TodoItemStatus.COMPLETED if task["status"] == "completed" else TodoItemStatus.NEEDS_ACTION,
                    due=task.get("due"), description=task.get("description"))


def _instant(value: date | datetime) -> datetime:
    return value if isinstance(value, datetime) else dt_util.start_of_local_day(value)


def store_key(entry_id: str) -> str:
    return f"{DOMAIN}.account.{entry_id}"


def issue_prefix(entry_id: str) -> str:
    return f"account_{entry_id}_"


def _names_in(stored: Any) -> dict[str, dict[str, str]]:
    """The names an account's store holds: what each calendar and list was last called."""
    saved = stored.get("names") if isinstance(stored, dict) else None
    saved = saved if isinstance(saved, dict) else {}
    return {kind: {str(k): str(v) for k, v in saved[kind].items()} if isinstance(saved.get(kind), dict) else {}
            for kind in ("calendars", "lists")}


async def async_stored_names(hass: HomeAssistant, entry_id: str) -> dict[str, dict[str, str]]:
    """The same, for an account that is not loaded."""
    return _names_in(await Store(hass, STORAGE_VERSION, store_key(entry_id)).async_load())


def known_as(hass: HomeAssistant, entry_id: str, names: dict[str, dict[str, str]], kind: str, resource_id: str) -> str:
    """What to call a calendar or list that has gone ("calendar" or "list"): the name it last had, else, for one gone
    before names were kept, the id of the entity made for it (Home Assistant keeps the id it first gave)."""
    if name := names.get(f"{kind}s", {}).get(resource_id):
        return name
    platform, plain = ("calendar", "Calendar") if kind == "calendar" else ("todo", "List")
    return er.async_get(hass).async_get_entity_id(platform, DOMAIN, f"{entry_id}_{resource_id}") or plain


class AccountCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """The account's calendars and lists, read on a schedule."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {entry.title}",
                         update_interval=timedelta(minutes=int(entry.options.get(CONF_ACCOUNT_SCAN, DEFAULT_ACCOUNT_SCAN))),
                         always_update=False)
        self.entry = entry
        self.client = GraphClient(async_get_clientsession(hass), str(entry.data.get(CONF_CLIENT_ID) or DEFAULT_CLIENT_ID),
                                  Tokens.from_dict(entry.data.get(CONF_TOKENS) or {}), str(entry.data.get(CONF_TENANT) or DEFAULT_TENANT),
                                  on_tokens=self._store_tokens)
        self._live: dict[tuple[str, str, str], tuple[float, list[dict[str, Any]]]] = {}
        self.options_seen = dict(entry.options)
        self.entity_ids: dict[str, str] = {}        # calendar id -> the calendar entity made for it, filled by calendar.py
        self.list_entity_ids: dict[str, str] = {}   # list id -> the to-do entity made for it, filled by todo.py
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, store_key(entry.entry_id))
        self._lists: dict[str, dict[str, Any]] = {}             # list id -> {link, synced, tasks: {id: slim task}}
        self.names = _names_in(None)                            # what each was last called, so one that goes can be named
        self._held: dict[str, tuple[datetime, datetime]] = {}   # calendar id -> the window its held events cover
        self._failing: set[str] = set()
        self._lists_lock = asyncio.Lock()

    @property
    def account(self) -> dict[str, Any]:
        return dict(self.entry.data.get(CONF_ACCOUNT) or {})

    @property
    def account_name(self) -> str:
        return str(self.entry.options.get(CONF_ACCOUNT_NAME) or self.entry.data.get(CONF_ACCOUNT_NAME) or self.entry.title)

    @property
    def calendar_ids(self) -> list[str]:
        return [str(c) for c in self.entry.options.get(CONF_CALENDAR_IDS) or []]

    @property
    def list_ids(self) -> list[str]:
        return [str(c) for c in self.entry.options.get(CONF_LIST_IDS) or []]

    def _store_tokens(self, tokens: Tokens) -> None:
        """Microsoft rotates refresh tokens: whatever came back is what works next time, so it goes on the entry at once."""
        self.hass.config_entries.async_update_entry(self.entry, data={**self.entry.data, CONF_TOKENS: tokens.to_dict()})

    # ---- the lists' store ---------------------------------------------------------------------------------------------

    async def _async_setup(self) -> None:
        stored = await self._store.async_load()
        lists = stored.get("lists") if isinstance(stored, dict) else None
        if isinstance(lists, dict):
            self._lists = {str(k): v for k, v in lists.items() if isinstance(v, dict) and isinstance(v.get("tasks"), dict)}
        self.names = _names_in(stored)

    def _stored(self) -> dict[str, Any]:
        tracked = {"calendars": self.calendar_ids, "lists": self.list_ids}
        return {"lists": {k: v for k, v in self._lists.items() if k in self.list_ids},
                "names": {kind: {k: v for k, v in self.names[kind].items() if k in ids} for kind, ids in tracked.items()}}

    def _remember(self, kind: str, resource_id: str, name: Any) -> None:
        if name and self.names[kind].get(resource_id) != str(name):
            self.names[kind][resource_id] = str(name)
            self._store.async_delay_save(self._stored, SAVE_DELAY)

    async def async_flush(self) -> None:
        """Write the lists' store now (an unload), rather than when the delayed write comes round."""
        await self._store.async_save(self._stored())

    # ---- reading ------------------------------------------------------------------------------------------------------

    def _note(self, what: str, err: Exception | None) -> None:
        """Log a calendar or list that stopped answering once, and once more when it answers again."""
        if err is None:
            if what in self._failing:
                self._failing.discard(what)
                _LOGGER.info("%s: %s is read again", self.name, what)
        elif what not in self._failing:
            self._failing.add(what)
            _LOGGER.warning("%s: %s not read (%s); keeping what it showed last", self.name, what, err)

    def _issue(self, kind: str, resource_id: str) -> tuple[str, tuple[str, dict[str, str]]]:
        digest = hashlib.sha1(resource_id.encode()).hexdigest()[:12]
        name = known_as(self.hass, self.entry.entry_id, self.names, kind, resource_id)
        return (f"{issue_prefix(self.entry.entry_id)}{kind}_{digest}",
                (f"missing_{kind}", {"name": name, "account": self.account_name}))

    async def _async_update_data(self) -> dict[str, Any]:
        tz: ZoneInfo = dt_util.get_default_time_zone()  # type: ignore[assignment]
        now = dt_util.now()
        # whole days, so the window (and with it the data) only moves at midnight
        start = dt_util.start_of_local_day(now.date() - timedelta(days=1))
        end = dt_util.start_of_local_day(now.date() + timedelta(days=ACCOUNT_DAYS_AHEAD + 1))
        previous = self.data or {}
        data: dict[str, Any] = {"calendars": {}, "lists": {}}
        issues: dict[str, tuple[str, dict[str, str]]] = {}
        tracked = failed = 0
        try:
            if self.calendar_ids:
                names = {c["id"]: c for c in await self.client.calendars() if c.get("id")}
                for cal_id in self.calendar_ids:
                    before = previous.get("calendars", {}).get(cal_id)
                    meta = names.get(cal_id) or {}
                    self._remember("calendars", cal_id, meta.get("name"))
                    name = str(meta.get("name") or self.names["calendars"].get(cal_id) or (before or {}).get("name") or "Calendar")
                    if cal_id not in names:            # deleted, or no longer shared: a setting to change, not a failure
                        key, issue = self._issue("calendar", cal_id)
                        issues[key] = issue
                        data["calendars"][cal_id] = {"name": name, "default": False, "events": [], "missing": True}
                        self._held.pop(cal_id, None)
                        continue
                    tracked += 1
                    try:
                        raws = await self.client.calendar_view(cal_id, start, end, str(tz))
                    except GraphAuthError:
                        raise
                    except GraphError as err:
                        failed += 1
                        self._note(f"calendar {name}", err)
                        if before is not None:
                            data["calendars"][cal_id] = before
                        continue
                    self._note(f"calendar {name}", None)
                    events = [to_calendar_event(ev) for ev in (parse_event(r, tz) for r in raws) if ev]
                    events.sort(key=lambda e: _instant(e.start))
                    data["calendars"][cal_id] = {"name": name, "default": bool(meta.get("isDefaultCalendar")), "events": events}
                    self._held[cal_id] = (start, end)
            if self.list_ids:
                lists = {lst["id"]: lst for lst in await self.client.todo_lists() if lst.get("id")}
                async with self._lists_lock:
                    for list_id in self.list_ids:
                        before = previous.get("lists", {}).get(list_id)
                        found = (lists.get(list_id) or {}).get("displayName")
                        self._remember("lists", list_id, found)
                        name = str(found or self.names["lists"].get(list_id) or (before or {}).get("name") or "List")
                        if list_id not in lists:
                            key, issue = self._issue("list", list_id)
                            issues[key] = issue
                            data["lists"][list_id] = {"name": name, "items": [], "completed": {}, "missing": True}
                            self._lists.pop(list_id, None)
                            continue
                        tracked += 1
                        try:
                            data["lists"][list_id] = await self._read_list(list_id, name, tz, now)
                        except GraphAuthError:
                            raise
                        except GraphError as err:
                            failed += 1
                            self._note(f"list {name}", err)
                            if before is not None:
                                data["lists"][list_id] = before
                            continue
                        self._note(f"list {name}", None)
        except GraphAuthError as err:
            raise ConfigEntryAuthFailed(f"{self.entry.title}: sign in again ({err})") from err
        except GraphError as err:
            raise UpdateFailed(f"{self.entry.title}: {err}") from err
        sync_issues(self.hass, issue_prefix(self.entry.entry_id), issues)
        if tracked and failed == tracked:
            raise UpdateFailed(f"{self.entry.title}: none of its calendars or lists could be read")
        return data

    async def _read_list(self, list_id: str, name: str, tz: ZoneInfo, now: datetime) -> dict[str, Any]:
        """A To Do list's items. Only what changed since the last read is asked for, except when there is no link to
        ask from, the link has expired, or the last full read is FULL_SYNC_HOURS old. A list the delta query will not
        answer for is read in full the old way."""
        state = self._lists.get(list_id) or {}
        link = state.get("link")
        age = time.time() - float(state.get("synced") or 0)
        full = not link or age >= FULL_SYNC_HOURS * 3600
        plain = bool(state.get("plain")) and age < FULL_SYNC_HOURS * 3600   # no changes feed: asked again after a while
        if plain:
            changed, removed, new_link = await self.client.tasks(list_id), [], None
            full = True
        else:
            try:
                changed, removed, new_link = await self.client.tasks_delta(list_id, None if full else link)
            except GraphAuthError:
                raise
            except GraphError as err:
                if err.status not in EXPIRED_LINK and err.status != 501:
                    raise
                if full:                                # no changes feed for this list: everything, as before 0.4
                    _LOGGER.debug("%s: list %s gives no changes feed (%s); reading it in full", self.name, name, err)
                    changed, removed, new_link, plain = await self.client.tasks(list_id), [], None, True
                else:
                    _LOGGER.debug("%s: the changes link of list %s has expired (%s); reading it in full", self.name, name, err)
                    changed, removed, new_link = await self.client.tasks_delta(list_id, None)
                full = True
        tasks: dict[str, dict[str, Any]] = {} if full else dict(state.get("tasks") or {})
        for raw in changed:
            if not raw.get("id"):
                continue
            task_id = str(raw["id"])
            tasks[task_id] = {**tasks.get(task_id, {}), **slim_task(raw)}
        for task_id in removed:
            tasks.pop(task_id, None)
        kept: dict[str, dict[str, Any]] = {}
        parsed: list[dict[str, Any]] = []
        for task_id, task in tasks.items():
            item = parse_task(task, tz, now)
            if item is None:                            # completed too long ago: dropped from the store as well
                continue
            kept[task_id] = task
            parsed.append(item)
        if plain and state.get("plain"):
            synced = float(state.get("synced") or 0)       # a plain read again: the changes feed is tried at the old time
        else:
            synced = time.time() if full else float(state.get("synced") or 0)
        self._lists[list_id] = {"link": None if plain else new_link, "synced": synced, "tasks": kept, "plain": plain}
        if full or changed or removed or new_link != link:
            self._store.async_delay_save(self._stored, SAVE_DELAY)
        return {"name": name, "items": [to_todo_item(t) for t in parsed],
                "completed": {t["uid"]: t["completed"] for t in parsed if t.get("completed")}}

    async def async_refresh_list(self, list_id: str) -> None:
        """After a change made here: read just that list's changes (one request) and pass them on, rather than reading
        the whole account again."""
        if self.data is None or list_id not in self.list_ids or self.data.get("lists", {}).get(list_id, {}).get("missing"):
            await self.async_request_refresh()
            return
        tz: ZoneInfo = dt_util.get_default_time_zone()  # type: ignore[assignment]
        name = str((self.data.get("lists", {}).get(list_id) or {}).get("name") or "List")
        try:
            async with self._lists_lock:
                fresh = await self._read_list(list_id, name, tz, dt_util.now())
        except GraphAuthError:
            self.entry.async_start_reauth(self.hass)
            return
        except GraphError as err:
            _LOGGER.debug("%s: list %s not read after a change (%s); reading the account", self.name, name, err)
            await self.async_request_refresh()
            return
        if self.data is not None:
            self.async_set_updated_data({**self.data, "lists": {**self.data.get("lists", {}), list_id: fresh}})

    def has_gone(self, entity_id: str) -> bool:
        """For the board: whether this entity is a calendar or list of this account that is no longer in it."""
        for kind, made in (("calendars", self.entity_ids), ("lists", self.list_entity_ids)):
            for resource_id, made_id in made.items():
                if made_id == entity_id:
                    return bool(((self.data or {}).get(kind, {}).get(resource_id) or {}).get("missing"))
        return False

    def completions_for(self, entity_id: str) -> dict[str, str] | None:
        """For the board's points: when each completed task of the list behind this to-do entity was completed (task id
        -> ISO time), or None when the entity is not one of this account's lists."""
        list_id = next((lid for lid, eid in self.list_entity_ids.items() if eid == entity_id), None)
        if list_id is None or self.data is None:
            return None
        found = self.data.get("lists", {}).get(list_id)
        return None if found is None else dict(found.get("completed") or {})

    async def async_raw_events(self, cal_id: str, start: datetime, end: datetime) -> list[dict[str, Any]]:
        """A calendar's events for any window, straight from Graph and parsed (categories included), with a short
        memory for repeated asks. A sign-in that has expired asks this account (not whoever called) to sign in again."""
        key = (cal_id, start.isoformat(), end.isoformat())
        hit = self._live.get(key)
        if hit and time.monotonic() - hit[0] < LIVE_CACHE_SECONDS:
            return hit[1]
        tz: ZoneInfo = dt_util.get_default_time_zone()  # type: ignore[assignment]
        try:
            raws = await self.client.calendar_view(cal_id, start, end, str(tz))
        except GraphAuthError as err:
            self.entry.async_start_reauth(self.hass)
            raise HomeAssistantError(f"{self.entry.title}: sign in again ({err})") from err
        except GraphError as err:
            raise HomeAssistantError(f"{self.entry.title}: {err}") from err
        events = [ev for ev in (parse_event(r, tz) for r in raws) if ev]
        if len(self._live) > 64:
            cutoff = time.monotonic() - LIVE_CACHE_SECONDS
            self._live = {k: v for k, v in self._live.items() if v[0] >= cutoff}
            if len(self._live) > 64:
                self._live.clear()
        self._live[key] = (time.monotonic(), events)
        return events

    async def async_events(self, cal_id: str, start: datetime, end: datetime) -> list[CalendarEvent]:
        """The same, in the shape the calendar entity hands to Home Assistant. A window inside the one the last read
        covered (the board's week is) is answered from that read, without asking Graph again."""
        held = self._held.get(cal_id)
        cal = (self.data or {}).get("calendars", {}).get(cal_id)
        if held is not None and cal is not None and held[0] <= start and end <= held[1]:
            return [ev for ev in cal.get("events") or [] if _instant(ev.end) > start and _instant(ev.start) < end]
        return [to_calendar_event(ev) for ev in await self.async_raw_events(cal_id, start, end)]

    async def async_tagged(self, start: datetime, end: datetime, tags: list[str]) -> tuple[list[dict[str, Any]], bool]:
        """Every event on this account's tracked calendars carrying one of the Events board's tags, each marked with
        the calendar entity it belongs to, and whether every calendar answered."""
        out: list[dict[str, Any]] = []
        complete = True
        wanted = {t.strip().casefold() for t in tags if t.strip()}
        if not wanted:
            return out, complete
        for cal_id in self.calendar_ids:
            entity_id = self.entity_ids.get(cal_id)
            if not entity_id or (self.data or {}).get("calendars", {}).get(cal_id, {}).get("missing"):
                continue
            try:
                events = await self.async_raw_events(cal_id, start, end)
            except HomeAssistantError as err:
                _LOGGER.warning("%s: tagged events of %s not read: %s", self.name, entity_id, err)
                complete = False
                continue
            for ev in events:
                if any(str(c).strip().casefold() in wanted for c in ev.get("categories") or []):
                    out.append({**ev, "calendar": entity_id})
        return out, complete
