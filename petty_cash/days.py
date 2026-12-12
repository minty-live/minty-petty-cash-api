"""The reporting day - the ENTITY's own (the user, 2026-12-12; Hong Kong's for every entity before,
Flask's ``models.db.tz``), whatever the server's zone: ``entities.timezone``, else its country's
(``minty_shared.time.COUNTRY_TIMEZONES``), else Hong Kong."""

from __future__ import annotations

import logging
import re
from datetime import date, datetime
from zoneinfo import ZoneInfo

from minty_db.models import Entity
from minty_shared.time import country_timezone, in_zone, is_known_zone, today_in, zone_named

logger = logging.getLogger(__name__)

_ISO_DATE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def entity_zone(entity_id) -> ZoneInfo:
    """The entity's zone: its own ``timezone``, else its country's, else Hong Kong. A stored name
    the zone database does not know is logged (a data problem) and its country's used instead."""
    row = Entity.objects.filter(id=entity_id).values("timezone", "country_code").first() or {}
    name = (row.get("timezone") or "").strip()
    if name and not is_known_zone(name):
        logger.warning("entity %s has an unknown timezone %r; using its country's", entity_id, name)
        name = ""
    return zone_named(name or country_timezone(row.get("country_code")))


def today(entity_id) -> date:
    """Today on the entity's calendar: what "today", "the future" and "opens on" mean for it."""
    return today_in(entity_zone(entity_id))


def parse_day(raw) -> date | None:
    """A ``YYYY-MM-DD`` string as a date, or None for anything else (Flask's ``_day``)."""
    if not isinstance(raw, str) or not _ISO_DATE.match(raw):
        return None
    try:
        return date.fromisoformat(raw)
    except ValueError:
        return None


def iso(value: date | None) -> str | None:
    return value.isoformat() if value is not None else None


def local(moment: datetime | None, zone: ZoneInfo) -> datetime | None:
    """A stored moment on ``zone``'s clock - the entity's (``entity_zone``, looked up once by the
    caller); a naive one is UTC. Flask's ``report_page._hk``, which was always Hong Kong's."""
    if moment is None:
        return None
    return in_zone(moment, zone)
