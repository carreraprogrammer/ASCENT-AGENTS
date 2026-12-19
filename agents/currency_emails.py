"""ASC-6: qué hacer con un correo que un adaptador de moneda (services/usd_adapters.py) reconoció.

Determinista, sin LLM. Lo usan el modo en tiempo real (gmail_push), el backfill con LLM (gmail_backfill) y la
oficina (gmail_office), cada uno con su create_transaction (la herramienta real, el registrador de --dry-run o
la envoltura guarded_create del backfill) y su create_transfer.

  - income:     transacción income en USD (amount en dólares; la API guarda el equivalente en COP con la TRM).
                Si el pagador coincide por nombre con una fuente de ingreso declarada (la de GEM, en USD o la
                provisional en COP), entra confirmed y ligada a esa fuente, como la quincena. Si no, pending.
  - expense:    gasto en USD, pending: falta la clasificación.
  - conversion: traslado USD → cuenta por defecto (POST /account_transfers, idempotente por client_key
                "gmail:<id>"). Nunca ingreso. Si el correo no dice cuántos pesos entraron, no se adivina:
                se pide a Daniel que lo registre (tarjeta en la app) y no se escribe nada.
"""

from __future__ import annotations

import logging
import re
import unicodedata
from datetime import date
from typing import Callable

from services.usd_adapters import CurrencyEvent

logger = logging.getLogger(__name__)

MAX_RAW = 1500
_STOPWORDS = {"llc", "inc", "sas", "s.a.s", "ltd", "corp", "co", "the", "and", "y", "de", "sa"}


def _token_list(value: str) -> list[str]:
    text = unicodedata.normalize("NFKD", (value or "").lower()).encode("ascii", "ignore").decode()
    return [t for t in re.split(r"[^a-z0-9]+", text) if len(t) >= 3 and t not in _STOPWORDS]


def match_income_source(counterparty: str | None, sources: list[dict]) -> dict | None:
    """La fuente de ingreso activa cuyo nombre coincide con el pagador: su primera palabra significativa
    está en el pagador y comparten al menos la mitad de las palabras de la fuente. Moneda indiferente:
    sirve la de GEM en USD y la provisional en COP. Si hay más de una candidata, ninguna."""
    payer = set(_token_list(counterparty or ""))
    if not payer:
        return None
    hits = []
    for row in sources or []:
        attrs = row.get("attributes", row)
        if attrs.get("active") is False:
            continue
        name_tokens = _token_list(attrs.get("name") or "")
        if not name_tokens or name_tokens[0] not in payer:
            continue
        if len(set(name_tokens) & payer) * 2 >= len(set(name_tokens)):
            hits.append(row)
    return hits[0] if len(hits) == 1 else None


def _amount(value: float):
    return int(value) if float(value).is_integer() else round(float(value), 2)


def _metadata(email: dict, event: CurrencyEvent) -> dict:
    return {
        "source_event_id": email["id"],
        "raw_text": (email.get("body") or "")[:MAX_RAW],
        "subject": email.get("subject", ""),
        "currency_rule": event.adapter,
    }


def build_transaction(event: CurrencyEvent, email: dict, day: date, income_sources: list[dict]) -> dict:
    meta = _metadata(email, event)
    if event.kind == "income":
        source = match_income_source(event.counterparty, income_sources)
        txn = {
            "date": day.isoformat(),
            "concept": f"Pago de {event.counterparty}" if event.counterparty else "Ingreso en USD",
            "amount": _amount(event.amount),
            "currency": event.currency,
            "transaction_type": "income",
            "status": "pending",
            "source": "gmail",
            "metadata": meta,
        }
        if source is not None:
            txn["status"] = "confirmed"
            txn["income_source_id"] = int(source["id"])
            txn["subcategory_code"] = "salario"
            meta["auto_confirmed_reason"] = "income_source_match"
        return txn
    return {  # expense
        "date": day.isoformat(),
        "concept": event.counterparty or "Compra en USD",
        "amount": _amount(event.amount),
        "currency": event.currency,
        "transaction_type": "expense",
        "status": "pending",
        "payment_source": "debit",
        "source": "gmail",
        "metadata": meta,
    }


def build_transfer(event: CurrencyEvent, email: dict, day: date) -> dict:
    payload = {
        "from_currency": event.currency,
        "from_amount": float(event.amount),
        "date": day.isoformat(),
        "description": "Conversión de divisas (Gmail)",
        "client_key": f"gmail:{email['id']}",
    }
    if event.to_amount is not None:
        payload["to_amount"] = float(event.to_amount)
    return payload


def handle_event(event: CurrencyEvent, email: dict, *, day: date,
                 create_transaction: Callable[[dict], dict],
                 create_transfer: Callable[[dict], dict],
                 get_income_sources: Callable[[], list[dict]],
                 ask_review: Callable[[dict], None] | None = None) -> dict:
    """Aplica el evento. Devuelve {"kind", ...resultado de la herramienta}; needs_review=True si no se
    escribió nada porque falta un dato (conversión sin monto en pesos)."""
    if event.kind in ("income", "expense"):
        sources = get_income_sources() if event.kind == "income" else []
        res = create_transaction(build_transaction(event, email, day, sources))
        return {"kind": event.kind, **res}
    if event.kind == "conversion":
        if event.to_amount is None:
            if ask_review:
                ask_review({
                    "title": "Conversión de dólares sin monto en pesos",
                    "body": (f"Llegó una conversión de {_amount(event.amount)} USD, pero el correo no dice cuántos "
                             "pesos entraron. Regístrala como traslado entre tus cuentas con los dos montos."),
                    "tone": "warning",
                })
            return {"kind": "conversion", "ok": True, "created": False, "needs_review": True}
        if event.currency == "USD" and float(event.amount) >= float(event.to_amount):
            # ASC-14: un dólar vale más de un peso; unos dólares >= los pesos es un monto mal leído. No se envía
            # a la API (crearía un costo de conversión enorme y dejaría la cuenta USD negativa).
            if ask_review:
                ask_review({
                    "title": "Conversión de dólares con montos incoherentes",
                    "body": (f"Llegó una conversión de {_amount(event.amount)} USD a {_amount(event.to_amount)} COP, "
                             "pero los dólares no pueden ser más que los pesos. Regístrala como traslado entre tus "
                             "cuentas con los dos montos correctos."),
                    "tone": "warning",
                })
            return {"kind": "conversion", "ok": True, "created": False, "needs_review": True}
        res = create_transfer(build_transfer(event, email, day))
        return {"kind": "conversion", "transfer": True, **res}
    return {"kind": event.kind, "ok": True, "created": False, "ignored": True}
