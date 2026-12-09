"""ASC-10 (adición): los dos patrones de pago de la tarjeta (abono suelto y pago del corte) los decide la API.

El agente solo manda el monto, la fecha y la llave de idempotencia de "Descuento Pago Tarjeta de Credito": nunca la
tarjeta, el patrón ni una heurística propia (la de ASC-8, "monto y día de débito con tres días de margen", pasa a la
API). Sin LLM y con correos ficticios."""
import pytest

import services.transaction_rules as rules
from tests.test_asc8_tarjeta_credito_gmail import (CardWorld, PAGO_TARJETA, _run, world)  # noqa: F401 (fixture world)

CLAVES_DEL_TRASLADO = {"kind", "from_amount", "from_currency", "date", "description", "client_key"}


def pago(id_, monto, extra=""):
    return {"id": id_, "from": "Banco Ficticio <alertas@banco.test>", "subject": "Descuento Pago Tarjeta de Credito",
            "body": f"Descuento Pago Tarjeta de Credito por ${monto} desde tu cuenta de ahorros.{extra}"}


def test_tcw_asc10_adicional_the_payment_post_carries_no_card_and_no_pattern(world, monkeypatch):  # noqa: F811
    """ASC-10 adicional: el traslado trae solo kind, monto, fecha, descripción y client_key; la API decide tarjeta y patrón."""
    provider = _run(world, monkeypatch, PAGO_TARJETA)
    [transfer] = world.transfer_posts()
    assert set(transfer) == CLAVES_DEL_TRASLADO
    assert provider.calls == [] and world.created_rows() == []


def test_tcw_asc10_adicional_a_terminacion_in_the_payment_email_is_not_forwarded_as_the_card(world, monkeypatch):  # noqa: F811
    """ASC-10 adicional: aunque el correo nombre una terminación, el agente no decide la tarjeta: no manda tarjeta ni cuenta."""
    _run(world, monkeypatch, pago("m-pago-con-terminacion", "300.000", " Tarjeta terminada en 7248."))
    [transfer] = world.transfer_posts()
    assert set(transfer) == CLAVES_DEL_TRASLADO and transfer["from_amount"] == 300000
    assert "card_last4" not in transfer and "metadata" not in transfer


def test_tcw_asc10_adicional_several_loose_payments_in_one_day_are_each_their_own_transfer(world, monkeypatch):  # noqa: F811
    """ASC-10 adicional: tres abonos en un día (patrón A) son tres traslados con su monto y su llave; el agente no los suma ni los agrupa."""
    correos = [pago("m-abono-1", "120.000"), pago("m-abono-2", "85.500"), pago("m-abono-3", "64.000")]
    _run(world, monkeypatch, *correos)
    traslados = world.transfer_posts()
    assert sorted(t["from_amount"] for t in traslados) == [64000, 85500, 120000]
    assert sorted(t["client_key"] for t in traslados) == [f"gmail:{c['id']}" for c in correos]
    assert all(set(t) == CLAVES_DEL_TRASLADO for t in traslados) and world.created_rows() == []


def test_tcw_asc10_adicional_a_payment_on_the_cut_day_next_to_a_loose_one_keeps_both_as_transfers(world, monkeypatch):  # noqa: F811
    """ASC-10 adicional: abono suelto y pago del corte el mismo día: dos traslados distintos, ninguno como gasto."""
    _run(world, monkeypatch, pago("m-abono-corte", "120.000"), pago("m-pago-corte", "1.450.000"))
    assert sorted(t["from_amount"] for t in world.transfer_posts()) == [120000, 1450000]
    assert world.created_rows() == []


def test_tcw_asc10_adicional_an_ambiguous_payment_is_left_for_review_without_an_expense(world, monkeypatch):  # noqa: F811
    """ASC-10 adicional: si la API responde needs_review (dos tarjetas con compras iguales o sin coincidencia) el agente avisa y no crea gasto."""
    world.transfer_status = "needs_review"
    _run(world, monkeypatch, pago("m-pago-ambiguo", "120.000"))
    avisos = [e for e in world.ui_events() if e["event_type"] == "show_card"]
    assert len(avisos) == 1 and "revisar" in avisos[0]["payload"]["body"].lower()
    assert world.created_rows() == [] and len(world.transfer_posts()) == 1


def test_tcw_asc10_adicional_the_card_payment_rules_say_the_api_decides_card_and_pattern():
    """ASC-10 adicional: las reglas de pago de tarjeta dicen que la API decide tarjeta y patrón (abono suelto o pago del corte)."""
    reglas = rules.CREDIT_CARD_RULES.lower()
    assert "abono suelto" in reglas and "pago del corte" in reglas
    assert "la api decide" in reglas and "por revisar" in reglas
    assert "débito automático" not in reglas and "debito automatico" not in reglas


def test_tcw_asc10_adicional_the_rules_keep_every_card_payment_out_of_expenses():
    """ASC-10 adicional: ni el abono suelto ni el pago del corte son gasto del mes; solo los intereses van a costos financieros, y lo registra la API."""
    reglas = rules.CREDIT_CARD_RULES.lower()
    assert "nunca gasto" in reglas or "no es un gasto" in reglas
    assert "costos financieros" in reglas
    assert "no decidas" in reglas or "el agente no decide" in reglas
