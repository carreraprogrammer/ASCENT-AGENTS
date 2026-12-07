"""ASC-6: adaptadores de correos en USD (por proveedor + genérico). Correos ficticios."""
import pytest

from services.usd_adapters import parse_amount, parse_email
from tests.gmail_fakes import (ARQ_CARD, ARQ_CONVERSION, ARQ_CONVERSION_NO_COP, ARQ_GEM_INCOME, ARQ_MARKETING,
                               ARQ_OTHER_INCOME, BANK_MONETIZATION, BANK_USD_INCOME, NEWSLETTER, PURCHASE)


@pytest.mark.parametrize("raw,value", [
    ("850", 850.0), ("1,700.50", 1700.5), ("1.700,50", 1700.5), ("1,700", 1700.0), ("1.700", 1700.0),
    ("17.5", 17.5), ("3.900.000,00", 3900000.0), ("6.500.000", 6500000.0), ("1,250.75", 1250.75),
])
def test_parse_amount_accepts_both_separators(raw, value):
    assert parse_amount(raw) == value


def test_arq_gem_income_unescapes_the_subject():
    event = parse_email(ARQ_GEM_INCOME)
    assert event.adapter == "arq" and event.kind == "income"
    assert event.currency == "USD" and event.amount == 850.0
    assert event.counterparty == "GEM FIRE & SECURITY LLC"


def test_arq_income_with_decimals_and_thousands():
    event = parse_email(ARQ_OTHER_INCOME)
    assert event.kind == "income" and event.amount == 1250.75


@pytest.mark.parametrize("email", ARQ_MARKETING, ids=lambda e: e["id"])
def test_arq_onboarding_and_marketing_are_ignored(email):
    event = parse_email(email)
    assert event.adapter == "arq" and event.kind == "ignore"


def test_arq_conversion_is_a_transfer_with_both_amounts():
    event = parse_email(ARQ_CONVERSION)
    assert event.kind == "conversion"
    assert event.amount == 1000.0 and event.to_amount == 3900000.0 and event.to_currency == "COP"


def test_arq_conversion_without_cop_amount_has_no_to_amount():
    event = parse_email(ARQ_CONVERSION_NO_COP)
    assert event.kind == "conversion" and event.amount == 500.0 and event.to_amount is None


def test_arq_card_purchase_is_a_usd_expense():
    event = parse_email(ARQ_CARD)
    assert event.kind == "expense" and event.amount == 19.99 and event.counterparty == "TIENDA ONLINE FICTICIA"


def test_generic_monetization_is_a_conversion_never_income():
    event = parse_email(BANK_MONETIZATION)
    assert event.adapter == "generic" and event.kind == "conversion"
    assert event.amount == 1700.5 and event.to_amount == 6500000.0


def test_generic_usd_income():
    event = parse_email(BANK_USD_INCOME)
    assert event.adapter == "generic" and event.kind == "income" and event.amount == 300.0


@pytest.mark.parametrize("email", [PURCHASE, NEWSLETTER], ids=lambda e: e["id"])
def test_cop_emails_are_not_touched(email):
    assert parse_email(email) is None
