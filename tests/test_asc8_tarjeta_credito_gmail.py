"""ASC-8: la tarjeta de crédito como pasivo, desde la captura de Gmail (modo en tiempo real). Sin red, correos ficticios.

Contrato con la API (lo fija el plan de ASC-8 y lo cumple ascent-api):
  - Compra con tarjeta: POST /api/v1/transactions con payment_source "credit_card" y metadata.card_last4 (la
    terminación de 4 dígitos del correo; la API solo acepta metadata, no un campo suelto en la raíz). La API la asigna al pasivo de esa tarjeta; el agente NUNCA manda una cuenta de dinero, así
    "Principal" no se toca. Sin terminación en el correo queda pending (por revisar).
  - Pago de tarjeta ("Descuento Pago Tarjeta de Credito"): POST /api/v1/account_transfers con
    kind "credit_card_payment" (un traslado, no un gasto). El correo no dice a cuál tarjeta va: el agente no manda
    to_account_id ni from_account_id; la API decide con su heurística o lo deja por revisar.
  - Reversión ("Compra Reversada"): POST /api/v1/transaction_reversals con card_last4, amount y client_key.
Todo se resuelve con reglas de código: el LLM no participa (provider.calls == [])."""
from datetime import date

import pytest

import agents.gmail_push as gp
import services.transaction_rules as rules
from tests.gmail_fakes import FakeResponse, FakeWorld, ScriptedProvider

D1 = date(2026, 12, 3)
ACCOUNT = 7

COMPRA_7248 = {
    "id": "m-tc-compra-7248", "from": "Banco Ficticio <alertas@banco.test>", "subject": "Compra aprobada",
    "body": "Compra aprobada por $120.000 en TIENDA FICTICIA 456 con tu tarjeta de crédito terminada en 7248."}
COMPRA_1322 = {
    "id": "m-tc-compra-1322", "from": "Banco Ficticio <alertas@banco.test>", "subject": "Compra aprobada",
    "body": "Compra aprobada por $85.500 en RESTAURANTE FICTICIO 9 con tu tarjeta de crédito terminada en 1322."}
COMPRA_SIN_TERMINACION = {
    "id": "m-tc-compra-sin", "from": "Banco Ficticio <alertas@banco.test>", "subject": "Compra aprobada",
    "body": "Compra aprobada por $64.000 en TIENDA FICTICIA 789 con tu tarjeta de crédito."}
COMPRA_REVERSADA = {
    "id": "m-tc-reversa-7248", "from": "Banco Ficticio <alertas@banco.test>", "subject": "Compra Reversada",
    "body": "Compra Reversada por $120.000 en TIENDA FICTICIA 456 con tu tarjeta de crédito terminada en 7248."}
PAGO_TARJETA = {
    "id": "m-tc-pago", "from": "Banco Ficticio <alertas@banco.test>",
    "subject": "Descuento Pago Tarjeta de Credito",
    "body": "Descuento Pago Tarjeta de Credito por $1.450.000 desde tu cuenta de ahorros."}


class CardWorld(FakeWorld):
    """FakeWorld + los endpoints nuevos de ASC-8. transfer_status es lo que la API responde al traslado."""

    def __init__(self):
        super().__init__()
        self.transfer_status = "applied"

    def post(self, url, headers=None, json=None, timeout=None, **kw):
        if url.endswith("/api/v1/transaction_reversals"):
            self.post_calls.append((url, json))
            return FakeResponse(201, {"data": {"id": "r1", "attributes": {"created": True}}})
        answer = super().post(url, headers=headers, json=json, timeout=timeout, **kw)
        if url.endswith("/api/v1/account_transfers") and answer.status_code == 201:
            # Respuesta real de la API: aplicado y por revisar (needs_review, con el pendiente creado) son 201;
            # solo una repetición del mismo client_key responde 200.
            attrs = answer._payload["data"]["attributes"]
            attrs["status"] = self.transfer_status
            attrs["kind"] = "credit_card_payment"
            if self.transfer_status == "needs_review":
                attrs["transaction_id"] = answer._payload["data"]["id"]
        return answer

    def reversal_posts(self) -> list[dict]:
        return [p for (u, p) in self.post_calls if u.endswith("/api/v1/transaction_reversals")]


@pytest.fixture
def world(monkeypatch):
    w = CardWorld()
    monkeypatch.setattr(gp.httpx, "get", w.get)
    monkeypatch.setattr(gp.httpx, "post", w.post)
    for verbo in ("patch", "put", "delete"):
        monkeypatch.setattr(gp.httpx, verbo, w.forbid)
    return w


def _run(world, monkeypatch, *emails):
    world.emails_by_day = {D1: list(emails)}
    for e in emails:
        world.add_message(e)
    world.history_ids = [e["id"] for e in emails]
    provider = ScriptedProvider()
    monkeypatch.setattr(gp, "build_llm_provider", lambda: provider)
    monkeypatch.setattr(gp, "resolve_llm_model", lambda **_kw: "modelo-x")
    gp.run_gmail_push(ACCOUNT, "1")
    return provider


# ── CA1: la compra con tarjeta va al pasivo de esa tarjeta y no resta de "Principal" ────────────────────────────

@pytest.mark.parametrize("email, terminacion, monto", [(COMPRA_7248, "7248", 120000), (COMPRA_1322, "1322", 85500)])
def test_tcw_asc8_ca1_card_purchase_goes_to_that_cards_liability_and_not_to_principal(
        world, monkeypatch, email, terminacion, monto):
    """ASC-8 CA1: una compra nueva con tarjeta sube el pasivo de esa tarjeta y deja "Principal" igual (correo 7248 y 1322)."""
    provider = _run(world, monkeypatch, email)

    assert provider.calls == []                                   # regla de código, sin LLM
    [row] = world.created_rows()
    assert row["payment_source"] == "credit_card" and row["metadata"]["card_last4"] == terminacion
    assert "card_last4" not in row                                # no en la raíz: la API la ignoraría
    assert row["amount"] == monto and row["transaction_type"] == "expense" and row["date"] == D1.isoformat()
    assert row["source"] == "gmail" and row["metadata"]["source_event_id"] == email["id"]
    # "Principal" no se toca: el agente no manda ninguna cuenta de dinero ni un traslado.
    assert "financial_account_id" not in row and "account_id" not in row
    assert world.transfer_posts() == [] and world.reversal_posts() == []


def test_tcw_asc8_ca1_card_purchase_without_last_digits_stays_pending_for_review(world, monkeypatch):
    """ASC-8 CA1: sin terminación conocida la compra queda por revisar (pending) y no toca "Principal"."""
    _run(world, monkeypatch, COMPRA_SIN_TERMINACION)
    [row] = world.created_rows()
    assert row["payment_source"] == "credit_card" and row["status"] == "pending" and row["amount"] == 64000
    assert not row.get("card_last4") and not row["metadata"].get("card_last4") and "financial_account_id" not in row and "account_id" not in row


def test_tcw_asc8_ca1_card_purchase_replayed_creates_one_row(world, monkeypatch):
    """ASC-8 CA1: el mismo correo de compra, procesado dos veces, deja un solo movimiento (idempotente)."""
    _run(world, monkeypatch, COMPRA_7248)
    _run(world, monkeypatch, COMPRA_7248)
    assert len([t for t in world.transactions if t["attributes"]["source_event_id"] == COMPRA_7248["id"]]) == 1


# ── CA2: el pago de la tarjeta es un traslado, no un gasto ──────────────────────────────────────────────────────

def test_tcw_asc8_ca2_card_payment_email_is_a_transfer_not_an_expense(world, monkeypatch):
    """ASC-8 CA2: "Descuento Pago Tarjeta de Credito" baja Principal y el pasivo como traslado, sin crear gasto."""
    provider = _run(world, monkeypatch, PAGO_TARJETA)

    assert provider.calls == [] and world.created_rows() == []    # ningún gasto
    [transfer] = world.transfer_posts()
    assert transfer["kind"] == "credit_card_payment"
    assert transfer["from_amount"] == 1450000 and transfer["from_currency"] == "COP"
    assert transfer["date"] == D1.isoformat() and transfer["client_key"] == f"gmail:{PAGO_TARJETA['id']}"
    # El correo no dice la tarjeta: la API decide (heurística) o lo deja por revisar.
    assert "to_account_id" not in transfer and "from_account_id" not in transfer


def test_tcw_asc8_ca2_card_payment_replayed_is_the_same_transfer(world, monkeypatch):
    """ASC-8 CA2: el mismo correo de pago, procesado dos veces, no duplica el traslado (client_key)."""
    _run(world, monkeypatch, PAGO_TARJETA)
    _run(world, monkeypatch, PAGO_TARJETA)
    assert len(world.transfers) == 1 and world.created_rows() == []


def test_tcw_asc8_ca2_ambiguous_card_payment_is_flagged_for_review(world, monkeypatch):
    """ASC-8 CA2: si la API dice que el pago es ambiguo (needs_review), el agente avisa que hay que revisarlo."""
    world.transfer_status = "needs_review"
    _run(world, monkeypatch, PAGO_TARJETA)
    cards = [e for e in world.ui_events() if e["event_type"] == "show_card"]
    assert len(cards) == 1 and "revisar" in cards[0]["payload"]["body"].lower()
    assert "tarjeta" in cards[0]["payload"]["title"].lower()
    assert world.created_rows() == []


def test_tcw_asc8_ca2_applied_card_payment_asks_for_no_review(world, monkeypatch):
    """ASC-8 CA2: un pago que la API aplica sin ambigüedad no pide revisión."""
    _run(world, monkeypatch, PAGO_TARJETA)
    assert len(world.transfer_posts()) == 1
    assert [e for e in world.ui_events() if e["event_type"] == "show_card"] == []


def test_tcw_asc8_ca2_the_card_payment_guard_still_blocks_a_card_payment_as_expense(world):
    """ASC-8 CA2: create_transaction sigue rechazando un pago de tarjeta como gasto (no aparece como gasto)."""
    result = gp._build_tool_map(ACCOUNT)["create_transaction"](
        {"date": D1.isoformat(), "concept": "Pago Tarjeta de Crédito", "amount": 1450000,
         "transaction_type": "expense", "status": "confirmed", "metadata": {"source_event_id": "x"}})
    assert result == {"ok": True, "created": False, "ignored": True, "reason": "credit_card_payment"}
    assert world.post_calls == []


def test_tcw_asc8_ca2_the_llm_rules_no_longer_say_to_ignore_the_card_payment():
    """ASC-8 CA2: las reglas de captura dicen traslado (no "ignorar") para el pago de la tarjeta."""
    texto = rules.CREDIT_CARD_RULES
    assert "traslado" in texto.lower() and "→ ignorar" not in texto


# ── Reversión ───────────────────────────────────────────────────────────────────────────────────────────────────

def test_tcw_asc8_reversal_email_calls_the_reversal_path_and_creates_no_expense(world, monkeypatch):
    """ASC-8 Reversión: "Compra Reversada" baja el pasivo y anula el gasto por el camino de reversa, sin gasto nuevo."""
    provider = _run(world, monkeypatch, COMPRA_REVERSADA)

    assert provider.calls == [] and world.created_rows() == [] and world.transfer_posts() == []
    [reversal] = world.reversal_posts()
    assert reversal["card_last4"] == "7248" and reversal["amount"] == 120000
    assert reversal["date"] == D1.isoformat() and reversal["client_key"] == f"gmail:{COMPRA_REVERSADA['id']}"
    assert reversal["source"] == "gmail"
