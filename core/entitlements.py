"""Is a module switched on for a company - the Django mirror of Flask's ``_is_module_enabled``
(``blueprints/entity/routes/modules.py``), copied from minty-payment-request-api.

EVERY UNKNOWN ANSWERS NO: no catalogue row, or no map row for the company, is "off". The map
row's ``is_enabled`` is the projection of the module's subscription that the subscription API
writes; the catalogue's ``is_active`` says a module is offered, never who may use it.
"""

from __future__ import annotations

from datetime import UTC, datetime

from minty_db.models import EntityFunction, EntityFunctionMap, EntityModuleSubscription
from minty_shared.trials import ModuleRow, trial_ended, trial_lapsed

#: :func:`module_state` answers.
ON = "on"
OFF = "module_off"
TRIAL_ENDED = "trial_ended"


def _module_rows(entity_id) -> list[ModuleRow]:
    return [
        ModuleRow(*values)
        for values in EntityModuleSubscription.objects.filter(entity_id=entity_id).values_list(
            "function_code", "phase", "trial_end", "first_billed_at", "payer_user_id"
        )
    ]


def module_state(entity_id: str, function_code: str, now: datetime | None = None) -> str:
    """``ON``, or why not: ``TRIAL_ENDED`` (expired by subscription-api's hourly pass, or past
    ``trial_end`` and certain to be - ``minty_shared.trials``; the cut lands at ``trial_end``, not
    mid-session at the pass, known gap 2026-12-02) or ``OFF`` (anything else: never subscribed,
    cancelled, switched off)."""
    now = now or datetime.now(UTC)
    rows = _module_rows(entity_id) if entity_id else []
    if is_module_enabled(entity_id, function_code) and not trial_lapsed(rows, function_code, now):
        return ON
    return TRIAL_ENDED if trial_ended(rows, function_code, now) else OFF


def is_module_enabled(entity_id: str, function_code: str) -> bool:
    if not entity_id or not function_code:
        return False
    catalog = EntityFunction.objects.filter(function_code=function_code).only("id").first()
    if catalog is None:
        return False
    mapping = (
        EntityFunctionMap.objects.filter(entity_id=entity_id, entity_function_id=catalog.id)
        .only("is_enabled")
        .first()
    )
    return bool(mapping is not None and mapping.is_enabled)
