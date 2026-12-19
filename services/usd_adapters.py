"""ASC-6: lectura de correos en dólares, un adaptador por proveedor más uno genérico.

Cada adaptador recibe el correo ya extraído ({"from", "subject", "body"}) y devuelve un CurrencyEvent o None
(None = no es suyo: sigue el camino de siempre, el LLM). El orden importa: primero los de proveedor (por
dominio del remitente), al final el genérico.

Tipos de evento:
  - income:     llegó plata en USD (ingreso en la cuenta USD; la API calcula el equivalente en COP con la TRM).
  - expense:    compra en USD con la tarjeta de la cuenta USD.
  - conversion: USD → COP (monetización, retiro a un banco colombiano). Es un TRASLADO entre cuentas propias,
                nunca un ingreso. to_amount es lo que entró en COP, si el correo lo dice.
  - ignore:     correo del proveedor sin movimiento (bienvenida, verificación, publicidad).

Cómo agregar el adaptador de un proveedor nuevo (cuando llegue su primer correo real):
  1. Crear una función `_mi_proveedor(email) -> CurrencyEvent | None` que primero compruebe el dominio del
     remitente (`_sender_domain(email)`), igual que `_arq`.
  2. Escribir las expresiones con el asunto/cuerpo REAL (copiar la forma, nunca datos reales a los tests:
     los fixtures de tests/gmail_fakes.py son ficticios).
  3. Registrarla en ADAPTERS antes de `_generic`.
  4. Agregar fixtures y casos en tests/test_usd_adapters.py (incluido un "ignore" para su publicidad).
  5. Agregar el dominio a bank_senders de la cuenta (configuración en producción).
"""

from __future__ import annotations

import html
import re
from dataclasses import dataclass
from email.utils import parseaddr
from typing import Callable


@dataclass(frozen=True)
class CurrencyEvent:
    adapter: str
    kind: str                       # income | expense | conversion | ignore
    currency: str = "USD"
    amount: float | None = None     # en `currency`
    counterparty: str | None = None
    to_currency: str | None = None
    to_amount: float | None = None  # solo conversion: lo que entró en to_currency


# ── Utilidades ────────────────────────────────────────────────────────────────

_NUM = r"\d[\d.,]*\d|\d"
_USD_BEFORE = re.compile(rf"(?:US\$|U\$S|USD|US\s*dollars?)\s*\$?\s*({_NUM})", re.IGNORECASE)
_USD_AFTER = re.compile(rf"({_NUM})\s*(?:USD|US\$|d[óo]lares|dollars)\b", re.IGNORECASE)
_COP_BEFORE = re.compile(rf"(?:COP|COL\$)\s*\$?\s*({_NUM})", re.IGNORECASE)
_COP_AFTER = re.compile(rf"({_NUM})\s*(?:COP|pesos)\b", re.IGNORECASE)
# "$6.500.000" sin moneda explícita: solo se usa para el lado COP de una conversión y con 4+ cifras enteras.
_PESO_SIGN = re.compile(r"(?<![A-Z$])\$\s*(\d{1,3}(?:\.\d{3}){1,}(?:,\d{1,2})?)")


def parse_amount(raw: str) -> float | None:
    """'1,700.50' y '1.700,50' → 1700.5; '1.700' y '1,700' → 1700 (un solo separador seguido de 3 cifras
    es de miles); '17.5' → 17.5."""
    s = (raw or "").strip()
    if not s:
        return None
    if "," in s and "." in s:
        decimal = "," if s.rfind(",") > s.rfind(".") else "."
        thousands = "." if decimal == "," else ","
        s = s.replace(thousands, "").replace(decimal, ".")
    elif "," in s or "." in s:
        sep = "," if "," in s else "."
        parts = s.split(sep)
        if len(parts) > 2 or len(parts[-1]) == 3:
            s = s.replace(sep, "")
        else:
            s = s.replace(sep, ".")
    try:
        return float(s)
    except ValueError:
        return None


def _text(email: dict) -> str:
    return html.unescape(f"{email.get('subject', '')}\n{email.get('body', '')}")


def _sender_domain(email: dict) -> str:
    _name, addr = parseaddr(html.unescape(email.get("from") or ""))
    return addr.rsplit("@", 1)[1].lower() if "@" in addr else ""


# ASC-14: una tasa de cambio citada ("Tasa: USD 3.700,00", "COP 3,700.00 per USD") no es un monto enviado ni recibido.
# Regla general por contexto (sin patrones de proveedor): la palabra de tasa justo antes del número, en la misma frase,
# o "por/per USD" justo después.
_RATE_BEFORE = re.compile(r"(?:tasa|rate|trm|cotizaci[óo]n|tipo\s+de\s+cambio)[^\d\n.,;:]{0,30}:?\s*$", re.IGNORECASE)
_RATE_AFTER = re.compile(r"\s*(?:per|por|/|x)\s*(?:1\s*)?(?:USD|US\$|d[óo]lar|dollar)", re.IGNORECASE)


def _is_quoted_rate(text: str, match: re.Match) -> bool:
    return bool(_RATE_BEFORE.search(text[max(0, match.start() - 45):match.start()])
                or _RATE_AFTER.match(text, match.end()))


def _first(patterns, text: str) -> float | None:
    for pattern in patterns:
        for match in pattern.finditer(text):
            if _is_quoted_rate(text, match):
                continue
            value = parse_amount(match.group(1))
            if value:
                return value
    return None


def usd_amount(text: str) -> float | None:
    return _first((_USD_BEFORE, _USD_AFTER), text)


def cop_amount(text: str) -> float | None:
    return _first((_COP_BEFORE, _COP_AFTER, _PESO_SIGN), text)


def _clean_party(raw: str) -> str:
    party = re.split(r"\s*(?:\.\s|\.$|\n|,\s|\bon\b|\bel\b|\bwas\b|\bfue\b)", raw.strip(), maxsplit=1)[0]
    return re.sub(r"\s+", " ", party).strip(" .")


# Un anuncio ("va en camino", "llegará el 15") no es un hecho: solo la confirmación de llegada crea un ingreso.
# Regla general (sin patrones de proveedor); aplica solo al ingreso, no a conversión/retiro.
_FUTURE_OR_IN_TRANSIT = re.compile(
    r"on\s+(?:the|its|their)\s+way|in\s+transit|(?:is|are)\s+(?:scheduled|arriving)|scheduled\s+for"
    r"|will\s+be\s+(?:deposited|sent|transferred)|expected\s+to\s+arrive|estimated\s+arrival"
    r"|(?:will|should)\s+(?:arrive|be\s+credited)|(?:once|until)\s+the\s+(?:transfer|payment)\s+clears"
    r"|pending\s+(?:credit|clearing)"
    r"|(?:en|va\s+en)\s+camino|en\s+tr[áa]nsito|llegar[áa]|llegar[íi]a|est[áa]\s+programad[oa]|ser[áa]\s+acreditad"
    r"|pendiente\s+de\s+acreditaci[óo]n|fecha\s+estimada|se\s+acreditar[áa]",
    re.IGNORECASE)


def is_future_or_in_transit(text: str) -> bool:
    return bool(_FUTURE_OR_IN_TRANSIT.search(text))


# ── ARQ (cuenta en USD de Daniel; remitente @arqfinance.com) ──────────────────

ARQ_DOMAIN = "arqfinance.com"
_ARQ_INCOME = re.compile(
    rf"(?:you\s+received|recibiste)\s+(?:US\$\s*)?({_NUM})\s*(?:USD|US\$|d[óo]lares)?\s+(?:from|de)\s+([^\n]+)",
    re.IGNORECASE)
# Tentativos: aún no llega un correo real de conversión ni de compra con tarjeta (ver el PR de ASC-6).
_ARQ_CONVERSION = re.compile(r"\bconver(?:ted|tiste|sion|si[óo]n)\b|\bwithdraw(?:al|n)?\b|\bretiro\b|\bexchang"
                             r"|\bmonetiz", re.IGNORECASE)
_ARQ_CARD = re.compile(rf"(?:card\s+)?(?:purchase|compra)\s+(?:of|por|de)\s+(?:US\$\s*)?({_NUM})\s*(?:USD|US\$)?"
                       r"\s+(?:at|en)\s+([^\n]+)", re.IGNORECASE)
_ARQ_MARKETING = re.compile(
    r"verif(?:y|ica)|welcome|bienvenid|account\s+details|cuenta\s+est[aá]\s+lista|recarga\s+tu\s+cuenta"
    r"|start\s+earning|earn\s+\d|refer|invit|referid|promo",
    re.IGNORECASE)


def _arq(email: dict) -> CurrencyEvent | None:
    if _sender_domain(email) != ARQ_DOMAIN:
        return None
    text = _text(email)
    if (m := _ARQ_INCOME.search(text)) and (amount := parse_amount(m.group(1))):
        if is_future_or_in_transit(text):
            return None  # anuncio, no hecho: lo decide el LLM
        return CurrencyEvent("arq", "income", amount=amount, counterparty=_clean_party(m.group(2)))
    if _ARQ_CONVERSION.search(text) and (amount := usd_amount(text)):
        return CurrencyEvent("arq", "conversion", amount=amount, to_currency="COP", to_amount=cop_amount(text))
    if (m := _ARQ_CARD.search(text)) and (amount := parse_amount(m.group(1))):
        return CurrencyEvent("arq", "expense", amount=amount, counterparty=_clean_party(m.group(2)))
    if _ARQ_MARKETING.search(text) or usd_amount(text) is None:
        return CurrencyEvent("arq", "ignore")
    return None  # ARQ con un monto en una forma desconocida: lo decide el LLM (que ya sabe de currency=USD)


# ── Genérico: cualquier banco que mencione un monto en USD ────────────────────

_GENERIC_CONVERSION = re.compile(r"monetizaci[óo]n|monetizad|conversi[óo]n\s+de\s+divisas|venta\s+de\s+divisas"
                                 r"|reintegro\s+de\s+divisas|currency\s+conversion|converted", re.IGNORECASE)
_GENERIC_INCOME = re.compile(r"recibiste|recibido|abono|giro\s+(?:recibido|del\s+exterior)|you\s+received"
                             r"|payment\s+received|te\s+enviaron", re.IGNORECASE)
_GENERIC_PAYER = re.compile(r"\b(?:de|from)\s+([A-ZÁÉÍÓÚÑ0-9&][A-ZÁÉÍÓÚÑ0-9&.\- ]{2,})")


def _generic(email: dict) -> CurrencyEvent | None:
    text = _text(email)
    amount = usd_amount(text)
    if amount is None:
        return None
    if _GENERIC_CONVERSION.search(text):
        return CurrencyEvent("generic", "conversion", amount=amount, to_currency="COP", to_amount=cop_amount(text))
    if _GENERIC_INCOME.search(text):
        if is_future_or_in_transit(text):
            return None  # anuncio, no hecho: lo decide el LLM
        payer = _GENERIC_PAYER.search(text)
        return CurrencyEvent("generic", "income", amount=amount,
                             counterparty=_clean_party(payer.group(1)) if payer else None)
    return None  # compras con tarjeta colombiana en USD, etc.: el LLM, como siempre


ADAPTERS: list[Callable[[dict], CurrencyEvent | None]] = [_arq, _generic]


def parse_email(email: dict) -> CurrencyEvent | None:
    for adapter in ADAPTERS:
        event = adapter(email)
        if event is not None:
            # Lugar compartido de la abstención: un ingreso anunciado (futuro/tránsito) no es un hecho.
            if event.kind == "income" and is_future_or_in_transit(_text(email)):
                return None
            return event
    return None
