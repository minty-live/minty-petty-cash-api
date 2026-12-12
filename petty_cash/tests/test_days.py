"""``petty_cash.days`` - the reporting day is the ENTITY's (the user, 2026-12-12): its own timezone,
else its country's, else Hong Kong."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from minty_db.models import CountryInfo, Entity
from minty_shared.time import today_in

from petty_cash.days import entity_zone, local, today
from petty_cash.tests.conftest import make_currency

pytestmark = pytest.mark.django_db


@pytest.fixture
def singapore():
    # entities.country_code is a foreign key (Postgres holds it; SQLite does not)
    CountryInfo.objects.create(country_code="SG", alpha3_code="SGP", country_name_en="Singapore",
                               currency_id=make_currency("SGD").id, is_active=True, display_order=2)


def test_the_entitys_own_zone_decides_today(shop):
    # UTC+14 and UTC-11 are never on the same day as each other - so one of them differs from Hong Kong
    Entity.objects.filter(id=shop.entity.id).update(timezone="Pacific/Kiritimati")
    assert today(shop.entity.id) == today_in("Pacific/Kiritimati")
    Entity.objects.filter(id=shop.entity.id).update(timezone="Pacific/Pago_Pago")
    assert today(shop.entity.id) == today_in("Pacific/Pago_Pago")


def test_without_a_zone_the_country_decides_then_hong_kong(shop, singapore):
    Entity.objects.filter(id=shop.entity.id).update(timezone=None, country_code="SG")
    assert str(entity_zone(shop.entity.id)) == "Asia/Singapore"
    Entity.objects.filter(id=shop.entity.id).update(timezone=None, country_code=None)
    assert str(entity_zone(shop.entity.id)) == "Asia/Hong_Kong"


def test_an_unknown_stored_zone_falls_back_to_the_country(shop, singapore, caplog):
    Entity.objects.filter(id=shop.entity.id).update(timezone="Mars/Olympus", country_code="SG")
    assert str(entity_zone(shop.entity.id)) == "Asia/Singapore"
    assert "unknown timezone" in caplog.text


def test_a_stored_moment_reads_on_the_entitys_clock(shop):
    Entity.objects.filter(id=shop.entity.id).update(timezone="Asia/Singapore")
    moment = datetime(2026, 12, 12, 16, 30, tzinfo=UTC)
    assert local(moment, entity_zone(shop.entity.id)).strftime("%Y-%m-%d %H:%M") == "2026-12-13 00:30"
    assert local(None, entity_zone(shop.entity.id)) is None
