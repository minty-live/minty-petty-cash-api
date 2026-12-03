"""Reading a receipt with the model: ``POST /reports/expenses/extract`` (``petty_cash/routes/
expenses.py``) and ``petty_cash/services/receipt_reader.py``, on ``minty_shared.ai`` (2026-11-04:
the reader moved here from Flask's ``services/expense_ai.py``, whose receipt cases these are; the
engine's own cases are minty-shared-py's ``tests/test_ai.py``).

No network: the model client is a stand-in - a test that reached Google would test Google."""

from __future__ import annotations

import json
import re
import threading
from datetime import timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import connection, connections
from django.utils import timezone
from minty_db.enums import EntityRole
from minty_db.models import (
    AccountInfo,
    AiGrant,
    AiPolicy,
    AiRead,
    BillingPolicy,
    EntityBillingGroup,
    EntityModuleSubscription,
    PayerBillingGroup,
    UserEntity,
    UserStripeCustomer,
    XeroContactSync,
)
from minty_shared import ai, ai_prompt
from minty_shared.django import ai_allowance
from minty_shared.periods import period_containing, prorate

from petty_cash.services import receipt_reader
from petty_cash.tests.conftest import WEB, headers, make_entity, make_user, url
from petty_cash.tests.test_expenses import JPEG, PNG, lists  # noqa: F401 - the lists fixture

# Every test runs on the shop with its lists (test_expenses.lists): two suppliers, one account on,
# and the shop on its Petty Cash trial, so the trial's HKD allowance runs (the user, 2026-12-02).
pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("lists", "on_trial")]


def _paying(shop, *, anchor, paid_through, phase="active", first_billed=None):
    """The shop's trial converted: a payer with its anchor, the billing account's paid_through,
    the module active (subscription-api's rows)."""
    UserStripeCustomer.objects.create(user_id=shop.owner.id, stripe_customer_id=f"cus_{shop.owner.id.hex[:12]}",
                                      anchor_at=anchor)
    group = PayerBillingGroup.objects.create(payer_user_id=shop.owner.id, stripe_payment_method_id="pm_test",
                                             paid_through=paid_through)
    EntityBillingGroup.objects.create(entity_id=shop.entity.id, payer_user_id=shop.owner.id,
                                      billing_group_id=group.id, source="chosen")
    EntityModuleSubscription.objects.filter(entity_id=shop.entity.id).update(
        phase=phase, payer_user_id=shop.owner.id, first_billed_at=first_billed or anchor,
        app_access_until=None)


def _reply(**over) -> str:
    """A well-formed reply to the owner's simple prompt (2026-11-20), naming the shop's lists by
    the short ids sent (``lists``: con_01 = con-0001 ABC Supplies, con_02 = con-0002 Taxi Co,
    acc_01 = acc-0001 400 Advertising; acc-0002 410 Cleaning is switched off and never sent)."""
    body = {
        "supplier_contact_id": "con_01", "supplier_name": "ABC Supplies", "account_id": "acc_01",
        "amount": 120.0, "currency": "HKD", "date": "2026-08-28", "description": "Flyers",
    }
    body.update(over)
    return json.dumps(body)


class FakeUsage:
    prompt_token_count = 5000
    candidates_token_count = 300
    thoughts_token_count = 400
    cached_content_token_count = 0


class FakeResponse:
    """A ``generate_content`` reply: one candidate holding ``text``, ended by ``finish``."""

    def __init__(self, text=None, finish="STOP"):
        self.response_id = "response-1"
        self.usage_metadata = FakeUsage()
        self.prompt_feedback = None
        parts = [SimpleNamespace(text=text, thought=None)] if text is not None else []
        self.candidates = [SimpleNamespace(finish_reason=finish, content=SimpleNamespace(parts=parts))]


class FakeModel:
    """The Vertex AI client's ``models.generate_content``. ``by_model`` answers one model its own
    way (the failover); every other model gets ``answer``."""

    def __init__(self):
        self.answer = FakeResponse(_reply())
        self.by_model = {}
        self.requests = []
        self.models = self

    def generate_content(self, **request):
        self.requests.append(request)
        answer = self.by_model.get(request["model"], self.answer)
        if isinstance(answer, Exception):
            raise answer
        return answer


def _parts(request) -> list:
    """The request's parts in order: the company's lists, the receipt, the closing."""
    (content,) = request["contents"]
    return content.parts


@pytest.fixture
def model(monkeypatch, ai_policy) -> FakeModel:
    fake = FakeModel()
    monkeypatch.setattr(ai, "get_client", lambda timeout_s: fake)
    monkeypatch.setattr(ai.time, "sleep", lambda _s: None)
    return fake


def _policy(**changes):
    """Change the policy as an operator's UPDATE would."""
    AiPolicy.objects.filter(id=1).update(**changes)


#: One read with the stand-in model: 5,000 in + 300 out + 400 thinking.
READ_TOKENS = 5700
#: ...on gemini-3.8-flash: USD 0.00375 + 0.002625 = 0.006375, x 7.8455 = HKD 0.050015 (the user,
#: 2026-12-02: a grant is charged a read's cost in HKD).
READ_HKD = Decimal("0.050015")


def _extract(client, shop, user=None, *, receipt=PNG, name="slip.jpg", files=None):
    form = {}
    if files is not None:
        form["receipt"] = files
    elif receipt is not None:
        form["receipt"] = SimpleUploadedFile(name, receipt, content_type="image/jpeg")
    return client.post(url(shop.entity.id, "/reports/expenses/extract"), form,
                       headers=headers((user or shop.owner).id))


# --- the route ---------------------------------------------------------------------------------


def test_a_receipt_is_read_against_the_company_s_own_lists(client, shop, model):
    resp = _extract(client, shop)

    assert resp.status_code == 200, resp.content
    assert resp["Access-Control-Allow-Origin"] == WEB and resp["Cache-Control"] == "no-store"
    body = resp.json()
    assert body["reason"] is None
    # the first read gave the company its trial's grant (HKD 0.10 here) and used HKD 0.050015 of it
    first = AiRead.objects.get(entity_id=shop.entity.id, status="ok").created_at.isoformat()
    assert body["reader"] == {"enabled": True, "reads_used": None, "reads_limit": None, "reads_left": None,
                              "percent_left": 50, "hkd_left": "0.049985", "blocked": False, "resumes_at": None,
                              "rate_limited": False, "why": None,
                              "first_read_at": first}
    s = body["suggestions"]
    # no confidence is asked (owner, 2026-11-20): every value is filled and marked to check
    assert s["supplier"] == {"value": "ABC Supplies", "confidence": 0.0, "band": "medium",
                             "applied": True, "contact_id": "con-0001", "read_name": "ABC Supplies"}
    assert s["account"]["account_id"] == "acc-0001" and s["account"]["value"] == "400 Advertising"
    assert s["amount"]["value"] == "120.00" and s["description"]["value"] == "Flyers"
    assert s["document_date"]["value"] == "2026-08-28"
    assert (s["currency"], s["entity_currency"]) == ("HKD", "HKD")
    # the model read the upload's own photo (not the stored copy), as its model copy: a JPEG
    [request] = model.requests
    assert _parts(request)[1].inline_data.mime_type == "image/jpeg"


def test_the_read_is_labelled_for_cloud_billing(client, shop, model, monkeypatch):
    """Google's cost per company: env, feature, entity - nothing per receipt or person (2026-11-24)."""
    monkeypatch.setenv("APP_ENV", "development")
    assert _extract(client, shop).status_code == 200
    [request] = model.requests
    assert request["config"].labels == {"env": "development", "feature": "petty_cash",
                                        "entity_id": str(shop.entity.id).lower()}


def test_the_account_can_only_be_one_of_the_accounts_sent(client, shop, model):
    """The user, 2026-11-26: a code like 6000_01_09 came back in place of its short id and was
    dropped - the reply schema holds account_id to the short ids in the prefix."""
    _extract(client, shop)
    [request] = model.requests
    sent = [line.split(" | ")[0] for line in _parts(request)[0].text.splitlines()
            if line.startswith("acc_")]
    assert sent
    assert request["config"].response_json_schema["properties"]["account_id"]["enum"] == sent


def test_the_prefix_carries_only_what_a_line_can_use_in_a_stable_order(client, shop, model):
    _extract(client, shop)

    prefix = _parts(model.requests[0])[0].text
    assert prefix.startswith("## Entity\n")
    assert "Base currency: HKD" in prefix
    assert "acc_01 | 400 | Advertising" in prefix
    assert "Cleaning" not in prefix  # switched off for Petty Cash: never suggested
    # suppliers A to Z, so the cached prefix is byte-stable between reads
    assert prefix.index("con_01 | ABC Supplies") < prefix.index("con_02 | Taxi Co")
    # short ids only: the company's own ids never reach the model
    assert "acc-0001" not in prefix and "con-0001" not in prefix
    assert model.requests[0]["config"].system_instruction == ai_prompt.instruction("receipt")
    # the reply schema holds account_id to the short ids (2026-11-26); never the company's own ids
    assert "acc-0001" not in json.dumps(model.requests[0]["config"].response_json_schema)


#: A PNG just over 1 MB - ``ai_policy.max_file_mb`` is at least 1.
BIG_PNG = PNG + b"0" * (1024 * 1024)


@pytest.mark.parametrize("policy, receipt, reason", [
    ({"receipt_reader_on": False}, PNG, "disabled"),
    ({"max_file_mb": 1}, BIG_PNG, "file_too_large"),
], ids=["off", "too-large"])
def test_refusals_past_the_checks_are_a_silent_no_suggestion(client, shop, model, policy, receipt, reason):
    _policy(**policy)

    resp = _extract(client, shop, receipt=receipt)

    body = resp.json()
    assert resp.status_code == 200 and (body["suggestions"], body["reason"]) == (None, reason)
    assert model.requests == [] and not AiRead.objects.exists()  # refused before a read: none used


def test_the_answer_says_when_this_person_first_read(client, shop, model):
    """The user, 2026-11-26: the reading cat is large on a person's first day, small after - from
    their earliest answered read, any company."""
    _policy(max_file_mb=1)
    before = _extract(client, shop, receipt=BIG_PNG).json()
    assert before["reader"]["first_read_at"] is None  # refused before a read: never read yet
    _policy(max_file_mb=10)
    first = _extract(client, shop).json()["reader"]["first_read_at"]
    row = AiRead.objects.get(entity_id=shop.entity.id, user_id=shop.owner.id, status="ok")
    assert first == row.created_at.isoformat()
    assert _extract(client, shop).json()["reader"]["first_read_at"] == first  # the earliest stays


def test_a_failed_read_or_someone_else_s_is_not_this_person_s_first_read(client, shop, model):
    other = make_user("other-reader@test.com")
    AiRead.objects.create(entity_id=shop.entity.id, user_id=shop.owner.id, module="petty_cash",
                          status="failed")
    AiRead.objects.create(entity_id=shop.entity.id, user_id=other.id, module="payment_request",
                          status="ok")
    assert receipt_reader.reader_status(shop.entity.id, shop.owner.id)["first_read_at"] is None
    assert receipt_reader.reader_status(shop.entity.id, other.id)["first_read_at"] is not None


def test_too_large_names_the_limit_so_the_page_can_say_it(client, shop, model):
    """The user, 2026-11-26: "This file is too large (max 10 MB)." - the limit is ai_policy's."""
    _policy(max_file_mb=1)
    body = _extract(client, shop, receipt=BIG_PNG).json()
    assert (body["reason"], body["max_file_mb"]) == ("file_too_large", 1)


def test_a_company_with_nothing_to_choose_from_asks_no_question(client, shop, model):
    XeroContactSync.objects.filter(entity_id=shop.entity.id).delete()
    AccountInfo.objects.filter(entity_id=shop.entity.id).delete()

    resp = _extract(client, shop)

    body = resp.json()
    assert resp.status_code == 200 and (body["suggestions"], body["reason"]) == (None, "no_context")
    assert model.requests == [] and body["reader"]["percent_left"] == 100


def test_a_failure_of_the_model_is_a_silent_no_suggestion(client, shop, model):
    model.answer = TimeoutError("deadline exceeded")

    resp = _extract(client, shop)

    body = resp.json()
    assert resp.status_code == 200 and (body["suggestions"], body["reason"]) == (None, "timeout")
    assert body["reader"]["percent_left"] == 100  # a failed read uses none up


def test_one_log_line_with_numbers_and_never_the_values(client, shop, model, caplog):
    caplog.set_level("INFO", logger="minty-shared.ai")

    _extract(client, shop)

    [line] = [r.getMessage() for r in caplog.records if "receipt_ai: extract" in r.getMessage()]
    assert f"entity={shop.entity.id}" in line and "tokens_in=5000" in line and "status=ok" in line
    assert "model=gemini-3.8-flash attempts=gemini-3.8-flash:ok" in line
    # the ids are random: one holding "120" once failed CI (2026-11-11), so they go before the check
    bare = re.sub(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", "<id>", line)
    assert "ABC Supplies" not in bare and "120" not in bare and "Flyers" not in bare


@pytest.mark.parametrize("receipt, message", [
    (None, "Attach the receipt to read it."),
    (b"GIF89a-not-allowed", "Attach a PDF, JPEG, PNG or HEIC file."),
    (b"", "That file is empty. Attach the receipt again."),
    (b"%PDF" + b"0" * (10 * 1024 * 1024), "Attach a file of 10 MB or less."),
], ids=["missing", "gif", "empty", "too-big"])
def test_a_file_that_is_not_a_receipt_is_refused_here(client, shop, model, receipt, message):
    resp = _extract(client, shop, receipt=receipt)

    assert resp.status_code == 422 and resp.json() == {"error": message}
    assert model.requests == []


def test_two_files_are_refused_here(client, shop, model):
    files = [SimpleUploadedFile("a.jpg", JPEG), SimpleUploadedFile("b.jpg", JPEG)]

    resp = _extract(client, shop, files=files)

    assert resp.status_code == 422 and resp.json() == {"error": "Attach one receipt at a time."}
    assert model.requests == []


def test_who_may_ask_is_decided_here(client, shop, model):
    base = make_user("base@test.com")
    UserEntity.objects.create(user_id=base.id, entity_id=shop.entity.id, role=EntityRole.ENTITY_BASE, approved=True)
    stranger = make_user("stranger@test.com")

    refused = _extract(client, shop, user=base)
    assert refused.status_code == 403
    assert refused.json() == {"error": "You do not have permission to edit reports for this entity."}
    assert _extract(client, shop, user=stranger).status_code == 403  # the door: not a member
    no_token = client.post(url(shop.entity.id, "/reports/expenses/extract"),
                           {"receipt": SimpleUploadedFile("a.jpg", JPEG)})
    assert no_token.status_code == 401
    assert model.requests == []


# --- the reply is untrusted input --------------------------------------------------------------


def _read(client, shop, model, **reply):
    model.answer = FakeResponse(_reply(**reply))
    body = _extract(client, shop).json()
    return body["suggestions"], body["reason"]


def test_a_supplier_id_not_sent_is_dropped_and_the_rest_survives(client, shop, model):
    s, _ = _read(client, shop, model, supplier_contact_id="con-invented", supplier_name="Other Org Ltd")
    assert s["supplier"]["contact_id"] == "" and s["supplier"]["applied"] is False
    assert s["amount"]["applied"] is True


@pytest.mark.parametrize("account_id", ["acc_02", "acc-0001", "acc-0002"],
                         ids=["not-sent", "a-real-id-not-a-short-one", "switched-off"])
def test_an_account_id_not_sent_is_dropped(client, shop, model, account_id):
    s, _ = _read(client, shop, model, account_id=account_id)
    assert s["account"]["account_id"] == "" and s["account"]["applied"] is False


@pytest.mark.parametrize("answered", ["", "con-invented"], ids=["no-id", "an-id-not-sent"])
def test_the_same_name_in_the_list_is_that_supplier_however_it_is_typed(client, shop, model, answered):
    """The user, 2026-11-23: a supplier the list has is chosen, never offered as a new one - the
    name as printed compared as Minty compares names (case, spaces, punctuation ignored)."""
    s, _ = _read(client, shop, model, supplier_contact_id=answered, supplier_name="abc-SUPPLIES")
    assert (s["supplier"]["contact_id"], s["supplier"]["value"]) == ("con-0001", "ABC Supplies")
    assert s["supplier"]["applied"] is True
    assert "detected_name" not in s["supplier"] and "new_supplier_token" not in s["supplier"]


def test_the_name_as_printed_comes_with_the_chosen_supplier(client, shop, model):
    """The user, 2026-11-23: the page shows the receipt's name beside a "similar" pick ("滬江 -> Wu
    Kong") so a wrong one is easy to spot."""
    _policy(cycle_hkd=Decimal("1.00"))  # about twenty reads
    s, _ = _read(client, shop, model, supplier_name="  ABC   Supplies (Central) ")
    assert (s["supplier"]["contact_id"], s["supplier"]["read_name"]) == ("con-0001", "ABC Supplies (Central)")
    s, _ = _read(client, shop, model, supplier_contact_id="", supplier_name="Caspita")
    assert s["supplier"]["read_name"] == "Caspita"
    s, _ = _read(client, shop, model, supplier_name=" ")
    assert "read_name" not in s["supplier"]


def test_an_unmatched_supplier_name_is_offered_capped(client, shop, model):
    _policy(cycle_hkd=Decimal("1.00"))  # about twenty reads
    s, _ = _read(client, shop, model, supplier_contact_id="", supplier_name="Caspita Restaurant")
    assert (s["supplier"]["applied"], s["supplier"]["detected_name"]) == (False, "Caspita Restaurant")
    s, _ = _read(client, shop, model, supplier_contact_id="", supplier_name="z" * 400)
    assert len(s["supplier"]["detected_name"]) == 100
    s, _ = _read(client, shop, model)
    assert "detected_name" not in s["supplier"] and "new_supplier_token" not in s["supplier"]


def test_an_unmatched_supplier_comes_with_its_name_signed_for_this_company(client, shop, model, settings):
    """The user, 2026-11-23: a missing contact is added automatically when the line is saved; the
    token is the only way the save takes the name (never the page's word)."""
    from minty_shared import ai

    s, _ = _read(client, shop, model, supplier_contact_id="", supplier_name="  Caspita   Restaurant ")
    token = s["supplier"]["new_supplier_token"]
    assert ai.new_supplier_name(settings.SECRET_KEY, token, shop.entity.id) == "Caspita Restaurant"
    assert ai.new_supplier_name(settings.SECRET_KEY, token, "another-company") is None


def test_no_name_read_means_no_token(client, shop, model):
    s, _ = _read(client, shop, model, supplier_contact_id="", supplier_name="  ")
    assert s["supplier"]["detected_name"] == "" and "new_supplier_token" not in s["supplier"]


@pytest.mark.parametrize("amount", [0, -50, 99_999_999_999])
def test_an_out_of_range_amount_is_dropped(client, shop, model, amount):
    s, _ = _read(client, shop, model, amount=amount)
    assert s["amount"]["value"] == "" and s["amount"]["applied"] is False


def test_the_description_is_capped_and_an_unknown_currency_dropped(client, shop, model):
    s, _ = _read(client, shop, model, description="x" * 5000, currency="dollars")
    assert len(s["description"]["value"]) == 200 and s["currency"] == ""


def test_every_answered_field_is_filled_and_marked_to_check(client, shop, model):
    s, _ = _read(client, shop, model)
    for key in ("supplier", "account", "amount", "description", "document_date"):
        assert (s[key]["band"], s[key]["applied"]) == ("medium", True), key


@pytest.mark.parametrize("value", ["28/08/2026", "2026-02-30", "soon"])
def test_a_date_that_is_not_iso_is_dropped(client, shop, model, value):
    s, _ = _read(client, shop, model, date=value)
    assert s["document_date"]["value"] == "" and s["document_date"]["applied"] is False


#: A reply that found nothing.
EMPTY = {"supplier_contact_id": "", "supplier_name": "", "account_id": "", "amount": 0,
         "currency": "", "date": "", "description": ""}


def test_nothing_read_is_nothing_usable(client, shop, model):
    # the user, 2026-11-25: no description is no refusal - a reply with nothing at all is still
    # the reader's own "nothing usable" (the page says the read found nothing)
    s, reason = _read(client, shop, model, **EMPTY)
    assert reason == "no_usable_field"
    assert not any(s[f]["applied"] for f in ("supplier", "account", "amount", "description"))


# --- the owner's launch decisions (2026-11-23, after IRD's "A Guide to Keeping Business Records")


def test_a_receipt_with_no_description_is_answered(client, shop, model):
    # the user, 2026-11-25: the description is not mandatory
    s, reason = _read(client, shop, model, description="  ")
    assert reason is None
    assert (s["description"]["value"], s["description"]["applied"]) == ("", False)
    assert s["amount"]["applied"] is True


def test_several_receipts_in_one_file_are_refused_before_anything_else(client, shop, model):
    s, reason = _read(client, shop, model, document_count=2, description="")
    assert (s, reason) == (None, "several_documents")


def test_an_inferred_description_is_filled_and_marked_inferred(client, shop, model):
    # the user, 2026-11-25: filled like any other, and the page outlines it "Please check"
    s, reason = _read(client, shop, model, description="Groceries", description_inferred=True)
    assert reason is None
    assert (s["description"]["value"], s["description"]["applied"]) == ("Groceries", True)
    assert (s["description"]["band"], s["description"]["inferred"]) == ("medium", True)
    assert s["account"]["account_id"] == "acc-0001"  # the account is still chosen


def test_a_printed_description_stays_in_the_usual_band(client, shop, model):
    s, _ = _read(client, shop, model, description_inferred=False)
    assert (s["description"]["band"], s["description"]["inferred"]) == ("medium", False)


def test_a_refused_read_still_counts(client, shop, model):
    model.answer = FakeResponse(_reply(document_count=3))

    body = _extract(client, shop).json()

    assert body["reason"] == "several_documents" and body["reader"]["percent_left"] == 50
    [row] = AiRead.objects.filter(entity_id=shop.entity.id)
    assert row.status == "ok"


# --- what the file may be instead (the user, 2026-11-24): a warning, never a refusal -----------


def test_a_bank_payment_confirmation_still_fills_and_carries_the_warning(client, shop, model):
    model.answer = FakeResponse(_reply(document_type="bank_payment_confirmation"))
    body = _extract(client, shop).json()
    assert body["document_warning"] == "bank_payment_confirmation"
    assert body["reason"] is None and body["suggestions"]["amount"]["applied"] is True
    assert "document_type" not in body["suggestions"]


@pytest.mark.parametrize("kind", ["receipt", "invoice", "", "a selfie"])
def test_a_receipt_an_invoice_or_an_unknown_type_warns_of_nothing(client, shop, model, kind):
    model.answer = FakeResponse(_reply(document_type=kind))
    assert _extract(client, shop).json()["document_warning"] is None


def test_the_warning_travels_on_a_refused_read_too(client, shop, model):
    model.answer = FakeResponse(_reply(document_count=2, document_type="other"))
    body = _extract(client, shop).json()
    assert (body["suggestions"], body["reason"], body["document_warning"]) == (
        None, "several_documents", "other",
    )


def test_a_read_that_never_answered_has_no_warning(client, shop, model):
    model.answer = FakeResponse("{not json")
    assert _extract(client, shop).json().get("document_warning") is None


def test_the_instruction_is_the_owners_simple_prompt(shop):
    instruction, prefix, aliases = receipt_reader.prompt(receipt_reader.build_context(shop.entity.id))
    assert instruction == ai_prompt.instruction("receipt")
    assert prefix.startswith("## Entity\n")
    assert (aliases.account("acc_01"), aliases.supplier("con_02")) == ("acc-0001", "con-0002")


# --- the connectivity check (Flask's `flask expense-ai check`, moved here) ----------------------


def test_the_check_command_sends_a_generated_image_and_reports_the_round_trip(model, capsys):
    from django.core.management import call_command

    model.answer = FakeResponse(_reply(**EMPTY))
    call_command("expense_ai_check")

    out = capsys.readouterr().out
    assert "models           : gemini-3.8-flash" in out and "Round trip OK" in out
    assert "answered by      : gemini-3.8-flash" in out
    assert "tokens in / out  : 5000 / 300" in out
    [request] = model.requests
    assert _parts(request)[1].inline_data.mime_type == "image/png"
    assert "Connectivity check" in _parts(request)[0].text
    assert "route            : Vertex AI" in out and "receipt reader   : on" in out
    assert "location         : global" in out  # owner, 2026-11-23: always Vertex's global endpoint


def test_the_check_command_fails_loudly_when_the_model_does_not_answer(model):
    from django.core.management import CommandError, call_command

    model.answer = TimeoutError("deadline exceeded")
    with pytest.raises(CommandError, match="FAILED: timeout"):
        call_command("expense_ai_check")


# --- the allowance: each company's grants, shared with Payment Request (owner, 2026-11-18) ------
# --- in HKD, with the subscription: its module trial, then each billing period (the user, 2026-12-02)


def test_the_first_read_gives_the_trial_s_hkd_and_a_used_up_one_stops_reading(client, shop, model, on_trial):
    first = _extract(client, shop).json()["reader"]    # HKD 0.050015 of 0.10
    second = _extract(client, shop).json()["reader"]   # 0.10003: used up (the crossing read finishes)
    refused = _extract(client, shop).json()

    assert (first["percent_left"], first["hkd_left"], first["blocked"]) == (50, "0.049985", False)
    assert (second["percent_left"], second["blocked"], second["resumes_at"]) == (0, True, None)  # not activated
    assert (refused["suggestions"], refused["reason"]) == (None, "limit_reached")
    assert len(model.requests) == 2
    [grant] = AiGrant.objects.filter(entity_id=shop.entity.id)
    assert (grant.source, grant.hkd_total, grant.tokens_total, grant.granted_by) == (
        "cycle", Decimal("0.10"), None, "ai_policy")
    on_trial.refresh_from_db()
    assert grant.expires_at == on_trial.trial_end  # it ends with the module trial
    reads = AiRead.objects.filter(entity_id=shop.entity.id, grant_id=grant.id)
    assert [r.cost_hkd for r in reads] == [READ_HKD, READ_HKD]


def test_an_activated_trial_s_used_up_grant_resumes_when_the_trial_turns_paid(client, shop, model, on_trial):
    EntityModuleSubscription.objects.filter(id=on_trial.id).update(payer_user_id=shop.owner.id)
    _extract(client, shop)
    used_up = _extract(client, shop).json()["reader"]

    on_trial.refresh_from_db()
    assert used_up["blocked"] and used_up["resumes_at"] == on_trial.trial_end.isoformat()


def test_the_trial_s_grant_is_given_once(client, shop, model):
    for _ in range(3):
        _extract(client, shop)
    assert AiGrant.objects.filter(entity_id=shop.entity.id).count() == 1


def test_a_trial_already_over_gives_nothing(client, shop, model, on_trial):
    EntityModuleSubscription.objects.filter(id=on_trial.id).update(
        phase="expired", created_at=timezone.now() - timedelta(days=45),
        trial_end=timezone.now() - timedelta(days=15))

    assert _extract(client, shop).json()["reason"] == "limit_reached"
    assert not AiGrant.objects.exists() and model.requests == []


def test_an_ai_trial_given_before_still_reads_and_is_not_given_again(client, shop, model):
    """The user, 2026-12-02: the 2026-11-27 AI trials are left as they are; no new one is given."""
    old = AiGrant.objects.create(entity_id=shop.entity.id, tokens_total=280000, source="trial",
                                 expires_at=timezone.now() + timedelta(days=2), granted_by="ai_policy")

    _extract(client, shop)

    assert AiRead.objects.get(entity_id=shop.entity.id).grant_id == old.id  # it expires first
    assert AiGrant.objects.filter(entity_id=shop.entity.id, source="trial").count() == 1


# --- paying: HKD 20 each billing period, the first prorated like billing -----------------------


def _paying_mid_period(shop):
    """The shop pays, 20 days into its payer's period; it joined (its first charge) 2 days in."""
    now = timezone.now()
    anchor = now - timedelta(days=20)
    period = period_containing(anchor, now)
    first_charge = anchor + timedelta(days=2)
    _paying(shop, anchor=anchor, paid_through=period.end, first_billed=first_charge)
    _policy(cycle_hkd=Decimal("20"))
    return period, first_charge


def test_a_paying_company_gets_this_period_s_hkd_prorated_like_billing(client, shop, model):
    period, first_charge = _paying_mid_period(shop)

    body = _extract(client, shop).json()

    assert body["reason"] is None
    cycle = AiGrant.objects.get(entity_id=shop.entity.id, source="cycle")
    assert cycle.hkd_total == Decimal(prorate(2000, period, first_charge)) / 100  # whole cents
    assert (cycle.expires_at, cycle.granted_by) == (period.end, "ai_policy")
    assert AiRead.objects.get(entity_id=shop.entity.id).grant_id == cycle.id
    assert body["reader"]["hkd_left"] == str(cycle.hkd_total - READ_HKD)


def test_this_period_s_grant_is_given_once_and_resumes_at_the_next_period_when_used_up(client, shop, model):
    period, _ = _paying_mid_period(shop)
    _policy(cycle_hkd=Decimal("0.05"))  # less than one read, prorated or not

    _extract(client, shop)
    used_up = _extract(client, shop).json()

    assert AiGrant.objects.filter(entity_id=shop.entity.id, source="cycle").count() == 1
    assert used_up["reason"] == "limit_reached"
    assert used_up["reader"]["resumes_at"] == period.end.isoformat()  # "paused until" the next period


def test_no_period_grant_once_the_subscription_has_lapsed(client, shop, model):
    _paying_mid_period(shop)
    EntityModuleSubscription.objects.filter(entity_id=shop.entity.id).update(phase="cancelled")

    body = _extract(client, shop).json()

    assert (body["reason"], body["reader"]["resumes_at"]) == ("limit_reached", None)
    assert not AiGrant.objects.filter(source="cycle").exists()


def test_a_past_due_company_keeps_reading_through_the_grace_only(client, shop, model):
    _paying_mid_period(shop)
    BillingPolicy.objects.create(id=1, past_due_window_days=15)  # seed_catalogue.sql's
    PayerBillingGroup.objects.update(paid_through=timezone.now() - timedelta(days=20))
    EntityModuleSubscription.objects.filter(entity_id=shop.entity.id).update(phase="past_due")
    assert _extract(client, shop).json()["reason"] == "limit_reached"

    PayerBillingGroup.objects.update(paid_through=timezone.now() - timedelta(days=3))
    assert _extract(client, shop).json()["reason"] is None


def test_the_trial_s_grant_is_charged_before_credits_and_top_ups(client, shop, model):
    top_up = ai_allowance.give_grant(shop.entity.id, ai_allowance.GrantSpec(tokens=40000), granted_by="ops")
    credit = ai_allowance.give_grant(shop.entity.id, ai_allowance.GrantSpec(hkd=Decimal("5")), granted_by="ops")

    _extract(client, shop)

    [trial] = AiGrant.objects.filter(entity_id=shop.entity.id, source="cycle")
    assert AiRead.objects.get(entity_id=shop.entity.id).grant_id == trial.id  # it ends soonest
    assert not AiRead.objects.filter(grant_id__in=[top_up, credit]).exists()


def test_hkd_credits_let_a_used_up_company_read_again_and_carry_over(client, shop, model):
    _extract(client, shop)
    _extract(client, shop)
    credit = ai_allowance.give_grant(shop.entity.id, ai_allowance.GrantSpec(hkd=Decimal("1")), granted_by="ops",
                                     note="pilot")

    body = _extract(client, shop).json()

    assert body["reason"] is None and body["reader"]["hkd_left"] == str(Decimal("1.00") - READ_HKD)
    row = AiGrant.objects.get(id=credit)
    assert (row.source, row.hkd_total, row.expires_at, row.note) == ("credit", Decimal("1.00"), None, "pilot")
    assert AiRead.objects.filter(grant_id=credit).count() == 1


@pytest.mark.django_db(transaction=True)
def test_two_services_reading_at_once_give_one_period_grant(shop, ai_policy, on_trial):
    if connection.vendor != "postgresql":
        pytest.skip("the advisory lock is Postgres's; SQLite serialises writers itself")
    _paying_mid_period(shop)
    policy = ai_allowance.load_policy()
    results, start = [], threading.Barrier(2)

    def reserve(module):
        start.wait()
        try:
            results.append(ai_allowance.reserve(shop.entity.id, shop.owner.id, module, policy)[0])
        finally:
            connections.close_all()

    threads = [threading.Thread(target=reserve, args=(m,)) for m in ("petty_cash", "payment_request")]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert all(r is not None for r in results)
    assert AiGrant.objects.filter(entity_id=shop.entity.id, source="cycle").count() == 1


def test_a_top_up_lets_a_used_up_company_read_again_and_is_charged_next(client, shop, model):
    _extract(client, shop)
    _extract(client, shop)
    top_up = ai_allowance.give_grant(shop.entity.id, ai_allowance.GrantSpec(tokens=40000), granted_by="ops")

    body = _extract(client, shop).json()

    assert body["reason"] is None and body["reader"]["percent_left"] == 86  # 34,300 of 40,000
    assert AiRead.objects.filter(grant_id=top_up).count() == 1  # charged to the top-up, not the spent grant


def test_no_cycle_hkd_means_only_grants_given_by_hand(client, shop, model):
    _policy(cycle_hkd=None)

    refused = _extract(client, shop).json()
    assert refused["reason"] == "limit_reached" and refused["reader"]["percent_left"] == 0
    ai_allowance.give_grant(shop.entity.id, ai_allowance.GrantSpec(reads=2), granted_by="ops")
    after = _extract(client, shop).json()["reader"]

    assert (after["reads_left"], after["reads_limit"], after["percent_left"]) == (1, 2, 50)
    assert len(model.requests) == 1


def test_an_expired_grant_no_longer_counts(client, shop, model):
    _policy(cycle_hkd=None)
    grant = ai_allowance.give_grant(shop.entity.id, ai_allowance.GrantSpec(tokens=50000, days=30))
    AiGrant.objects.filter(id=grant).update(expires_at=timezone.now() - timedelta(minutes=1))

    assert _extract(client, shop).json()["reason"] == "limit_reached"
    assert model.requests == []


def test_a_failed_read_uses_none_of_the_grant_but_its_tokens_are_recorded(client, shop, model):
    model.answer = FakeResponse("{not json")

    body = _extract(client, shop).json()

    assert body["reason"] == "invalid_reply" and body["reader"]["percent_left"] == 100
    [row] = AiRead.objects.filter(entity_id=shop.entity.id)
    assert (row.status, row.module, row.reason) == ("failed", "petty_cash", "invalid_reply")
    assert (row.tokens_in, row.tokens_out, row.tokens_thought) == (5000, 300, 400)
    assert row.model_answered is None and row.finished_at is not None


def test_nothing_usable_is_still_a_read(client, shop, model):
    model.answer = FakeResponse(_reply(**EMPTY))

    body = _extract(client, shop).json()

    assert body["reason"] == "no_usable_field" and body["reader"]["percent_left"] == 50


def test_payment_request_reads_use_the_same_grants(client, shop, model):
    _policy(cycle_hkd=None)  # this grant alone
    grant = ai_allowance.give_grant(shop.entity.id, ai_allowance.GrantSpec(tokens=10000))
    AiRead.objects.create(entity_id=shop.entity.id, grant_id=grant, module="payment_request", status="ok",
                          tokens_in=9000, tokens_out=500)

    body = _extract(client, shop).json()  # 500 left: this read may finish, then nothing
    assert body["reason"] is None and body["reader"]["blocked"] is True
    assert _extract(client, shop).json()["reason"] == "limit_reached"


def test_another_company_s_grants_and_reads_are_its_own(client, shop, model):
    other = make_entity(shop.owner, name="Other Shop", currency=shop.currency)
    used = ai_allowance.give_grant(other.id, ai_allowance.GrantSpec(tokens=100))
    AiRead.objects.create(entity_id=other.id, grant_id=used, module="petty_cash", status="ok", tokens_in=500)

    assert _extract(client, shop).json()["reader"]["percent_left"] == 50


def test_the_backup_answers_when_the_primary_fails_and_the_row_says_so(client, shop, model, caplog):
    caplog.set_level("INFO", logger="minty-shared.ai")
    _policy(primary_model="gemini-3.5-flash-lite", backup_model="gemini-3.8-flash")
    model.by_model["gemini-3.5-flash-lite"] = TimeoutError("deadline exceeded")

    body = _extract(client, shop).json()

    assert body["reason"] is None and body["suggestions"]["amount"]["value"] == "120.00"
    assert [r["model"] for r in model.requests] == ["gemini-3.5-flash-lite", "gemini-3.8-flash"]
    [row] = AiRead.objects.filter(entity_id=shop.entity.id)
    assert (row.status, row.model_answered) == ("ok", "gemini-3.8-flash")
    # the timed-out call got no reply, so its tokens are unknown - counted with its status (minty-shared v0.27)
    chain = "gemini-3.5-flash-lite:timeout(1 unanswered: TimeoutError)>gemini-3.8-flash:ok"
    assert row.attempts == chain
    [line] = [r.getMessage() for r in caplog.records if "receipt_ai: extract" in r.getMessage()]
    assert f"model=gemini-3.8-flash attempts={chain}" in line and "unanswered=1" in line


def test_a_model_change_takes_effect_on_the_next_read(client, shop, model):
    _policy(cycle_hkd=Decimal("1.00"))
    _extract(client, shop)
    _policy(primary_model="gemini-3.1-pro-preview")
    _extract(client, shop)

    assert [r["model"] for r in model.requests] == ["gemini-3.8-flash", "gemini-3.1-pro-preview"]


def test_an_extra_daily_cap_pauses_reading_until_the_window_moves(client, shop, model):
    _policy(cycle_hkd=Decimal("1.00"), limit_rules=[{"reads": 1, "period_days": 1}])

    first = _extract(client, shop).json()["reader"]
    paused = _extract(client, shop).json()

    assert first["blocked"] is True and first["percent_left"] == 95  # the grant still has room
    assert paused["reason"] == "limit_reached" and paused["reader"]["resumes_at"] is not None
    assert len(model.requests) == 1


def test_a_read_outside_a_cap_s_window_no_longer_counts(client, shop, model):
    _policy(cycle_hkd=Decimal("1.00"), limit_rules=[{"reads": 1, "period_days": 30}])
    old = AiRead.objects.create(entity_id=shop.entity.id, module="petty_cash", status="ok")
    AiRead.objects.filter(id=old.id).update(created_at=timezone.now() - timedelta(days=31))

    assert _extract(client, shop).json()["reason"] is None


def test_a_read_left_pending_by_a_crash_stops_holding_a_place(client, shop, model):
    _policy(cycle_hkd=None)
    grant = ai_allowance.give_grant(shop.entity.id, ai_allowance.GrantSpec(reads=1))
    stale = AiRead.objects.create(entity_id=shop.entity.id, grant_id=grant, module="payment_request",
                                  status="pending")
    AiRead.objects.filter(id=stale.id).update(created_at=timezone.now() - timedelta(minutes=6))

    assert _extract(client, shop).json()["reason"] is None


def test_no_policy_turns_reading_off_loudly(client, shop, model, caplog):
    AiPolicy.objects.all().delete()

    body = _extract(client, shop).json()

    assert (body["reason"], body["reader"]) == ("not_configured", {"enabled": False})
    assert model.requests == [] and "ai_policy has no row" in caplog.text


@pytest.mark.parametrize("change", [{"limit_rules": [{"reads": "ten"}]}, {"limit_rules": [{"period_days": 30}]}])
def test_a_policy_that_does_not_parse_turns_reading_off_loudly(client, shop, model, caplog, change):
    _policy(**change)

    assert _extract(client, shop).json()["reader"] == {"enabled": False}
    assert "ai_policy is unusable" in caplog.text and model.requests == []


@pytest.mark.django_db(transaction=True)
def test_two_reads_with_room_for_one_let_exactly_one_through(shop, ai_policy):
    """The per-company lock: both services reserve under one Postgres advisory lock per company."""
    if connection.vendor != "postgresql":
        pytest.skip("the advisory lock is Postgres's; SQLite serialises writers itself")
    AiPolicy.objects.filter(id=1).update(cycle_hkd=None)
    ai_allowance.give_grant(shop.entity.id, ai_allowance.GrantSpec(reads=1))
    policy = ai_allowance.load_policy()
    results, start = [], threading.Barrier(2)

    def reserve():
        start.wait()
        try:
            results.append(ai_allowance.reserve(shop.entity.id, shop.owner.id, "petty_cash", policy)[0])
        finally:
            connections.close_all()

    threads = [threading.Thread(target=reserve) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(r is None for r in results) == [False, True]
    assert AiRead.objects.filter(entity_id=shop.entity.id).count() == 1
    assert AiGrant.objects.filter(entity_id=shop.entity.id).count() == 1  # the trial's grant never given: no cycle_hkd


# --- the operator's command ---------------------------------------------------------------------


def test_the_policy_command_changes_models_hkd_allowance_and_caps_after_checking_them(ai_policy, capsys):
    from django.core.management import call_command

    call_command("ai_policy", "--set-models", "gemini-3.5-flash-lite", "gemini-3.8-flash",
                 "--set-cycle-hkd", "20", "--set-rules", '[{"reads": 20, "period_days": 1}]', "--by", "ops")

    ai_policy.refresh_from_db()
    assert (ai_policy.primary_model, ai_policy.backup_model) == ("gemini-3.5-flash-lite", "gemini-3.8-flash")
    assert ai_policy.cycle_hkd == Decimal("20.00")
    assert ai_policy.limit_rules == [{"reads": 20, "period_days": 1}]
    assert ai_policy.updated_by == "ops"
    out = capsys.readouterr().out
    assert "models        : gemini-3.5-flash-lite -> gemini-3.8-flash" in out
    assert "trial/period  : HKD 20.00 (a module trial's, then each billing period's)" in out


def test_the_policy_command_sets_the_hkd_allowance_and_rate_or_none(ai_policy, capsys):
    """The user, 2026-12-02: HKD 20 with the subscription; a read's USD cost at hkd_per_usd."""
    from django.core.management import CommandError, call_command

    call_command("ai_policy", "--set-cycle-hkd", "25.50", "--set-hkd-per-usd", "7.8", "--by", "ops")
    ai_policy.refresh_from_db()
    assert (ai_policy.cycle_hkd, ai_policy.hkd_per_usd) == (Decimal("25.50"), Decimal("7.8000"))
    assert "rate          : HKD 7.8000 per USD" in capsys.readouterr().out
    with pytest.raises(CommandError, match="cycle_hkd must be more than 0"):
        call_command("ai_policy", "--set-cycle-hkd", "0")
    with pytest.raises(CommandError, match="hkd_per_usd must be a rate above 0"):
        call_command("ai_policy", "--set-hkd-per-usd", "-1")
    call_command("ai_policy", "--set-cycle-hkd", "null")
    ai_policy.refresh_from_db()
    assert ai_policy.cycle_hkd is None and ai_policy.hkd_per_usd == Decimal("7.8000")


def test_the_policy_command_sets_a_price_and_names_a_model_only_with_one(ai_policy, capsys):
    """Each model's price is ai_policy.model_prices (the user, 2026-11-24): a model is named with its price."""
    from django.core.management import call_command
    from django.core.management.base import CommandError

    with pytest.raises(CommandError, match="no price for gemini-3.5-flash"):
        call_command("ai_policy", "--set-models", "gemini-3.5-flash")
    call_command("ai_policy", "--set-price", "gemini-3.5-flash", "1.50", "9.00", "0.15",
                 "--set-models", "gemini-3.5-flash")

    ai_policy.refresh_from_db()
    assert ai_policy.primary_model == "gemini-3.5-flash"
    assert ai_policy.model_prices["gemini-3.5-flash"] == {"input": 1.5, "output": 9.0, "cached_input": 0.15}
    assert "gemini-3.8-flash" in ai_policy.model_prices  # the others are kept
    assert "price         : gemini-3.5-flash USD 1.5 in / 9.0 out / 0.15 cached in" in capsys.readouterr().out
    with pytest.raises(CommandError, match="three numbers"):
        call_command("ai_policy", "--set-price", "gemini-3.5-flash", "cheap", "9", "0.15")


def test_a_read_s_cost_comes_from_the_policy_s_price(client, shop, model):
    """5,000 in (none cached) + 300 out + 400 thinking at gemini-3.8-flash's policy price."""
    _policy(model_prices={"gemini-3.8-flash": {"input": 1.0, "output": 10.0, "cached_input": 0.1}})

    assert _extract(client, shop).status_code == 200

    [read] = AiRead.objects.filter(entity_id=shop.entity.id)
    assert read.estimated_cost == Decimal("0.012000")  # (5000 * 1 + 700 * 10) / 1M


def test_a_read_s_cost_is_kept_in_hkd_at_the_policy_s_rate(client, shop, model):
    """The user, 2026-12-02: the grant is charged the read's cost in HKD, fixed when it finishes."""
    _policy(hkd_per_usd=Decimal("8"))

    _extract(client, shop)

    [read] = AiRead.objects.filter(entity_id=shop.entity.id)
    assert (read.estimated_cost, read.cost_hkd) == (Decimal("0.006375"), Decimal("0.051000"))
    _policy(hkd_per_usd=Decimal("7"))  # a later rate never alters it
    read.refresh_from_db()
    assert read.cost_hkd == Decimal("0.051000")


def test_the_policy_command_gives_a_company_a_grant(ai_policy, shop, capsys):
    from django.core.management import call_command

    call_command("ai_policy", "--grant", str(shop.entity.id), "--tokens", "50000", "--days", "30",
                 "--note", "pilot", "--by", "ops")

    [grant] = AiGrant.objects.filter(entity_id=shop.entity.id)
    assert (grant.tokens_total, grant.reads_total, grant.source) == (50000, None, "manual")
    assert (grant.granted_by, grant.note) == ("ops", "pilot") and grant.expires_at is not None
    out = capsys.readouterr().out
    assert "Grant given to Acme Shop" in out and "0/50000 tokens" in out


def test_the_policy_command_gives_a_company_hkd_credits(ai_policy, shop, capsys):
    from django.core.management import CommandError, call_command

    call_command("ai_policy", "--grant", str(shop.entity.id), "--hkd", "20", "--by", "ops")

    [grant] = AiGrant.objects.filter(entity_id=shop.entity.id)
    assert (grant.hkd_total, grant.tokens_total, grant.source, grant.expires_at) == (
        Decimal("20.00"), None, "credit", None)
    assert "0/20.00 HKD" in capsys.readouterr().out
    with pytest.raises(CommandError, match="not both"):
        call_command("ai_policy", "--grant", str(shop.entity.id), "--hkd", "5", "--tokens", "100")


@pytest.mark.parametrize("args, says", [
    (["--set-rules", '[{"reads": "ten"}]'], "whole number"),
    (["--set-rules", "not json"], "not JSON"),
    (["--set-cycle-hkd", "1.005"], "whole cents"),
    (["--set-hkd-per-usd", "free"], "hkd_per_usd"),
    (["--set-models", "openai:gpt-6.1-terra"], "approved provider"),
    (["--set-models", "gemini-3.8-flash", "gemini-3.8-flash"], "different model"),
    (["--timeout-s", "200"], "at most 120"),
    (["--max-output-tokens", "100"], "max_output_tokens"),
    (["--thinking-level", "extreme"], "thinking_level"),
    (["--max-file-mb", "50"], "at most 20"),
    # owner, 2026-11-23: no region setting - every read is on Vertex's global endpoint
    (["--location", "global"], "unrecognized arguments"),
])
def test_the_policy_command_refuses_a_change_that_would_break_reading(ai_policy, args, says):
    from django.core.management import CommandError, call_command

    with pytest.raises(CommandError, match=says):
        call_command("ai_policy", *args)
    ai_policy.refresh_from_db()
    assert (ai_policy.primary_model, ai_policy.cycle_hkd) == ("gemini-3.8-flash", Decimal("0.10"))
    assert (ai_policy.timeout_s, ai_policy.max_output_tokens, ai_policy.thinking_level) == (25, 4096, "low")


def test_the_policy_command_sets_the_readers_switches_and_limits(ai_policy, capsys):
    """Owner, 2026-11-20: the readers' settings are the row's, changed by the command for both
    services at once; what is not named keeps its value."""
    from django.core.management import call_command

    call_command("ai_policy", "--receipt-reader", "off", "--invoice-reader", "on", "--timeout-s", "40",
                 "--max-output-tokens", "6000", "--thinking-level", "medium", "--max-file-mb", "8",
                 "--by", "ops")

    ai_policy.refresh_from_db()
    assert (ai_policy.receipt_reader_on, ai_policy.invoice_reader_on) == (False, True)
    assert (ai_policy.timeout_s, ai_policy.max_output_tokens) == (40, 6000)
    assert (ai_policy.thinking_level, ai_policy.max_file_mb, ai_policy.updated_by) == ("medium", 8, "ops")
    assert ai_policy.primary_model == "gemini-3.8-flash" and ai_policy.cycle_hkd == Decimal("0.10")
    out = capsys.readouterr().out
    assert "readers       : receipt off, invoice on" in out
    assert "limits        : timeout 40 s, 6000 output tokens, thinking medium, files up to 8 MB" in out
    assert "region        : global (Vertex AI)" in out


def test_the_policy_command_refuses_a_grant_of_nothing(ai_policy, shop):
    from django.core.management import CommandError, call_command

    with pytest.raises(CommandError, match="gives nothing"):
        call_command("ai_policy", "--grant", str(shop.entity.id), "--days", "30")
    assert not AiGrant.objects.exists()


# --- one person's speed limit (the user, 2026-12-02: 10 reads a minute, every company) ----------


def _answered(entity_id, user_id, n, *, module="petty_cash", status="ok", ago=timedelta(seconds=5)):
    """``n`` reads this person started ``ago`` (answered unless ``status`` says otherwise)."""
    for _ in range(n):
        row = AiRead.objects.create(entity_id=entity_id, user_id=user_id, module=module, status=status)
        AiRead.objects.filter(id=row.id).update(created_at=timezone.now() - ago)


def test_an_eleventh_read_in_a_minute_is_refused_counting_invoices_and_other_companies(client, shop, model):
    other = make_entity(shop.owner, name="Other Shop", currency=shop.currency)
    _answered(shop.entity.id, shop.owner.id, 4)
    _answered(shop.entity.id, shop.owner.id, 3, module="payment_request")  # invoices count too
    _answered(other.id, shop.owner.id, 3)  # and every company's

    body = _extract(client, shop).json()

    assert (body["suggestions"], body["reason"]) == (None, "rate_limited")
    assert body["reader"]["rate_limited"] is True and body["reader"]["resumes_at"] is not None
    assert model.requests == [] and AiRead.objects.filter(status="pending").count() == 0
    assert not AiGrant.objects.filter(entity_id=shop.entity.id).exists()  # nothing given either


def test_failed_and_older_reads_do_not_count_toward_the_speed_limit(client, shop, model):
    _answered(shop.entity.id, shop.owner.id, 10, status="failed")
    _answered(shop.entity.id, shop.owner.id, 10, ago=timedelta(seconds=61))
    _answered(shop.entity.id, shop.owner.id, 9)

    body = _extract(client, shop).json()

    assert body["reason"] is None and body["reader"]["rate_limited"] is False
    assert len(model.requests) == 1


def test_a_read_in_flight_holds_a_place(client, shop, model):
    _answered(shop.entity.id, shop.owner.id, 10, status="pending")
    assert _extract(client, shop).json()["reason"] == "rate_limited"


def test_no_speed_limit_when_the_policy_says_none(client, shop, model):
    _policy(user_reads_per_minute=None)
    _answered(shop.entity.id, shop.owner.id, 30)
    assert _extract(client, shop).json()["reason"] is None


@pytest.mark.django_db(transaction=True)
def test_two_reads_at_the_limit_in_two_companies_let_exactly_one_through(shop, ai_policy, on_trial):
    """The person's lock is taken before each company's, so two services can't both pass the
    tenth place."""
    if connection.vendor != "postgresql":
        pytest.skip("the advisory lock is Postgres's; SQLite serialises writers itself")
    other = make_entity(shop.owner, name="Other Shop", currency=shop.currency)
    for company in (shop.entity.id, other.id):
        ai_allowance.give_grant(company, ai_allowance.GrantSpec(tokens=100000))
    _answered(shop.entity.id, shop.owner.id, 9)
    policy = ai_allowance.load_policy()
    results, start = [], threading.Barrier(2)

    def reserve(company, module):
        start.wait()
        try:
            results.append(ai_allowance.reserve(company, shop.owner.id, module, policy))
        finally:
            connections.close_all()

    threads = [threading.Thread(target=reserve, args=a)
               for a in ((shop.entity.id, "petty_cash"), (other.id, "payment_request"))]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert sorted(r[0] is None for r in results) == [False, True]
    assert [r[1].rate_limited for r in results if r[0] is None] == [True]


def test_the_policy_command_sets_the_speed_limit_or_none(ai_policy, capsys):
    from django.core.management import CommandError, call_command

    ai_policy.refresh_from_db()
    assert ai_policy.user_reads_per_minute == 10  # the column's default
    call_command("ai_policy", "--set-user-reads-per-minute", "20", "--by", "ops")
    ai_policy.refresh_from_db()
    assert ai_policy.user_reads_per_minute == 20
    assert "per person    : 20 reads a minute" in capsys.readouterr().out
    with pytest.raises(CommandError, match="user_reads_per_minute must be a whole number"):
        call_command("ai_policy", "--set-user-reads-per-minute", "0")
    call_command("ai_policy", "--set-user-reads-per-minute", "null")
    ai_policy.refresh_from_db()
    assert ai_policy.user_reads_per_minute is None
    assert "per person    : no cap" in capsys.readouterr().out


# --- the start allowance: from creation, to the first module's trial end (the user, 2026-12-03) --


def test_nothing_while_being_set_up_then_hkd_20_when_the_trials_are_created(shop, ai_policy, on_trial):
    """The user, 2026-12-03: the HKD 20 is given only once the trials are created."""
    from minty_db.models import Entity

    EntityModuleSubscription.objects.filter(id=on_trial.id).delete()
    Entity.objects.filter(id=shop.entity.id).update(status="onboarding")
    policy = ai_allowance.load_policy()

    read_id, allowance = ai_allowance.reserve(shop.entity.id, shop.owner.id, "petty_cash", policy)

    assert read_id is None and allowance.why == "no_subscription"
    assert not AiGrant.objects.filter(entity_id=shop.entity.id).exists()

    started = timezone.now()
    row = EntityModuleSubscription.objects.create(
        entity_id=shop.entity.id, function_code="PETTY_CASH", phase="trial",
        trial_end=started + timedelta(days=30), app_access_until=started + timedelta(days=30))
    assert ai_allowance.reserve(shop.entity.id, shop.owner.id, "petty_cash", policy)[0] is not None
    [grant] = AiGrant.objects.filter(entity_id=shop.entity.id)
    assert (grant.source, grant.hkd_total, grant.expires_at) == ("cycle", Decimal("0.10"), row.trial_end)


def test_a_company_whose_first_trial_ended_unpaid_has_no_subscription_allowance(shop, ai_policy, on_trial):
    EntityModuleSubscription.objects.filter(id=on_trial.id).update(
        phase="expired", trial_end=timezone.now() - timedelta(days=1))
    later = timezone.now() - timedelta(hours=1)  # a second module's trial brings nothing more
    EntityModuleSubscription.objects.create(
        entity_id=shop.entity.id, function_code="PAYMENT_REQUEST", phase="trial",
        trial_end=later + timedelta(days=30), app_access_until=later + timedelta(days=30))

    allowance = ai_allowance.status(shop.entity.id, ai_allowance.load_policy())

    assert allowance.blocked and allowance.why == "no_subscription"
    assert ai_allowance.reserve(shop.entity.id, shop.owner.id, "petty_cash", ai_allowance.load_policy())[0] is None
    assert not AiGrant.objects.filter(entity_id=shop.entity.id).exists()
