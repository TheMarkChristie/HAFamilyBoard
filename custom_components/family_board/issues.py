"""Repair issues: a calendar, list or entity that Family Board's settings name and that no longer exists. Each part of
the integration owns the issues under its own prefix and keeps them matching what it found on its last read."""
from __future__ import annotations

from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import issue_registry as ir

from .const import DOMAIN


@callback
def sync_issues(hass: HomeAssistant, prefix: str, wanted: dict[str, tuple[str, dict[str, str]]]) -> None:
    """Make Family Board's issues whose id starts with `prefix` exactly `wanted` (issue id -> translation key and
    placeholders): the ones no longer wanted are removed, new or changed ones are raised."""
    registry = ir.async_get(hass)
    for domain, issue_id in list(registry.issues):
        if domain == DOMAIN and issue_id.startswith(prefix) and issue_id not in wanted:
            ir.async_delete_issue(hass, DOMAIN, issue_id)
    for issue_id, (key, placeholders) in wanted.items():
        current = registry.async_get_issue(DOMAIN, issue_id)
        if current is not None and current.translation_key == key and current.translation_placeholders == placeholders:
            continue
        ir.async_create_issue(hass, DOMAIN, issue_id, is_fixable=False, severity=ir.IssueSeverity.WARNING,
                              translation_key=key, translation_placeholders=placeholders)
