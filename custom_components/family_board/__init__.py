"""Family Board: the family's calendars, birthdays, events, trips and chores as sensors for the dashboards in both
houses, plus its own cards, and its own Microsoft sign-in so Outlook calendars and To Do lists become entities here
without any other integration."""
from __future__ import annotations

import hashlib
import logging
from pathlib import Path

from homeassistant.components import frontend
from homeassistant.components.http import StaticPathConfig
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.storage import Store
from homeassistant.helpers.typing import ConfigType
from homeassistant.loader import async_get_integration
from homeassistant.util import slugify

from .account import AccountCoordinator, issue_prefix as account_issue_prefix, store_key as account_store_key
from .card_resource import async_remove_card_resource, async_schedule_card_resource
from .const import (
    CARD_FILE,
    CONF_KIND,
    CONF_NAME,
    CONF_TRIP_PATTERN,
    DOMAIN,
    ENTRY_BOARD,
    ENTRY_MICROSOFT,
    KIND_CHORES,
    KIND_POINTS,
    STORAGE_VERSION,
    SUBENTRY_PERSON,
    TRIP_PATTERN_DEFAULT,
    TRIP_PATTERN_OLD_DEFAULTS,
    URL_BASE,
)
from .coordinator import FamilyBoardCoordinator, issue_prefix as board_issue_prefix
from .issues import sync_issues

_LOGGER = logging.getLogger(__name__)
BOARD_PLATFORMS = [Platform.SENSOR]
ACCOUNT_PLATFORMS = [Platform.CALENDAR, Platform.TODO]
_STATIC_REGISTERED = f"{DOMAIN}_static_registered"
_CARD_URL = f"{DOMAIN}_card_url"
_CARD_ON = f"{DOMAIN}_card_on"           # the card is in the frontend now: taken out with the last set-up, put back with the next


def _kind(entry: ConfigEntry) -> str:
    return str(entry.data.get(CONF_KIND) or ENTRY_BOARD)


def _card_hash() -> str:
    try:
        return hashlib.sha256((Path(__file__).parent / "www" / CARD_FILE).read_bytes()).hexdigest()[:10]
    except OSError:
        return "0"


async def _card_url(hass: HomeAssistant) -> str:
    """The cards' URL with a version and a hash of the file, so a changed file is never served from a browser cache."""
    if url := hass.data.get(_CARD_URL):
        return url
    integration = await async_get_integration(hass, DOMAIN)
    digest = await hass.async_add_executor_job(_card_hash)
    url = f"{URL_BASE}/{CARD_FILE}?v={integration.version}-{digest}"
    hass.data[_CARD_URL] = url
    return url


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Serve the cards and put them in front of every dashboard; once per run."""
    if not hass.data.get(_STATIC_REGISTERED):
        await hass.http.async_register_static_paths(
            [StaticPathConfig(URL_BASE, str(Path(__file__).parent / "www"), cache_headers=False)])
        hass.data[_STATIC_REGISTERED] = True
    await _async_add_card(hass)
    return True


async def _async_add_card(hass: HomeAssistant) -> None:
    """The card in front of every dashboard and in the dashboard resources, once."""
    if hass.data.get(_CARD_ON):
        return
    hass.data[_CARD_ON] = True
    url = await _card_url(hass)
    frontend.add_extra_js_url(hass, url)
    async_schedule_card_resource(hass, url)


def _device(devices: dr.DeviceRegistry, entry_id: str, identifier: tuple[str, str]) -> dr.DeviceEntry | None:
    """The entry's device with this identifier (Home Assistant 2026.10 looks devices up per config entry)."""
    by_identifier = getattr(devices, "async_get_device_by_identifier", None)
    if by_identifier is not None:
        return by_identifier(identifier, entry_id)
    return devices.async_get_device(identifiers={identifier})


@callback
def _key_people_by_subentry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """People's chores and points sensors and their devices were keyed by the person's name, so a rename made new ones
    and orphaned the old. They are keyed by the person's subentry now; the entity ids stay as they are."""
    entities = er.async_get(hass)
    devices = dr.async_get(hass)
    for sub in entry.subentries.values():
        if sub.subentry_type != SUBENTRY_PERSON:
            continue
        old, new = slugify(str(sub.data.get(CONF_NAME) or sub.title)), sub.subentry_id
        if not old or old == new:
            continue
        for kind in (KIND_CHORES, KIND_POINTS):
            entity_id = entities.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{kind}_{old}")
            if entity_id and not entities.async_get_entity_id("sensor", DOMAIN, f"{entry.entry_id}_{kind}_{new}"):
                entities.async_update_entity(entity_id, new_unique_id=f"{entry.entry_id}_{kind}_{new}")
        device = _device(devices, entry.entry_id, (DOMAIN, f"{entry.entry_id}:{old}"))
        if device and not _device(devices, entry.entry_id, (DOMAIN, f"{entry.entry_id}:{new}")):
            devices.async_update_device(device.id, new_identifiers={(DOMAIN, f"{entry.entry_id}:{new}")})


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """1.1 to 1.2 (0.4.0): a board still holding an earlier built-in trip pattern moves to the current one (the old one
    called "Football at 1800" a trip), and people are keyed by their subentry instead of their name."""
    if entry.version > 1:
        return False
    if entry.minor_version < 2:
        if _kind(entry) == ENTRY_BOARD:
            if entry.options.get(CONF_TRIP_PATTERN) in TRIP_PATTERN_OLD_DEFAULTS:
                hass.config_entries.async_update_entry(entry, options={**entry.options, CONF_TRIP_PATTERN: TRIP_PATTERN_DEFAULT})
            _key_people_by_subentry(hass, entry)
        hass.config_entries.async_update_entry(entry, minor_version=2)
        _LOGGER.debug("%s moved to 1.2", entry.title)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if hass.data.get(_CARD_ON) is False:          # removing the last set-up had taken the card away until a restart
        await _async_add_card(hass)
    if _kind(entry) == ENTRY_MICROSOFT:
        account = AccountCoordinator(hass, entry)
        await account.async_config_entry_first_refresh()
        entry.runtime_data = account
        await hass.config_entries.async_forward_entry_setups(entry, ACCOUNT_PLATFORMS)
        entry.async_on_unload(entry.add_update_listener(_async_account_changed))
        return True
    board = FamilyBoardCoordinator(hass, entry)
    await board.async_load()
    # watching first: a board set up while its accounts are still starting hears their calendars and lists arrive
    entry.async_on_unload(board.async_watch())
    await board.async_config_entry_first_refresh()
    entry.runtime_data = board
    await hass.config_entries.async_forward_entry_setups(entry, BOARD_PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_board_changed))
    return True


async def _async_board_changed(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Options or a person changed: reload so the sensors match."""
    await hass.config_entries.async_reload(entry.entry_id)


async def _async_account_changed(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload when the calendars or lists chosen change; a token refresh also updates the entry and must not."""
    account: AccountCoordinator = entry.runtime_data
    if dict(entry.options) != account.options_seen:
        await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    if _kind(entry) == ENTRY_MICROSOFT:
        unloaded = await hass.config_entries.async_unload_platforms(entry, ACCOUNT_PLATFORMS)
        account = getattr(entry, "runtime_data", None)
        if unloaded and account is not None:
            await account.async_flush()
        return unloaded
    unloaded = await hass.config_entries.async_unload_platforms(entry, BOARD_PLATFORMS)
    board = getattr(entry, "runtime_data", None)
    if unloaded and board is not None:
        await board.async_flush()
    return unloaded


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """A board removed drops its ledger and, with it, the cards' dashboard resource; an account removed drops its
    lists' store. Either takes its repair issues with it."""
    if _kind(entry) == ENTRY_MICROSOFT:
        await Store(hass, STORAGE_VERSION, account_store_key(entry.entry_id)).async_remove()
        sync_issues(hass, account_issue_prefix(entry.entry_id), {})
        return
    await FamilyBoardCoordinator(hass, entry).async_remove_store()
    sync_issues(hass, board_issue_prefix(entry.entry_id), {})
    if not any(_kind(e) == ENTRY_BOARD for e in hass.config_entries.async_entries(DOMAIN) if e.entry_id != entry.entry_id):
        frontend.remove_extra_js_url(hass, await _card_url(hass))
        await async_remove_card_resource(hass)
        hass.data[_CARD_ON] = False
