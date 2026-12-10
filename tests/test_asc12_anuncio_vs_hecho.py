"""ASC-12: un anuncio de pago no es un hecho. Correos, proveedores y montos ficticios."""
import json
import re
from pathlib import Path

import pytest

import services.transaction_rules as rules
import services.usd_adapters as usd_adapters
from services.usd_adapters import ADAPTERS, CurrencyEvent, parse_email
from tests.gmail_fakes import ARQ_CONVERSION_NO_COP

_FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "asc12_anuncio_y_confirmacion.json").read_text())
ANUNCIOS = _FIXTURE["anuncios"]
CONFIRMACIONES = _FIXTURE["confirmaciones"]

# Nombres reales que no pueden aparecer en el bloque nuevo de reglas.
REAL_PROVIDER_NAMES = [
    "arq", "payoneer", "wise", "paypal", "upwork", "deel", "remitly", "binance", "stripe", "zelle", "venmo",
    "western union", "revolut", "mercado pago", "davivienda", "bancolombia", "nequi", "daviplata", "bbva",
    "scotiabank", "itau", "lulo", "nubank",
]


@pytest.mark.parametrize("email", ANUNCIOS, ids=lambda e: e["id"])
def test_asc12_ca1_announcement_makes_every_adapter_abstain(email):
    """ASC-12 CA1: un anuncio (pago en camino con fecha estimada), en EN y ES, hace que todos los adaptadores
    devuelvan None."""
    assert parse_email(email) is None
    assert [adapter(email) for adapter in ADAPTERS] == [None] * len(ADAPTERS)


@pytest.mark.parametrize("email", CONFIRMACIONES, ids=lambda e: e["id"])
def test_asc12_ca2_arrival_confirmation_still_creates_income(email):
    """ASC-12 CA2: la confirmación de llegada sigue creando un ingreso, como hoy."""
    event = parse_email(email)
    assert event is not None
    expected = email["esperado"]
    assert (event.adapter, event.kind, event.currency, event.amount) == (
        expected["adapter"], expected["kind"], "USD", expected["amount"])
    assert event.counterparty is not None and event.counterparty.startswith("CLIENTE FICTICIO")


def test_asc12_ca3_withdrawal_in_transit_still_resolves_as_conversion():
    """ASC-12 CA3: el retiro en tránsito de gmail_fakes sigue siendo una conversión de 500 USD sin monto en COP."""
    event = parse_email(ARQ_CONVERSION_NO_COP)
    assert event is not None
    assert (event.adapter, event.kind, event.currency, event.amount) == ("arq", "conversion", "USD", 500.0)
    assert event.to_currency == "COP" and event.to_amount is None


def test_asc12_ca4_rules_sent_to_the_model_contain_the_principle():
    """ASC-12 CA4: TRANSACTION_CREATION_RULES contiene el bloque nuevo con el principio hecho vs. anuncio."""
    block = rules.ANNOUNCEMENT_VS_FACT_RULES
    assert block in rules.TRANSACTION_CREATION_RULES
    for fragment in (
        r"confirma un hecho que ya ocurri[óo]",
        r"anuncia algo que va a ocurrir o est[áa] en proceso",
        r"solo se registra lo que ya ocurri[óo]",
        r"un anuncio no es un movimiento",
        r"no lo confirm(?:es|[áa]s)",
        r"por revisar",
    ):
        assert re.search(fragment, block, re.IGNORECASE), fragment


def test_asc12_ca4_new_rules_section_names_no_provider():
    """ASC-12 CA4: el bloque nuevo no contiene ningún nombre de proveedor real."""
    block = rules.ANNOUNCEMENT_VS_FACT_RULES.lower()
    found = [name for name in REAL_PROVIDER_NAMES if re.search(rf"\b{re.escape(name)}\b", block)]
    assert found == []


# Deuda de la revisión: abstención en un solo lugar (parse_email) y frases de futuro/tránsito más generales.

ANUNCIOS_AMPLIOS = _FIXTURE["anuncios_futuro_amplio"]
CONFIRMACIONES_PASADO = _FIXTURE["confirmaciones_pasado"]


@pytest.mark.parametrize("email", ANUNCIOS_AMPLIOS, ids=lambda e: e["id"])
def test_asc12_ca1_broader_future_phrases_make_every_adapter_abstain(email):
    """ASC-12 CA1: 'on its way', 'is arriving', 'will be deposited', 'scheduled for', 'llegará', 'se acreditará' y
    'va en camino' (genéricos, EN y ES) hacen que todos los adaptadores devuelvan None."""
    assert parse_email(email) is None
    assert [adapter(email) for adapter in ADAPTERS] == [None] * len(ADAPTERS)


@pytest.mark.parametrize("email", CONFIRMACIONES_PASADO, ids=lambda e: e["id"])
def test_asc12_ca2_past_tense_deposit_confirmation_still_creates_income(email):
    """ASC-12 CA2: 'has been deposited' / 'se acreditó' (hecho en pasado) siguen creando el ingreso de 850 USD."""
    event = parse_email(email)
    assert event is not None
    assert (event.adapter, event.kind, event.currency, event.amount) == ("generic", "income", "USD", 850.0)


def _income_adapter_that_ignores_announcements(email):
    """Un adaptador nuevo que olvida la abstención: siempre emite un ingreso de 850 USD."""
    return CurrencyEvent("nuevo-ficticio", "income", amount=850.0, counterparty="CLIENTE FICTICIO INC")


def _conversion_adapter(email):
    return CurrencyEvent("nuevo-ficticio", "conversion", amount=500.0, to_currency="COP")


@pytest.mark.parametrize("email", ANUNCIOS + ANUNCIOS_AMPLIOS, ids=lambda e: e["id"])
def test_asc12_ca1_parse_email_itself_abstains_for_income_from_any_adapter(email, monkeypatch):
    """ASC-12 CA1: la abstención vive en parse_email (lugar compartido): un adaptador nuevo que devuelve un
    ingreso para un anuncio no logra crear el evento."""
    monkeypatch.setattr(usd_adapters, "ADAPTERS", [_income_adapter_that_ignores_announcements])
    assert parse_email(email) is None


@pytest.mark.parametrize("email", CONFIRMACIONES, ids=lambda e: e["id"])
def test_asc12_ca2_parse_email_keeps_income_from_any_adapter_for_confirmations(email, monkeypatch):
    """ASC-12 CA2: con la confirmación de llegada, parse_email deja pasar el ingreso de cualquier adaptador."""
    monkeypatch.setattr(usd_adapters, "ADAPTERS", [_income_adapter_that_ignores_announcements])
    event = parse_email(email)
    assert event is not None
    assert (event.adapter, event.kind, event.amount) == ("nuevo-ficticio", "income", 850.0)


def test_asc12_ca3_parse_email_keeps_in_transit_conversion_from_any_adapter(monkeypatch):
    """ASC-12 CA3: la abstención de parse_email solo toca ingresos: una conversión en tránsito sigue saliendo."""
    monkeypatch.setattr(usd_adapters, "ADAPTERS", [_conversion_adapter])
    email = {"from": "Pagos Ficticios <avisos@pagosficticios.test>", "subject": "Currency conversion of 500 USD",
             "body": "Your withdrawal of 500 USD is on its way to your COP account."}
    event = parse_email(email)
    assert event is not None
    assert (event.kind, event.amount, event.to_currency) == ("conversion", 500.0, "COP")


def test_asc12_ca3_generic_conversion_in_transit_with_new_phrase_still_resolves_as_conversion():
    """ASC-12 CA3: 'on its way' en una conversión de 500 USD no la bloquea (solo el ingreso se abstiene)."""
    email = {"from": "Pagos Ficticios <avisos@pagosficticios.test>", "subject": "Currency conversion of 500 USD",
             "body": "Your currency conversion of 500 USD is on its way to your COP account."}
    event = parse_email(email)
    assert event is not None
    assert (event.adapter, event.kind, event.currency, event.amount) == ("generic", "conversion", "USD", 500.0)
    assert event.to_currency == "COP" and event.to_amount is None
