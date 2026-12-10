"""ASC-12: un anuncio de pago no es un hecho. Correos, proveedores y montos ficticios."""
import json
import re
from pathlib import Path

import pytest

import services.transaction_rules as rules
from services.usd_adapters import ADAPTERS, parse_email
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
