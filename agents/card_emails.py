"""ASC-8: correos de la tarjeta de crédito, resueltos con reglas de código (sin LLM).

  compra           "Compra aprobada ... tarjeta de crédito terminada en 7248"  → POST /api/v1/transactions con
                   payment_source "credit_card" y metadata.card_last4. La API la asigna al pasivo de esa tarjeta; el agente no
                   manda cuenta de dinero, así que "Principal" no se toca. Sin terminación queda pending.
  pago             "Descuento Pago Tarjeta de Credito"  → POST /api/v1/account_transfers (kind credit_card_payment).
                   El correo no dice a cuál tarjeta va: la API decide y responde applied o needs_review.
  reversión        "Compra Reversada"  → POST /api/v1/transaction_reversals (baja el pasivo y anula el gasto).
"""
import re
from dataclasses import dataclass
from datetime import date
from typing import Callable

from services.transaction_rules import CARD_PAYMENT_RE

_AMOUNT_RE = re.compile(r"\$\s*(\d[\d.,]*)")
_LAST4_RE = re.compile(r"(?:terminad[ao]\s+en|terminaci[oó]n|\*{2,}|xxxx)\s*(\d{4})\b", re.IGNORECASE)
_MERCHANT_RE = re.compile(r"\ben\s+(.+?)\s+con\s+(?:tu|su|la)\s+tarjeta", re.IGNORECASE)
_REVERSAL_RE = re.compile(r"compra\s+reversada", re.IGNORECASE)
_PURCHASE_RE = re.compile(r"compra.*tarjeta\s+de\s+cr[eé]dito|tarjeta\s+de\s+cr[eé]dito.*compra", re.IGNORECASE)


@dataclass
class CardEvent:
    kind: str                 # purchase | payment | reversal
    amount: int
    last4: str | None = None
    merchant: str | None = None


def _amount(text: str) -> int | None:
    found = _AMOUNT_RE.search(text)
    if not found:
        return None
    digits = re.sub(r"[.,]\d{1,2}$", "", found.group(1).rstrip(".,"))
    digits = re.sub(r"\D", "", digits)
    return int(digits) if digits else None


def parse_card_email(email: dict) -> CardEvent | None:
    """El evento de tarjeta de un correo, o None si no es de tarjeta de crédito o no trae monto."""
    subject, body = str(email.get("subject", "")), str(email.get("body", ""))
    text = f"{subject} {body}"
    if _REVERSAL_RE.search(text):
        kind = "reversal"
    elif _PURCHASE_RE.search(text):
        kind = "purchase"
    elif CARD_PAYMENT_RE.search(text):
        kind = "payment"
    else:
        return None
    amount = _amount(body) or _amount(subject)
    if not amount:
        return None
    last4 = _LAST4_RE.search(text)
    merchant = _MERCHANT_RE.search(body)
    return CardEvent(kind, amount, last4.group(1) if last4 else None, merchant.group(1).strip() if merchant else None)


def handle_card_event(event: CardEvent, email: dict, *, day: date, create_transaction: Callable[[dict], dict],
                      create_transfer: Callable[[dict], dict], create_reversal: Callable[[dict], dict],
                      ask_review: Callable[[dict], None] | None = None) -> dict:
    """Aplica el evento por el camino que le toca. needs_review=True si la API no pudo resolverlo sola."""
    key = f"gmail:{email['id']}"

    def review(title: str, body: str) -> None:
        if ask_review:
            ask_review({"title": title, "body": body, "tone": "warning"})

    if event.kind == "purchase":
        payload = {"date": day.isoformat(), "concept": event.merchant or "Compra con tarjeta de crédito",
                   "amount": event.amount, "transaction_type": "expense", "payment_source": "credit_card",
                   "status": "confirmed" if event.last4 else "pending", "source": "gmail",
                   "metadata": {"source_event_id": email["id"], "subject": email.get("subject")}}
        if event.last4:
            payload["metadata"]["card_last4"] = event.last4
        res = create_transaction(payload)
        if res.get("created") and not event.last4:
            review("Compra con tarjeta sin terminación",
                   "El correo no dice qué tarjeta se usó: hay que revisar la compra y asignarla a su tarjeta.")
        return {"kind": "purchase", **res}

    if event.kind == "payment":
        res = create_transfer({"kind": "credit_card_payment", "from_amount": event.amount, "from_currency": "COP",
                               "date": day.isoformat(), "description": "Pago de tarjeta de crédito",
                               "client_key": key})
        needs_review = res.get("status") == "needs_review"
        if needs_review and res.get("created"):
            review("Pago de tarjeta por revisar",
                   "El pago de la tarjeta puede ser de más de una tarjeta: hay que revisar a cuál corresponde. "
                   "No se movió ningún saldo.")
        return {"kind": "payment", "needs_review": needs_review, **res}

    res = create_reversal({"card_last4": event.last4, "amount": event.amount, "date": day.isoformat(),
                           "client_key": key, "source": "gmail"})
    if not res.get("ok"):
        review("Reversión de compra por revisar",
               "Llegó una compra reversada que no pude aplicar a una compra de tu tarjeta: hay que revisarla.")
    return {"kind": "reversal", "needs_review": not res.get("ok"), **res}
