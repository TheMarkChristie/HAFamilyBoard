"""One coordinator for the whole board: it reads the household's calendars and to-do lists through Home Assistant's own
calendar.get_events and todo.get_items actions, so any provider works (Microsoft 365, Google, CalDAV, a local calendar),
and keeps the chores ledger that the scoreboards are built from.

Reading is forgiving. Each calendar is held on its own, so one that cannot be read (its account still starting, a
provider down) keeps what it showed last and the board is marked stale; an entity the settings name that does not exist
is a setting to fix, raised as a repair issue, not a read failure. After a restart the board comes up at once with the
board it last showed (marked stale), until its calendars and lists answer."""
from __future__ import annotations

import logging
import re
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from homeassistant.config_entries import ConfigEntry, ConfigEntryState
from homeassistant.const import ATTR_RESTORED, STATE_UNAVAILABLE
from homeassistant.core import CoreState, Event, EventStateChangedData, HomeAssistant, State, callback
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.helpers.storage import Store
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util, slugify

from .const import (
    BIRTHDAY_DAYS,
    CONF_BIRTHDAY,
    CONF_BIRTHDAY_CALENDARS,
    CONF_BOARD_DAYS,
    CONF_CALENDARS,
    CONF_CHORES,
    CONF_COLOUR,
    CONF_COUNT_VANISHED,
    CONF_DAYS_AHEAD,
    CONF_DEFAULT_POINTS,
    CONF_EVENTS_CALENDARS,
    CONF_EVENTS_TAGS,
    CONF_HOME_A_NAME,
    CONF_HOME_A_TZ,
    CONF_HOME_B_NAME,
    CONF_HOME_B_TZ,
    CONF_HOUSEHOLD,
    CONF_HOUSEHOLD_CALENDARS,
    CONF_KIND,
    CONF_LISTS,
    CONF_NAME,
    CONF_ROLE,
    CONF_SCAN_MINUTES,
    CONF_SHORT_NAME,
    CONF_TRIP_DAYS,
    CONF_TRIP_PATTERN,
    CONF_TRIPS_CALENDARS,
    DEFAULT_BOARD_DAYS,
    DEFAULT_DAYS_AHEAD,
    DEFAULT_HOME_A,
    DEFAULT_HOME_B,
    DEFAULT_POINTS,
    DEFAULT_SCAN_MINUTES,
    DEFAULT_TRIP_DAYS,
    DOMAIN,
    ENTRY_MICROSOFT,
    LEDGER_KEEP_DAYS,
    NAME,
    PALETTE,
    RESTORE_MINUTES,
    STORAGE_VERSION,
    SUBENTRY_BIRTHDAY,
    SUBENTRY_PERSON,
    TRIP_PATTERN_DEFAULT,
    UPCOMING_BIRTHDAYS,
)
from .issues import sync_issues
from .model import (
    Item,
    Occurrence,
    Person,
    assign_people,
    birthdays,
    chores_today,
    dedupe,
    events_board,
    ledger_completed,
    ledger_reopened,
    ledger_update,
    list_view,
    parse_events,
    parse_items,
    points_summary,
    prune_ledger,
    today_board,
    trip_occurrences,
    trips,
    upcoming,
)

_LOGGER = logging.getLogger(__name__)
CHORES_LIST = re.compile(r"\b(chores?|husarbeid|oppgaver)\b", re.I)   # a list named like this is somebody's chores, not a list

SLOW_EVERY = timedelta(minutes=60)   # the long look-aheads (trips, the Events board, birthdays) are re-read this often
RETRY_MINUTES = 2                    # after a read that failed outright; one that is only waiting is woken by the watcher
SAVE_DELAY = 60                      # seconds: the saved board and the open chores are written this long after a change
WINDOWS = ("main", "trips", "events", "birthdays")

OK, WAITING, ERROR, MISSING = "ok", "waiting", "error", "missing"


def _zone(name: str, fallback: str) -> ZoneInfo:
    try:
        return ZoneInfo(name or fallback)
    except Exception:  # noqa: BLE001  (an unknown zone name must not take the board down)
        return ZoneInfo(fallback)


def _worst(results: list[str]) -> str:
    """ERROR if any read failed outright, WAITING if any could not be made yet, else OK."""
    return ERROR if ERROR in results else WAITING if WAITING in results else OK


def issue_prefix(entry_id: str) -> str:
    return f"board_{entry_id}_"


class FamilyBoardCoordinator(DataUpdateCoordinator[dict[str, Any]]):
    """Keeps the board current."""

    def __init__(self, hass: HomeAssistant, entry: ConfigEntry) -> None:
        super().__init__(hass, _LOGGER, config_entry=entry, name=f"{DOMAIN} {entry.title}",
                         update_interval=timedelta(minutes=int(entry.options.get(CONF_SCAN_MINUTES, DEFAULT_SCAN_MINUTES))),
                         always_update=False)
        self.entry = entry
        self._store: Store[dict[str, Any]] = Store(hass, STORAGE_VERSION, f"{DOMAIN}.{entry.entry_id}")
        self.ledger: list[dict[str, Any]] = []
        self._open: dict[str, dict[str, list[Any]]] = {}       # chores list -> its open items at the last read (uid -> [summary, description])
        self._saved_board: dict[str, Any] | None = None        # the last board read in full, kept in the store
        self._board_at: str | None = None
        self._restored: dict[str, Any] | None = None           # that board as loaded at start, shown until a full read
        self._started = dt_util.utcnow()
        self._last_good: datetime | None = None
        self._cache: dict[str, dict[str, list[Occurrence]]] = {w: {} for w in WINDOWS}    # window -> calendar -> its events
        self._read_at: dict[str, dict[str, datetime]] = {w: {} for w in WINDOWS}
        self._items_cache: dict[str, list[Item]] = {}
        self._tagged: dict[str, list[Occurrence]] = {}        # account entry -> its tagged events
        self._tagged_at: dict[str, datetime] = {}
        self._missing: dict[str, dict[str, str]] = {}         # part of the board -> entity -> where the settings name it
        self._waiting: set[str] = set()                       # what this read is waiting for, so the board is stale
        self._waiting_said: set[str] = set()                  # and what of that the log has been told
        self._pattern: tuple[str, re.Pattern[str] | None] | None = None
        self._main: list[Occurrence] = []
        self._unwatch: callable | None = None
        self._watching: list[str] = []

    # ---- settings ---------------------------------------------------------------------------------------------------

    def _setting(self, key: str, default: Any) -> Any:
        if key in self.entry.options:
            return self.entry.options[key]
        return self.entry.data.get(key, default)

    def _list(self, key: str) -> list[str]:
        value = self._setting(key, [])
        if isinstance(value, str):
            return [value] if value else []
        return [str(v) for v in value or []]

    @property
    def household(self) -> str:
        return str(self._setting(CONF_HOUSEHOLD, "") or self.entry.title or "Family")

    @property
    def homes(self) -> list[dict[str, str]]:
        return [{"name": str(self._setting(CONF_HOME_A_NAME, DEFAULT_HOME_A[0])), "tz": str(self._setting(CONF_HOME_A_TZ, DEFAULT_HOME_A[1]))},
                {"name": str(self._setting(CONF_HOME_B_NAME, DEFAULT_HOME_B[0])), "tz": str(self._setting(CONF_HOME_B_TZ, DEFAULT_HOME_B[1]))}]

    @property
    def people(self) -> list[Person]:
        """The person subentries, in the order they were added, with a colour each. A person is keyed by their
        subentry, so renaming them keeps their sensors, devices and points."""
        out: list[Person] = []
        for index, sub in enumerate(s for s in self.entry.subentries.values() if s.subentry_type == SUBENTRY_PERSON):
            data = sub.data
            raw_birthday = data.get(CONF_BIRTHDAY)
            try:
                birthday = date.fromisoformat(str(raw_birthday)) if raw_birthday else None
            except ValueError:
                birthday = None
            name = str(data.get(CONF_NAME) or sub.title)
            out.append(Person(id=sub.subentry_id, slug=slugify(name), name=name, short=str(data.get(CONF_SHORT_NAME) or ""),
                              colour=str(data.get(CONF_COLOUR) or PALETTE[index % len(PALETTE)]),
                              role=str(data.get(CONF_ROLE) or "adult"), calendars=list(data.get(CONF_CALENDARS) or []),
                              chores=data.get(CONF_CHORES) or None, birthday=birthday, subentry=sub.subentry_id))
        return out

    @property
    def contacts(self) -> list[tuple[str, date]]:
        out = []
        for sub in self.entry.subentries.values():
            if sub.subentry_type != SUBENTRY_BIRTHDAY:
                continue
            try:
                out.append((str(sub.data.get(CONF_NAME) or sub.title), date.fromisoformat(str(sub.data.get(CONF_BIRTHDAY)))))
            except (TypeError, ValueError):
                continue
        return out

    @property
    def watched(self) -> list[str]:
        """Every entity the board reads; a change on any of them is a reason to read again soon (an entity appearing
        counts, so the board notices an account's calendars and lists coming up after a restart)."""
        ids: list[str] = []
        for key in (CONF_HOUSEHOLD_CALENDARS, CONF_BIRTHDAY_CALENDARS, CONF_EVENTS_CALENDARS, CONF_TRIPS_CALENDARS):
            ids += self._list(key)
        for person in self.people:
            ids += person.calendars
            if person.chores:
                ids.append(person.chores)
        ids += self.list_entities
        return sorted(set(ids))

    @property
    def list_entities(self) -> list[str]:
        """The Lists board: the chosen to-do lists, else every Family Board list that is nobody's chores."""
        chosen = self._list(CONF_LISTS)
        if chosen:
            return chosen
        chores = {p.chores for p in self.people if p.chores}
        out: list[str] = []
        for state in self.hass.states.async_all("todo"):
            if state.attributes.get("integration") != NAME or state.entity_id in chores:
                continue
            if CHORES_LIST.search(str(state.attributes.get("list_name") or state.name or "")):
                continue
            out.append(state.entity_id)
        return sorted(out)

    def _where(self, people: list[Person]) -> dict[str, str]:
        """Where in the settings each entity is named, for a repair issue about one that does not exist."""
        where: dict[str, str] = {}
        for person in people:
            for calendar in person.calendars:
                where.setdefault(calendar, f"{person.name}'s calendars")
            if person.chores:
                where.setdefault(person.chores, f"{person.name}'s chores list")
        for key, label in ((CONF_HOUSEHOLD_CALENDARS, "Household calendars"), (CONF_TRIPS_CALENDARS, "Trip calendars"),
                           (CONF_EVENTS_CALENDARS, "Events board calendars"), (CONF_BIRTHDAY_CALENDARS, "Birthday calendars"),
                           (CONF_LISTS, "Lists board")):
            for entity_id in self._list(key):
                where.setdefault(entity_id, label)
        return where

    def _trip_regex(self) -> re.Pattern[str] | None:
        """The trip pattern, compiled once; one that is not a valid regular expression falls back to the built-in."""
        pattern = str(self._setting(CONF_TRIP_PATTERN, TRIP_PATTERN_DEFAULT) or "")
        if self._pattern is not None and self._pattern[0] == pattern:
            return self._pattern[1]
        compiled: re.Pattern[str] | None = None
        if pattern:
            try:
                compiled = re.compile(pattern, re.I)
            except re.error as err:
                _LOGGER.warning("%s: the trip pattern is not a valid regular expression (%s); using the built-in one", self.name, err)
                compiled = re.compile(TRIP_PATTERN_DEFAULT, re.I)
        self._pattern = (pattern, compiled)
        return compiled

    # ---- persistence and watching -------------------------------------------------------------------------------------

    async def async_load(self) -> None:
        data = await self._store.async_load()
        if not isinstance(data, dict):
            return
        if isinstance(data.get("ledger"), list):
            self.ledger = [e for e in data["ledger"] if isinstance(e, dict)]
        if isinstance(data.get("open"), dict):
            self._open = {str(k): v for k, v in data["open"].items() if isinstance(v, dict)}
        if isinstance(data.get("board"), dict):
            self._saved_board = self._restored = data["board"]
            self._board_at = str(data.get("board_at") or "") or None
        # 0.4.0: the ledger is keyed by each person's subentry, no longer by their name
        slugs = {p.slug: p.id for p in self.people if p.slug != p.id}
        moved = False
        for entry in self.ledger:
            if entry.get("person") in slugs:
                entry["person"] = slugs[entry["person"]]
                moved = True
        if moved:
            await self._store.async_save(self._payload())

    def _payload(self) -> dict[str, Any]:
        return {"ledger": self.ledger, "open": self._open, "board": self._saved_board, "board_at": self._board_at}

    async def async_flush(self) -> None:
        """Write the store now (an unload). A write still waiting would otherwise land after the reloaded board's own
        and put back an older ledger."""
        await self._store.async_save(self._payload())

    async def async_remove_store(self) -> None:
        await self._store.async_remove()

    @callback
    def _rearm(self) -> None:
        """Watch the current set of entities: at start, and again after a read in case a list has come or gone."""
        watched = self.watched
        if watched == self._watching:
            return
        if self._unwatch:
            self._unwatch()
            self._unwatch = None
        self._watching = watched
        if not watched:
            return

        @callback
        def _changed(_event: Event[EventStateChangedData]) -> None:
            self.hass.async_create_task(self.async_request_refresh())

        self._unwatch = async_track_state_change_event(self.hass, watched, _changed)

    @callback
    def async_watch(self) -> callable:
        """Refresh soon after any watched calendar or list changes state (a tick, a new event, a sync, an entity
        appearing). Armed before the first read, so a board set up while its accounts are starting hears them come."""
        self._rearm()

        def _stop() -> None:
            if self._unwatch:
                self._unwatch()
                self._unwatch = None
            self._watching = []

        return _stop

    # ---- reading ----------------------------------------------------------------------------------------------------

    def _gone(self, entity_id: str, state: State) -> bool:
        """Whether an unavailable entity will not come back by waiting: a calendar or list its Microsoft account no
        longer has; or one Home Assistant only remembers (restored), RESTORE_MINUTES after the start, although what
        provided it has loaded without it (a list unticked in its account, say). While that has not loaded (an account
        to be signed in again), it is still waited for."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            account = getattr(entry, "runtime_data", None)
            if entry.data.get(CONF_KIND) == ENTRY_MICROSOFT and hasattr(account, "has_gone") and account.has_gone(entity_id):
                return True
        if not state.attributes.get(ATTR_RESTORED) or dt_util.utcnow() - self._started < timedelta(minutes=RESTORE_MINUTES):
            return False
        known = er.async_get(self.hass).async_get(entity_id)
        if known is None or known.config_entry_id is None:
            return True
        provider = self.hass.config_entries.async_get_entry(known.config_entry_id)
        return provider is None or provider.state is ConfigEntryState.LOADED

    def _status(self, entity_id: str) -> str:
        """OK to read; WAITING when it is unavailable or not there yet but known (an account still starting); MISSING
        when Home Assistant is running and has never heard of it, or it has gone for good (a setting to fix)."""
        state = self.hass.states.get(entity_id)
        if state is not None:
            if state.state != STATE_UNAVAILABLE:
                return OK
            return MISSING if self._gone(entity_id, state) else WAITING
        if self.hass.state is not CoreState.running or er.async_get(self.hass).async_get(entity_id) is not None:
            return WAITING
        return MISSING

    async def _read(self, window: str, ids: list[str], start: datetime, end: datetime, tz: ZoneInfo, where: dict[str, str],
                    every: timedelta | None = None) -> str:
        """Read calendars into the window's cache, one entry per calendar, so one that cannot be read keeps what it
        showed last. With `every`, a calendar read within that time is not read again."""
        cache, read_at = self._cache[window], self._read_at[window]
        ids = sorted(set(ids))
        for gone in set(cache) - set(ids):
            cache.pop(gone, None)
            read_at.pop(gone, None)
        missing: dict[str, str] = {}
        wanted: list[str] = []
        result = OK
        now = dt_util.utcnow()
        for entity_id in ids:
            status = self._status(entity_id)
            if status == MISSING:
                missing[entity_id] = where.get(entity_id, "")
                cache.pop(entity_id, None)
                read_at.pop(entity_id, None)
            elif status == WAITING:
                result = WAITING
                self._waiting.add(entity_id)
            elif every is None or entity_id not in read_at or now - read_at[entity_id] >= every:
                wanted.append(entity_id)
        self._missing[window] = missing
        if not wanted:
            return result
        if not self.hass.services.has_service("calendar", "get_events"):
            self._waiting.update(wanted)
            return WAITING
        try:
            response = await self.hass.services.async_call(
                "calendar", "get_events", {"start_date_time": start, "end_date_time": end},
                target={"entity_id": wanted}, blocking=True, return_response=True) or {}
        except Exception as err:  # noqa: BLE001  (one failed read only makes the board stale)
            _LOGGER.warning("%s: could not read %s: %s", self.name, ", ".join(wanted), err)
            return ERROR
        for entity_id in wanted:
            if entity_id in response:
                cache[entity_id] = parse_events({entity_id: response[entity_id]}, tz)
                read_at[entity_id] = now
            else:
                result = WAITING                       # it went unavailable meanwhile: keep what it had
                self._waiting.add(entity_id)
        return result

    def _merged(self, window: str, people: list[Person] | None) -> list[Occurrence]:
        occs = [o for found in self._cache[window].values() for o in found]
        if window == "events":
            occs += [o for found in self._tagged.values() for o in found]
        if people is not None:
            assign_people(occs, people)
        return dedupe(occs)

    async def _items(self, entity_id: str, tz: ZoneInfo) -> tuple[str, list[Item] | None]:
        status = self._status(entity_id)
        if status != OK:
            if status == WAITING:
                self._waiting.add(entity_id)
            return status, None
        if not self.hass.services.has_service("todo", "get_items"):
            self._waiting.add(entity_id)
            return WAITING, None
        try:
            response = await self.hass.services.async_call(
                "todo", "get_items", {"status": ["needs_action", "completed"]},
                target={"entity_id": entity_id}, blocking=True, return_response=True) or {}
        except Exception as err:  # noqa: BLE001  (one failed read only makes the board stale)
            _LOGGER.warning("%s: could not read %s: %s", self.name, entity_id, err)
            return ERROR, None
        if entity_id not in response:
            self._waiting.add(entity_id)
            return WAITING, None
        return OK, parse_items(response.get(entity_id), tz)

    def _before(self, entity_id: str) -> list[Item] | None:
        """The list's open items at the last read (kept in the store), to compare this read with."""
        opened = self._open.get(entity_id)
        if opened is None:
            return None
        return [Item(uid=str(uid), summary=str(v[0] if v else ""), status="needs_action",
                     description=(v[1] if isinstance(v, list) and len(v) > 1 else None)) for uid, v in opened.items()]

    def _completions(self, entity_id: str) -> dict[str, str] | None:
        """For a Family Board To Do list: when each of its completed tasks was completed, from its account."""
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            account = getattr(entry, "runtime_data", None)
            if entry.data.get(CONF_KIND) != ENTRY_MICROSOFT or account is None or not hasattr(account, "completions_for"):
                continue
            found = account.completions_for(entity_id)
            if found is not None:
                return found
        return None

    async def _tagged_events(self, start: datetime, end: datetime, tags: list[str], tz: ZoneInfo) -> str:
        """Tagged events from every signed-in Microsoft account on this installation, each account once an hour; an
        account that is not loaded or not reading keeps what it gave last."""
        result = OK
        seen: set[str] = set()
        for entry in self.hass.config_entries.async_entries(DOMAIN):
            if entry.data.get(CONF_KIND) != ENTRY_MICROSOFT or entry.disabled_by:
                continue
            seen.add(entry.entry_id)
            account = getattr(entry, "runtime_data", None)
            if account is None or not hasattr(account, "async_tagged") or not account.last_update_success:
                result = _worst([result, WAITING])
                self._waiting.add(f"the tagged events of {entry.title}")
                continue
            at = self._tagged_at.get(entry.entry_id)
            if at is not None and dt_util.utcnow() - at < SLOW_EVERY:
                continue
            try:
                found, complete = await account.async_tagged(start, end, tags)
            except Exception as err:  # noqa: BLE001  (one account's failure only makes the board stale)
                _LOGGER.warning("%s: tagged events of %s not read: %s", self.name, entry.title, err)
                result = _worst([result, ERROR])
                continue
            occs: list[Occurrence] = []
            for ev in found:
                s, e = ev["start"], ev["end"]
                if not isinstance(s, datetime):
                    s = datetime.combine(s, datetime.min.time(), tzinfo=tz)
                    e = datetime.combine(e, datetime.min.time(), tzinfo=tz)
                occs.append(Occurrence(summary=ev["summary"], start=s, end=e, all_day=bool(ev.get("all_day")), calendar=ev["calendar"],
                                       location=ev.get("location"), description=ev.get("description")))
            self._tagged[entry.entry_id] = occs
            if complete:
                self._tagged_at[entry.entry_id] = dt_util.utcnow()
            else:
                result = _worst([result, WAITING])
                self._waiting.add(f"the tagged events of {entry.title}")
        for gone in set(self._tagged) - seen:
            self._tagged.pop(gone, None)
            self._tagged_at.pop(gone, None)
        return result

    @callback
    def _say_waiting(self) -> None:
        """Tell the log which calendars and lists keep the board stale: each once, again only if it stops and starts."""
        if self.hass.state is not CoreState.running:
            return                                   # while Home Assistant starts, everything is on its way
        if new := self._waiting - self._waiting_said:
            _LOGGER.info("%s: the board is stale until these can be read: %s", self.name, ", ".join(sorted(new)))
        self._waiting_said = set(self._waiting)

    @callback
    def _sync_issues(self) -> None:
        if self.hass.state is not CoreState.running:
            return                                   # before the start, a missing entity may only be late
        prefix = issue_prefix(self.entry.entry_id)
        wanted: dict[str, tuple[str, dict[str, str]]] = {}
        for part in self._missing.values():
            for entity_id, where in part.items():
                wanted[f"{prefix}{slugify(entity_id)}"] = ("missing_entity", {"entity": entity_id, "where": where or "the settings"})
        sync_issues(self.hass, prefix, wanted)

    async def _async_update_data(self) -> dict[str, Any]:
        tz: ZoneInfo = dt_util.get_default_time_zone()  # type: ignore[assignment]
        now = dt_util.now()
        today = now.date()
        people = self.people
        homes = self.homes
        tz_a, tz_b = _zone(homes[0]["tz"], DEFAULT_HOME_A[1]), _zone(homes[1]["tz"], DEFAULT_HOME_B[1])
        days_ahead = int(self._setting(CONF_DAYS_AHEAD, DEFAULT_DAYS_AHEAD))
        board_days = int(self._setting(CONF_BOARD_DAYS, DEFAULT_BOARD_DAYS))
        trip_days = int(self._setting(CONF_TRIP_DAYS, DEFAULT_TRIP_DAYS))
        default_points = int(self._setting(CONF_DEFAULT_POINTS, DEFAULT_POINTS))
        count_vanished = bool(self._setting(CONF_COUNT_VANISHED, False))
        regex = self._trip_regex()
        where = self._where(people)
        results: list[str] = []
        self._waiting = set()

        person_calendars = sorted({c for p in people for c in p.calendars})
        household_calendars = self._list(CONF_HOUSEHOLD_CALENDARS)
        day_start = datetime.combine(today - timedelta(days=1), datetime.min.time(), tzinfo=tz)

        # the week: everyone's calendars and the household's, yesterday to the days ahead
        results.append(await self._read("main", person_calendars + household_calendars, day_start,
                                        day_start + timedelta(days=days_ahead + 2), tz, where))
        self._main = self._merged("main", people)

        # the long looks ahead, each calendar once an hour: trips on every calendar, the Events board, the birthdays
        trip_ids = self._list(CONF_TRIPS_CALENDARS) + (person_calendars + household_calendars if regex else [])
        results.append(await self._read("trips", trip_ids, day_start, day_start + timedelta(days=trip_days + 1), tz, where, SLOW_EVERY))
        results.append(await self._read("events", self._list(CONF_EVENTS_CALENDARS), day_start,
                                        day_start + timedelta(days=board_days + 1), tz, where, SLOW_EVERY))
        # and anything on a tracked Outlook calendar wearing one of the board's tags (Concert, Sports, ...)
        tags = [str(t) for t in self._list(CONF_EVENTS_TAGS)]
        if tags:
            results.append(await self._tagged_events(day_start, day_start + timedelta(days=board_days + 1), tags, tz))
        else:
            self._tagged, self._tagged_at = {}, {}
        results.append(await self._read("birthdays", self._list(CONF_BIRTHDAY_CALENDARS), day_start,
                                        day_start + timedelta(days=BIRTHDAY_DAYS + 1), tz, where, SLOW_EVERY))

        # chores: each person's list, and the ledger of what was ticked
        chores: dict[str, dict[str, Any]] = {}
        added: list[dict[str, Any]] = []
        dropped: list[dict[str, Any]] = []
        missing_chores: dict[str, str] = {}
        open_changed = False
        for person in people:
            if not person.chores:
                continue
            status, items = await self._items(person.chores, tz)
            if status == MISSING:
                missing_chores[person.chores] = where.get(person.chores, "")
                continue
            if status != OK:
                results.append(status)
                items = self._items_cache.get(person.chores)
                if items is None:
                    continue
            else:
                self._items_cache[person.chores] = items
                completions = self._completions(person.chores)
                if completions is not None:          # a Family Board list: every tick, on the day it was made
                    added += ledger_completed(self.ledger, person.id, items, completions, tz, default_points)
                    dropped += ledger_reopened(self.ledger, person.id, items, today)
                added += ledger_update(self.ledger, person.id, self._before(person.chores), items, now, default_points,
                                       count_vanished, count_done=completions is None)
                opened = {i.uid: [i.summary, i.description] for i in items if not i.done}
                if self._open.get(person.chores) != opened:
                    self._open[person.chores] = opened
                    open_changed = True
            view = chores_today(items, today, default_points)
            view.update({"person": person.id, "todo_entity": person.chores})
            chores[person.id] = view
        self._missing["chores"] = missing_chores
        for gone in set(self._open) - {p.chores for p in people if p.chores}:
            self._open.pop(gone, None)
            open_changed = True
        ledger = self.ledger
        if dropped:
            drop = {id(e) for e in dropped}
            ledger = [e for e in ledger if id(e) not in drop]
        ledger = prune_ledger(ledger + added, today, LEDGER_KEEP_DAYS)
        ledger_changed = bool(added or dropped) or len(ledger) != len(self.ledger)
        self.ledger = ledger
        for person in people:
            score = points_summary(self.ledger, person.id, today)
            chores.setdefault(person.id, {"person": person.id, "todo_entity": None, "open": [], "later": [], "done": [],
                                          "open_count": 0, "open_points": 0}).update(score)

        # the Lists board: shopping, packing and to-do lists, open items first
        lists_view: list[dict[str, Any]] = []
        missing_lists: dict[str, str] = {}
        for entity_id in self.list_entities:
            status, items = await self._items(entity_id, tz)
            if status == MISSING:
                missing_lists[entity_id] = where.get(entity_id, "Lists board")
                continue
            if status != OK:
                results.append(status)
                items = self._items_cache.get(entity_id)
                if items is None:
                    continue
            else:
                self._items_cache[entity_id] = items
            state = self.hass.states.get(entity_id)
            name = str((state.attributes.get("list_name") if state else None) or (state.name if state else None) or entity_id)
            lists_view.append(list_view(entity_id, name, items))
        self._missing["lists"] = missing_lists
        self._sync_issues()
        self._say_waiting()

        result = _worst(results)
        failed = result != OK
        if not failed:
            self._last_good = now
        last_good = None
        if failed:
            last_good = self._last_good.isoformat() if self._last_good else self._board_at
        trip_calendars = set(self._list(CONF_TRIPS_CALENDARS))
        data: dict[str, Any] = {
            "meta": {"household": self.household, "homes": homes, "tz": str(tz), "today": today.isoformat(),
                     "stale": failed, "last_good": last_good, "people": [p.summary() for p in people],
                     "contacts": len(self.contacts)},
            "today": today_board(self._main, people, today, tz),
            "week": upcoming(self._main, today, days_ahead, tz),
            "birthdays": birthdays(people, self.contacts, self._merged("birthdays", None), today, tz, UPCOMING_BIRTHDAYS),
            "events": events_board(self._merged("events", people), today, board_days, tz),
            "trips": trips(trip_occurrences(self._merged("trips", people), self._main), trip_calendars, regex, now, tz, tz_a, tz_b,
                           trip_days),
            "chores": chores,
            "lists": lists_view,
        }

        save_later = open_changed
        if not failed:
            self._restored = None
            if data != self._saved_board:
                self._saved_board, self._board_at = data, now.isoformat()
                save_later = True
        elif self._restored is not None:
            # nothing read in full yet since the start: show the board as it was, for a few minutes at most
            if dt_util.utcnow() - self._started < timedelta(minutes=RESTORE_MINUTES):
                data = {**self._restored, "meta": {**(self._restored.get("meta") or {}), "stale": True, "last_good": self._board_at}}
            else:
                self._restored = None
        if ledger_changed:
            await self._store.async_save(self._payload())
        elif save_later:
            self._store.async_delay_save(self._payload, SAVE_DELAY)

        scan = int(self._setting(CONF_SCAN_MINUTES, DEFAULT_SCAN_MINUTES))
        self.update_interval = timedelta(minutes=RETRY_MINUTES if result == ERROR else scan)
        self._rearm()
        return data
