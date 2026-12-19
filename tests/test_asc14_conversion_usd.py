"""ASC-14 Parte 5 (TCW-ASC-14 CA5): un traslado USD a COP no puede crear un costo de conversion gigante.

Causa raiz encontrada en el codigo (sin reglas por proveedor): services/usd_adapters.py lee los montos de un correo de
conversion con la PRIMERA coincidencia de un patron, sin mirar de que es el numero.
  1. usd_amount() usa _USD_BEFORE ("USD 3.700,00") antes que _USD_AFTER ("70 USD"): la TASA que el correo cita como
     "USD 3.700,00" se toma como los dolares enviados (3700 USD en vez de 70).
  2. cop_amount() usa _COP_BEFORE: la tasa citada como "COP 3,700.00 per USD" se toma como los pesos recibidos
     (3700 COP en vez de 258.000).
  3. handle_event / build_transfer mandan from_amount y to_amount a POST /account_transfers sin comprobar que sean
     coherentes. La API (CreateAccountTransfer#compute_fee) calcula costo = from_amount x TRM - to_amount, asi que un
     from_amount de dolares inflado (un monto en pesos leido como dolares: 259.146 "USD" x 3.486 = 903.528.600) crea un
     "Costo de conversion" enorme y deja la cuenta USD negativa. Un USD siempre vale mas de un peso, asi que un monto en
     dolares mayor o igual al de pesos es imposible y debe ir a revision, no a la API.
Los montos son sinteticos (fixtures/asc14_conversion_usd.json)."""
import json
from datetime import date
from pathlib import Path

import pytest

from agents.currency_emails import handle_event
from services.usd_adapters import CurrencyEvent, parse_email

FIXTURE = json.loads((Path(__file__).parent / "fixtures" / "asc14_conversion_usd.json").read_text())
CORREOS = FIXTURE["correos"]
ESPERADO = FIXTURE["esperado"]
TASA = FIXTURE["tasa"]


def test_the_fixture_is_consistent():
    """Verificacion del dato: 70 USD x 3.700 menos lo recibido es el costo real."""
    assert round(ESPERADO["usd"] * TASA - ESPERADO["cop"]) == ESPERADO["costo_real_cop"]
    assert len(CORREOS) >= 2 and len({c["from"].split("@")[1] for c in CORREOS}) == len(CORREOS)


@pytest.mark.parametrize("email", CORREOS, ids=lambda e: e["id"])
def test_tcw_asc14_ca5_the_conversion_reads_the_sent_dollars_and_the_received_pesos_not_the_quoted_rate(email):
    """ASC-14 CA5: en dos formatos distintos de correo, amount es lo enviado (70 USD) y to_amount lo recibido
    (258.000 COP), nunca la tasa citada (3.700)."""
    event = parse_email(email)
    assert event is not None and event.kind == "conversion"
    assert (event.amount, event.to_amount) == (ESPERADO["usd"], ESPERADO["cop"])


@pytest.mark.parametrize("frase", [
    "Se aplicó la TRM del día, enviaste USD 100 y recibiste COP 370.000.",
    "Con la TRM del día, enviaste USD 100 y recibiste COP 370.000.",
    "Aplicamos la tasa de hoy. Enviaste USD 100 y recibiste COP 370.000.",
    "Cotización del día; enviaste USD 100 y recibiste COP 370.000.",
    "Tipo de cambio del día de hoy: enviaste USD 100 y recibiste COP 370.000.",
], ids=["trm-coma", "con-trm-coma", "tasa-punto", "cotizacion-punto-y-coma", "tipo-de-cambio-dos-puntos-verbo"])
def test_tcw_asc14_ca5_a_rate_word_in_another_clause_does_not_hide_the_sent_dollars(frase):
    """ASC-14 CA5: la palabra tasa/TRM en otra clausula (separada por coma, punto, punto y coma o por un verbo) no
    esconde el monto enviado: USD 100 se conserva; la tasa citada (USD 3.700,00 / COP 3,700.00 per USD) sigue ignorada."""
    email = {"id": "c-1", "from": "Banco Ficticio <avisos@banco-ficticio.example>",
             "subject": "Monetización de divisas completada", "body": frase}
    event = parse_email(email)
    assert event is not None and event.kind == "conversion"
    assert (event.amount, event.to_amount) == (100.0, 370000.0)


def test_tcw_asc14_ca5_a_quoted_rate_in_the_same_clause_is_still_ignored():
    """ASC-14 CA5: contraste con lo anterior: 'Tasa aplicada: USD 3.700,00' (misma clausula) no es el monto."""
    email = {"id": "c-2", "from": "Banco Ficticio <avisos@banco-ficticio.example>", "subject": "Monetización",
             "body": "Tasa aplicada: USD 3.700,00. Enviaste 100 USD y recibiste COP 370.000."}
    event = parse_email(email)
    assert (event.amount, event.to_amount) == (100.0, 370000.0)


def _api_falsa(saldo_usd: float, tasa: int):
    """Doble de POST /account_transfers con la formula de CreateAccountTransfer: costo = from x TRM - to."""
    estado = {"usd": saldo_usd, "traslados": [], "costos": []}

    def create_transfer(payload: dict) -> dict:
        costo = max(0, round(payload["from_amount"] * tasa - payload["to_amount"]))
        estado["traslados"].append(payload)
        estado["costos"].append(costo)
        estado["usd"] -= payload["from_amount"]
        return {"ok": True, "created": True, "id": "1"}

    return estado, create_transfer


@pytest.mark.parametrize("email", CORREOS, ids=lambda e: e["id"])
def test_tcw_asc14_ca5_the_conversion_cost_equals_the_real_difference_and_usd_stays_positive(email):
    """ASC-14 CA5: el costo de conversion es la diferencia real (1.000 COP), no millones, y el saldo USD (100)
    queda en 30, no negativo."""
    estado, create_transfer = _api_falsa(saldo_usd=100.0, tasa=TASA)
    event = parse_email(email)
    result = handle_event(event, {**email, "id": email["id"]}, day=date(2026, 12, 17), create_transaction=lambda p: {},
                          create_transfer=create_transfer, get_income_sources=lambda: [])
    assert result["kind"] == "conversion" and result.get("created") is True
    assert estado["traslados"][0]["from_amount"] == 70.0 and estado["traslados"][0]["to_amount"] == 258000.0
    assert estado["costos"] == [ESPERADO["costo_real_cop"]]
    assert estado["usd"] == 30.0


def test_tcw_asc14_ca5_a_conversion_whose_dollars_exceed_its_pesos_is_never_sent_to_the_api():
    """ASC-14 CA5: 259.146 USD contra 258.000 COP es imposible (un peso leido como dolar): no se escribe el traslado,
    se pide revision, y no queda costo de conversion ni saldo USD negativo."""
    estado, create_transfer = _api_falsa(saldo_usd=100.0, tasa=TASA)
    revisiones = []
    event = CurrencyEvent("generic", "conversion", amount=259146.0, to_currency="COP", to_amount=258000.0)
    result = handle_event(event, {"id": "m-1", "subject": "s", "body": "b"}, day=date(2026, 12, 17),
                          create_transaction=lambda p: {}, create_transfer=create_transfer,
                          get_income_sources=lambda: [], ask_review=revisiones.append)
    assert estado["traslados"] == [] and estado["costos"] == [] and estado["usd"] == 100.0
    assert result["needs_review"] is True and result["created"] is False
    assert len(revisiones) == 1
