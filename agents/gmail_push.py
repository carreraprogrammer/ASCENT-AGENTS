"""
agents/gmail_push.py — Procesador de notificaciones push de Gmail en tiempo real.

Flujo:
  1. Rails recibe el webhook de Pub/Sub y llama POST /agents/gmail-push
  2. Este agente obtiene el token de Gmail desde Rails
  3. Consulta Gmail History API para obtener solo los mensajes nuevos desde el último historyId
  4. Para cada mensaje nuevo, extrae el contenido y lo pasa al LLM
  5. El LLM decide si es financiero y crea la transacción via create_transaction

El análisis nocturno continúa como safety net — cualquier correo perdido aquí lo captura el nocturno.
source_event_id = Gmail message ID garantiza que nunca se creen duplicados.
"""

import base64
import html
import logging
import re
from datetime import date, datetime, timezone, timedelta

import httpx

from adapters.rails_http import BASE_URL as API_BASE_URL, build_auth_headers
from agents.card_emails import parse_card_email
from services.llm_factory import build_llm_provider, resolve_llm_model
from services.usd_adapters import parse_email as parse_currency_email
from services.transaction_rules import (
    TRANSACTION_CREATION_RULES,
    normalize_categories,
    quick_category_buttons,
    should_force_pending,
    transaction_guard_reason,
)

logger = logging.getLogger(__name__)

COLOMBIA_TZ = timezone(timedelta(hours=-5))

GMAIL_HISTORY_URL = "https://gmail.googleapis.com/gmail/v1/users/me/history"
GMAIL_MESSAGE_URL = "https://gmail.googleapis.com/gmail/v1/users/me/messages/{}"


def _months_covered(date_from: str, date_to: str) -> list[tuple[int, int]]:
    """(mes, año) de cada mes entre date_from y date_to (YYYY-MM-DD); sin fechas, el mes actual."""
    try:
        start = date.fromisoformat(date_from) if date_from else None
        end = date.fromisoformat(date_to) if date_to else None
    except ValueError:
        start = end = None
    start = start or end or date.today()
    end = end or start
    if end < start:
        start, end = end, start
    out: list[tuple[int, int]] = []
    y, m = start.year, start.month
    while (y, m) <= (end.year, end.month) and len(out) < 24:
        out.append((m, y))
        y, m = (y + 1, 1) if m == 12 else (y, m + 1)
    return out


def _get_header(payload: dict, name: str) -> str:
    for h in payload.get("headers", []):
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _decode_body_data(data: str) -> str:
    if not data:
        return ""

    try:
        padding = "=" * (-len(data) % 4)
        return base64.urlsafe_b64decode(data + padding).decode("utf-8", errors="ignore")
    except Exception:
        return ""


def _html_to_text(raw: str) -> str:
    raw = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", raw)
    raw = re.sub(r"(?i)<br\s*/?>", "\n", raw)
    raw = re.sub(r"(?i)</(p|div|tr|li|table|h[1-6])>", "\n", raw)
    raw = re.sub(r"<[^>]+>", " ", raw)
    return html.unescape(raw)


def _extract_part(part: dict) -> str:
    mime = part.get("mimeType", "")
    body = part.get("body", {})
    data = body.get("data", "")
    parts = part.get("parts", [])

    if mime == "text/plain" and data:
        return _decode_body_data(data)
    if mime == "text/html" and data:
        return _html_to_text(_decode_body_data(data))
    if parts:
        plain_parts = []
        fallback_parts = []
        for p in parts:
            text = _extract_part(p)
            if not text:
                continue
            if p.get("mimeType") == "text/plain":
                plain_parts.append(text)
            else:
                fallback_parts.append(text)
        return "\n".join(plain_parts or fallback_parts)
    return ""


def _fetch_new_messages(access_token: str, start_history_id: str) -> list[dict]:
    """Usa la History API para obtener solo los message IDs agregados desde start_history_id."""
    headers = {"Authorization": f"Bearer {access_token}"}
    try:
        resp = httpx.get(
            GMAIL_HISTORY_URL,
            headers=headers,
            params={"startHistoryId": start_history_id, "historyTypes": "messageAdded"},
            timeout=15,
        )
        if resp.status_code == 404:
            logger.warning("[GmailPush] historyId %s inválido o expirado", start_history_id)
            return []
        resp.raise_for_status()
        history = resp.json().get("history", [])
    except Exception as e:
        logger.error("[GmailPush] History API error: %s", e)
        return []

    # Extraer IDs únicos de mensajes agregados
    seen = set()
    message_ids = []
    for record in history:
        for msg in record.get("messagesAdded", []):
            mid = msg.get("message", {}).get("id")
            if mid and mid not in seen:
                seen.add(mid)
                message_ids.append(mid)

    return message_ids


def _fetch_message(access_token: str, message_id: str) -> dict | None:
    headers = {"Authorization": f"Bearer {access_token}"}
    try:
        resp = httpx.get(
            GMAIL_MESSAGE_URL.format(message_id),
            headers=headers,
            params={"format": "full"},
            timeout=15,
        )
        resp.raise_for_status()
        data = resp.json()
        payload = data.get("payload", {})

        from_raw = _get_header(payload, "From")
        subject  = _get_header(payload, "Subject")
        snippet  = data.get("snippet", "")
        raw      = _extract_part(payload)
        raw      = raw or snippet
        raw      = re.sub(r"\s+", " ", raw).strip()[:3000]

        if not raw:
            return None

        msg = {"id": message_id, "from": from_raw, "subject": subject, "body": raw}
        if data.get("internalDate"):
            # ASC-6: día de llegada (hora de Colombia), para fechar los movimientos de los adaptadores de moneda.
            # No se llama "day": esa clave es solo del backfill y cambia el mensaje del LLM.
            ms = int(data["internalDate"])
            msg["received_on"] = datetime.fromtimestamp(ms / 1000, COLOMBIA_TZ).date().isoformat()
        return msg
    except Exception as e:
        logger.warning("[GmailPush] fetch message %s error: %s", message_id, e)
        return None


def _email_text(email: dict) -> str:
    return " ".join(
        str(email.get(key, ""))
        for key in ("from", "subject", "body")
    )


def _should_ignore_email(email: dict) -> tuple[bool, str | None]:
    event = parse_currency_email(email)
    if event is not None and event.kind == "ignore":  # ASC-6: correo del proveedor sin movimiento
        return True, "currency_provider_non_transactional"
    reason = transaction_guard_reason(_email_text(email))
    return bool(reason), reason


def _force_pending_email(email: dict) -> bool:
    return should_force_pending(_email_text(email))


def _fetch_day_transactions(account_id: int, day: date | None = None,
                            month_rows: list[dict] | None = None) -> list[dict]:
    """Transacciones ya registradas en `day` (hoy si no se pasa) — contexto para que el agente
    NO duplique un mismo pago que llega en dos correos distintos (ej: notificación del banco +
    confirmación del operador/PSE) con remitentes o textos diferentes.

    month_rows: filas JSON:API del mes ya traídas por quien llama (el backfill las pagina completas);
    sin ellas se consulta la primera página del mes, como siempre hizo el modo en tiempo real."""
    from agents.nightly import _flatten_transaction

    target = day or datetime.now(COLOMBIA_TZ).date()
    rows = month_rows
    if rows is None:
        try:
            resp = httpx.get(
                f"{API_BASE_URL}/api/v1/transactions",
                headers=build_auth_headers(str(account_id)),
                params={"month": target.month, "year": target.year, "page": 1, "per_page": 100},
                timeout=15,
            )
            resp.raise_for_status()
            rows = resp.json().get("data", [])
        except Exception as e:
            logger.warning("[GmailPush] fetch today transactions error: %s", e)
            return []

    wanted = target.strftime("%Y-%m-%d")
    return [t for t in (_flatten_transaction(r) for r in rows) if t.get("date") == wanted]


def _fetch_today_transactions(account_id: int) -> list[dict]:
    """Modo en tiempo real: las transacciones de hoy (hora de Colombia)."""
    return _fetch_day_transactions(account_id)


def _get_gmail_token(account_id: int) -> tuple[str | None, list[str]]:
    """Obtiene access_token fresco y bank_senders desde Rails."""
    try:
        resp = httpx.get(
            f"{API_BASE_URL}/api/v1/me/email_connection/token",
            headers=build_auth_headers(str(account_id)),
            timeout=15,
        )
        if not resp.is_success:
            return None, []
        data = resp.json().get("data", {})
        return data.get("access_token"), data.get("bank_senders", [])
    except Exception as e:
        logger.error("[GmailPush] get token account=%s error: %s", account_id, e)
        return None, []


def _prepare_transaction(inp: dict) -> tuple[dict, str | None, str | None]:
    """Normaliza el payload de create_transaction y aplica las guardas deterministas.

    Devuelve (payload, source_event_id, guard_reason). Si guard_reason no es None, la
    transacción NO se crea. Compartido por el modo en tiempo real y el backfill (también
    por su registrador de --dry-run), para que bloqueen y fuercen pending igual."""
    from agents.nightly import _normalize_transaction_payload

    payload = _normalize_transaction_payload(inp)
    source_event_id = (payload.get("metadata") or {}).get("source_event_id")
    raw_text = " ".join(
        str(value)
        for value in [
            payload.get("concept"),
            payload.get("product"),
            (payload.get("metadata") or {}).get("raw_text"),
            (payload.get("metadata") or {}).get("subject"),
        ]
        if value
    )
    payload["source"] = "gmail"
    guard_reason = transaction_guard_reason(raw_text)
    if guard_reason:
        logger.info(
            "[GmailPush] blocked transaction source_event_id=%s reason=%s concept=%s",
            source_event_id,
            guard_reason,
            payload.get("concept"),
        )
        return payload, source_event_id, guard_reason
    # ASC-6: un movimiento decidido por un adaptador de moneda ya trae su estado por regla (p. ej. el pago
    # de GEM entra confirmed); el force pending es para lo que decide el LLM.
    by_rule = bool((payload.get("metadata") or {}).get("currency_rule"))
    if should_force_pending(raw_text) and payload.get("status") != "pending" and not by_rule:
        logger.info(
            "[GmailPush] forcing pending inbound transfer source_event_id=%s concept=%s",
            source_event_id,
            payload.get("concept"),
        )
        payload["status"] = "pending"
    # ASC-13: un ingreso marcado como posible traslado nunca entra confirmado, lo diga o no el modelo.
    metadata = payload.get("metadata")
    if isinstance(metadata, dict) and metadata.get("possible_transfer"):
        payload["status"] = "pending"
        payload["metadata"] = {**metadata, "review_reason": "possible_transfer"}
    return payload, source_event_id, None


def _build_tool_map(account_id: int, *, notify: bool = True) -> dict:
    """Herramientas del agente. notify=False (backfill) no emite eventos de UI por movimiento."""
    headers = build_auth_headers(str(account_id))
    category_cache: list[dict] = []

    def emit_ui_event(event_type: str, payload: dict) -> None:
        try:
            response = httpx.post(
                f"{API_BASE_URL}/api/v1/agent_events",
                headers=headers,
                json={"event_type": event_type, "payload": payload},
                timeout=15,
            )
            response.raise_for_status()
        except Exception as e:
            logger.warning("[GmailPush] emit_ui_event %s error: %s", event_type, e)

    def notify_transaction_created(transaction: dict, payload: dict) -> None:
        txn_id = transaction.get("id")
        attrs = transaction.get("attributes", {})
        status = attrs.get("status") or payload.get("status")
        concept = attrs.get("concept") or payload.get("concept") or "Transacción"
        amount = attrs.get("amount") or payload.get("amount")
        transaction_type = attrs.get("transaction_type") or payload.get("transaction_type")
        subcategory_code = attrs.get("subcategory_code") or payload.get("subcategory_code")

        amount_text = f"${int(float(amount)):,}".replace(",", ".") if amount is not None else "monto pendiente"
        title = "Transacción creada desde Gmail"
        body = f"Creé {concept} por {amount_text}."
        emit_ui_event("data_changed", {"resource": "transactions"})

        needs_review = status == "pending" or not subcategory_code
        if not needs_review:
            emit_ui_event(
                "show_card",
                {
                    "title": title,
                    "body": f"{body} Clasificación: {subcategory_code}.",
                    "tone": "success",
                    "transaction_id": txn_id,
                },
            )
            return

        if not category_cache:
            get_categories({})

        buttons = []
        if status == "pending":
            buttons.append({"text": "Confirmar", "callback_data": f"confirm:{txn_id}"})
        buttons.extend(
            {"text": button["text"], "callback_data": f"cat:{txn_id}:{button['code']}"}
            for button in quick_category_buttons(category_cache, transaction_type)
        )
        buttons.append({"text": "Luego", "callback_data": f"skip:{txn_id}"})

        emit_ui_event(
            "show_quick_replies",
            {
                "title": title,
                "body": f"{body} Necesito que revises la clasificación.",
                "buttons": buttons[:7],
                "transaction_id": txn_id,
            },
        )

    def get_categories(_inp: dict) -> dict:
        nonlocal category_cache
        try:
            r = httpx.get(
                f"{API_BASE_URL}/api/v1/categories",
                headers=headers,
                timeout=15,
            )
            r.raise_for_status()
            rows = r.json().get("data", [])
            category_cache = normalize_categories(rows)
            return {"ok": True, "categories": category_cache}
        except Exception as e:
            logger.warning("[GmailPush] get_categories error: %s", e)
            return {"ok": False, "error": str(e)}

    def get_classification_hints(inp: dict) -> dict:
        merchant = (inp.get("merchant") or "").strip()
        if not merchant:
            return {"ok": False, "error": "merchant requerido"}
        try:
            r = httpx.get(
                f"{API_BASE_URL}/api/v1/transactions/classification_hints",
                headers=headers,
                params={"merchant": merchant},
                timeout=15,
            )
            r.raise_for_status()
            return {"ok": True, **(r.json().get("data") or {})}
        except Exception as e:
            logger.warning("[GmailPush] get_classification_hints error: %s", e)
            return {"ok": False, "error": str(e)}

    def list_financial_accounts(_inp: dict) -> dict:
        """ASC-13: cuentas del usuario (solo lectura)."""
        try:
            r = httpx.get(f"{API_BASE_URL}/api/v1/financial_accounts", headers=headers, timeout=15)
            r.raise_for_status()
            accounts = []
            for row in r.json().get("data", []):
                a = row.get("attributes", row)
                accounts.append({
                    "id": a.get("id", row.get("id")),
                    "name": a.get("name"),
                    "institution": a.get("institution"),
                    "currency": a.get("currency"),
                    "is_default": bool(a.get("is_default")),
                })
            return {"ok": True, "accounts": accounts}
        except Exception as e:
            logger.warning("[GmailPush] list_financial_accounts error: %s", type(e).__name__)
            return {"ok": False, "error": str(e)}

    def list_recent_transactions(inp: dict) -> dict:
        """ASC-13: movimientos en una ventana de fechas (solo lectura)."""
        date_from = (inp.get("date_from") or "")[:10]
        date_to = (inp.get("date_to") or "")[:10]
        try:
            # La API solo filtra por month/year: se consulta cada mes cubierto y se filtra por fecha aquí.
            transactions = []
            for month, year in _months_covered(date_from, date_to):
                for page in range(1, 11):
                    r = httpx.get(
                        f"{API_BASE_URL}/api/v1/transactions",
                        headers=headers,
                        params={"month": month, "year": year, "page": page, "per_page": 100},
                        timeout=15,
                    )
                    r.raise_for_status()
                    rows = r.json().get("data", [])
                    for row in rows:
                        a = row.get("attributes", row)
                        d = str(a.get("date") or "")[:10]
                        if (date_from and d < date_from) or (date_to and d > date_to):
                            continue
                        transactions.append({
                            "id": row.get("id"),
                            "date": a.get("date"),
                            "concept": a.get("concept"),
                            "amount": a.get("amount"),
                            "currency": a.get("currency"),
                            "transaction_type": a.get("transaction_type"),
                            "status": a.get("status"),
                            "financial_account_id": a.get("financial_account_id"),
                        })
                    if len(rows) < 100:
                        break
            return {"ok": True, "transactions": transactions}
        except Exception as e:
            logger.warning("[GmailPush] list_recent_transactions error: %s", type(e).__name__)
            return {"ok": False, "error": str(e)}

    def create_transaction(inp: dict) -> dict:
        try:
            payload, source_event_id, guard_reason = _prepare_transaction(inp)
            if guard_reason:
                return {"ok": True, "created": False, "ignored": True, "reason": guard_reason}

            logger.info(
                "[GmailPush] create_transaction amount=%s concept=%s type=%s source_event_id=%s",
                payload.get("amount"),
                payload.get("concept"),
                payload.get("transaction_type"),
                source_event_id,
            )
            r = httpx.post(
                f"{API_BASE_URL}/api/v1/transactions",
                headers=headers,
                json=payload,
                timeout=15,
            )
            if r.status_code == 201:
                data = r.json()["data"]
                logger.info("[GmailPush] create_transaction OK id=%s", data["id"])
                if notify:
                    notify_transaction_created(data, payload)
                return {"ok": True, "created": True, "id": data["id"],
                        "concept": data["attributes"]["concept"],
                        "amount": data["attributes"]["amount"],
                        "status": data["attributes"]["status"],
                        "subcategory_code": data["attributes"].get("subcategory_code"),
                        "payment_source": data["attributes"].get("payment_source")}
            if r.status_code == 409:
                body = r.json()
                logger.info("[GmailPush] create_transaction duplicate source_event_id=%s", source_event_id)
                return {"ok": True, "created": False, "already_existed": True,
                        "detail": body.get("errors", [{}])[0].get("detail", "")}
            logger.warning("[GmailPush] create_transaction failed status=%s body=%s", r.status_code, r.text[:300])
            return {"ok": False, "status_code": r.status_code, "error": r.text[:300]}
        except Exception as e:
            logger.error("[GmailPush] create_transaction error: %s", e)
            return {"ok": False, "error": str(e)}

    return {
        "get_categories": get_categories,
        "get_classification_hints": get_classification_hints,
        "list_financial_accounts": list_financial_accounts,
        "list_recent_transactions": list_recent_transactions,
        "create_transaction": create_transaction,
    }


def _build_currency_tools(account_id: int, *, notify: bool = True) -> dict:
    """ASC-6: lo que necesitan los adaptadores de moneda además de create_transaction. Va aparte de
    _build_tool_map para no cambiar las herramientas que ve el LLM."""
    headers = build_auth_headers(str(account_id))

    def get_income_sources() -> list[dict]:
        try:
            r = httpx.get(f"{API_BASE_URL}/api/v1/income_sources", headers=headers, timeout=15)
            r.raise_for_status()
            data = r.json()
            return data if isinstance(data, list) else data.get("data", [])
        except Exception as e:
            logger.warning("[GmailPush] get_income_sources error: %s", type(e).__name__)
            return []

    def create_transfer(payload: dict) -> dict:
        try:
            r = httpx.post(f"{API_BASE_URL}/api/v1/account_transfers", headers=headers, json=payload, timeout=15)
            if r.status_code in (200, 201):
                data = r.json().get("data") or {}
                created = r.status_code == 201 and (data.get("attributes") or {}).get("created", True) is not False
                if created and notify:
                    _post_ui_event(headers, "data_changed", {"resource": "account_transfers"})
                return {"ok": True, "created": created, "already_existed": not created, "id": data.get("id"),
                        "status": (data.get("attributes") or {}).get("status")}
            logger.warning("[GmailPush] create_transfer failed status=%s", r.status_code)
            return {"ok": False, "status_code": r.status_code, "error": r.text[:300]}
        except Exception as e:
            logger.error("[GmailPush] create_transfer error: %s", type(e).__name__)
            return {"ok": False, "error": str(e)}

    def create_reversal(payload: dict) -> dict:
        """ASC-8: POST /api/v1/transaction_reversals (404 purchase_not_found, 422 unknown_card → ok False)."""
        try:
            r = httpx.post(f"{API_BASE_URL}/api/v1/transaction_reversals", headers=headers, json=payload, timeout=15)
            if r.status_code in (200, 201):
                data = r.json().get("data") or {}
                created = r.status_code == 201 and (data.get("attributes") or {}).get("created", True) is not False
                if created and notify:
                    _post_ui_event(headers, "data_changed", {"resource": "transactions"})
                return {"ok": True, "created": created, "already_existed": not created, "id": data.get("id")}
            logger.warning("[GmailPush] create_reversal failed status=%s", r.status_code)
            return {"ok": False, "status_code": r.status_code, "error": r.text[:300]}
        except Exception as e:
            logger.error("[GmailPush] create_reversal error: %s", type(e).__name__)
            return {"ok": False, "error": str(e)}

    def ask_review(card: dict) -> None:
        if notify:
            _post_ui_event(headers, "show_card", card)

    return {"get_income_sources": get_income_sources, "create_transfer": create_transfer,
            "create_reversal": create_reversal, "ask_review": ask_review}


def _post_ui_event(headers: dict, event_type: str, payload: dict) -> None:
    try:
        httpx.post(f"{API_BASE_URL}/api/v1/agent_events", headers=headers,
                   json={"event_type": event_type, "payload": payload}, timeout=15).raise_for_status()
    except Exception as e:
        logger.warning("[GmailPush] emit_ui_event %s error: %s", event_type, type(e).__name__)


def process_currency_email(event, email: dict, *, create_transaction, currency_tools: dict, day: date) -> dict:
    """Aplica el evento de un adaptador de moneda (ver agents/currency_emails.py)."""
    from agents.currency_emails import handle_event

    return handle_event(event, email, day=day, create_transaction=create_transaction,
                        create_transfer=currency_tools["create_transfer"],
                        get_income_sources=currency_tools["get_income_sources"],
                        ask_review=currency_tools.get("ask_review"))


def process_card_email(event, email: dict, *, create_transaction, currency_tools: dict, day: date) -> dict:
    """ASC-8: aplica el evento de tarjeta de crédito (compra, pago o reversión) con reglas de código."""
    from agents.card_emails import handle_card_event

    return handle_card_event(event, email, day=day, create_transaction=create_transaction,
                             create_transfer=currency_tools["create_transfer"],
                             create_reversal=currency_tools["create_reversal"],
                             ask_review=currency_tools.get("ask_review"))


TOOLS = [
    {
        "name": "get_categories",
        "description": "Devuelve categorías y subcategorías disponibles. Usala antes de create_transaction para elegir subcategory_code.",
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "get_classification_hints",
        "description": (
            "Devuelve el historial de clasificación del usuario para un comercio: candidates con "
            "subcategory_code, count, share y typical_hours, más dominant (ya calculado por la API) "
            "cuando el patrón es consistente. Llamala ANTES de clasificar cada transacción, "
            "pasando el nombre del comercio tal como aparece en el correo."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "merchant": {"type": "string", "description": "Nombre del comercio del correo, ej: 'BOLD CAMILO 1789'"},
            },
            "required": ["merchant"],
        },
    },
    {
        "name": "list_financial_accounts",
        "description": (
            "Solo lectura. Devuelve las cuentas del usuario (id, institution, currency, is_default). "
            "Úsala para decidir si una entrada puede ser un traslado entre cuentas propias."
        ),
        "input_schema": {"type": "object", "properties": {}},
    },
    {
        "name": "list_recent_transactions",
        "description": (
            "Solo lectura. Devuelve los movimientos registrados entre date_from y date_to (YYYY-MM-DD). "
            "Úsala para buscar una salida reciente que empareje con una entrada."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "date_from": {"type": "string", "description": "YYYY-MM-DD"},
                "date_to":   {"type": "string", "description": "YYYY-MM-DD"},
            },
        },
    },
    {
        "name": "create_transaction",
        "description": (
            "Registra una transacción financiera detectada en el correo. "
            "SIEMPRE incluí metadata.source_event_id = id del correo Gmail para prevenir duplicados. "
            "Si ya_existed=true, la transacción ya fue registrada por el análisis nocturno — no es un error. "
            "source debe ser 'gmail'. status='confirmed' si el monto, tipo y subcategoría son claros; "
            "status='pending' si hay duda real. No registra pagos/abonos de tarjeta de crédito."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "date":             {"type": "string", "description": "YYYY-MM-DD"},
                "concept":          {"type": "string"},
                "amount":           {"type": "number",
                                     "description": "En pesos colombianos, sin decimales. Si currency=USD, en dólares (puede llevar decimales)"},
                "currency":         {"type": "string", "enum": ["COP", "USD"],
                                     "description": "Moneda del monto. Por defecto COP. USD solo si el correo da el monto en dólares"},
                "transaction_type": {"type": "string", "enum": ["expense", "income"]},
                "status":           {"type": "string", "enum": ["confirmed", "pending"]},
                "payment_source":   {"type": "string", "enum": ["credit_card", "debit", "cash"]},
                "subcategory_code": {"type": "string"},
                "source":           {"type": "string", "enum": ["gmail"]},
                "financial_account_id": {"type": "integer",
                                         "description": "Id de una cuenta del usuario (list_financial_accounts). Opcional"},
                "metadata":         {
                    "type": "object",
                    "description": "OBLIGATORIO: incluir source_event_id con el message id del correo. "
                                   "Opcional: possible_transfer {reason, signals, counterpart_transaction_id, "
                                   "suggested_account} y review_reason='possible_transfer' (ver reglas)."
                },
            },
            "required": ["date", "concept", "amount", "transaction_type", "status", "metadata"],
        },
    }
]

SYSTEM_PROMPT = """Eres el asistente financiero de Daniel 15K procesando correos bancarios en tiempo real.

Recibirás uno o más correos de Gmail. Tu tarea:
1. Determinar si cada correo es una notificación financiera (transacción bancaria, pago, transferencia, recarga).
2. Si es financiero: llamar get_categories, extraer fecha, concepto, monto, tipo y subcategoría, y llamar create_transaction.
3. Si NO es financiero (publicidad, newsletters, confirmaciones de cuenta): ignorar completamente.

Reglas críticas:
- DEDUPLICACIÓN SEMÁNTICA: un mismo pago suele generar DOS correos (banco + operador/PSE,
  o débito + comprobante) con remitentes y textos distintos pero el mismo monto. Antes de
  registrar, revisá la lista "TRANSACCIONES YA REGISTRADAS HOY" del mensaje: si el movimiento
  ya está ahí (mismo monto y misma naturaleza, aunque el concepto difiera), NO lo dupliques.
  El source_event_id solo evita reprocesar el MISMO correo; no detecta el mismo pago en dos
  correos distintos — eso es tu responsabilidad.
- SIEMPRE incluir metadata.source_event_id = id del correo (campo "id" de cada email).
- SIEMPRE incluir metadata.raw_text y metadata.subject con el texto fuente relevante.
- source SIEMPRE es "gmail".
- Si menciona débito/Nequi/transferencia: payment_source="debit".
- Clasificación con memoria de patrones — el historial del usuario decide, no tu intuición:
  1. Antes de clasificar, llamá get_classification_hints con el comercio tal como aparece en el correo (ej: "BOLD CAMILO 1789").
  2. Si la respuesta trae dominant → usá ese subcategory_code, status="confirmed" y metadata.classification_source="pattern". No preguntes.
  3. Si trae 2+ candidates sin dominant → status="pending", subcategory_code del primer candidate,
     metadata.suggested_subcategories=[códigos de los 2 primeros] y metadata.classification_source="agent".
     Las typical_hours son evidencia: si la hora del correo coincide con las de un candidate, ese va primero.
  4. Si samples=0 → usá get_categories y tu mejor juicio; metadata.classification_source="agent".
     Subcategoría clara → confirmed; con duda real → pending o sin subcategory_code para que aparezca en revisión.
- Davivienda puede enviar correos solo en HTML o snippets con asunto "DAVIVIENDA".
  Si el texto trae "Valor Transacción", fecha y monto, es financiero aunque el cuerpo sea breve.
- No tienes herramienta de mensajería directa. create_transaction avisará a la app cuando cree una transacción
  y pedirá clasificación con botones si queda pendiente o sin subcategoría.
- Si un correo no tiene suficiente información para determinar monto o tipo, ignóralo.
- MONEDA: si el monto está en dólares (USD, US$, "dólares"), mandá currency="USD" y amount en dólares; la API
  calcula el equivalente en COP con la TRM del día. Una conversión o monetización de divisas (dólares que pasan
  a pesos) NO es un ingreso ni un gasto: es un traslado entre cuentas propias; no la registres con create_transaction.
- Si un correo trae "Force pending: sí", es un movimiento marcado como dudoso (transferencia entrante,
  o transferencia saliente a una llave/Bre-B sin destinatario claro): SIEMPRE registralo con
  create_transaction status="pending". NUNCA lo ignores — el usuario lo revisará y clasificará después.
""" + "\n\n" + TRANSACTION_CREATION_RULES


def _prepare_email(msg: dict) -> tuple[dict | None, str | None]:
    """Guardas previas al LLM, iguales en ambos modos. Devuelve (email, None) si va al
    agente (marcado con force_pending si aplica) o (None, razón) si se ignora."""
    should_ignore, reason = _should_ignore_email(msg)
    if should_ignore:
        return None, reason
    if _force_pending_email(msg):
        msg["force_pending"] = True
    return msg, None


def build_initial_message(emails: list[dict], day_txns: list[dict]) -> str:
    """Mensaje inicial del agente: los correos del lote y el contexto anti-duplicados del día.

    Si un correo trae "day" (solo el backfill, que procesa días pasados), se añade la línea
    "Fecha: YYYY-MM-DD" con el día del correo; los del modo en tiempo real no lo traen."""
    emails_text = "\n\n---\n\n".join(
        f"[ID: {e['id']}]\nDe: {e['from']}\nAsunto: {e['subject']}\n"
        + (f"Fecha: {e['day']}\n" if e.get("day") else "")
        + f"Force pending: {'sí' if e.get('force_pending') else 'no'}\n\n{e['body']}"
        for e in emails
    )
    initial_message = f"Procesa estos {len(emails)} correo(s) de Gmail:\n\n{emails_text}"

    if day_txns:
        already = "\n".join(
            f"- id={t['id']} {t.get('type')} ${t.get('amount')} {(t.get('concept') or '').strip()}"
            for t in day_txns
        )
        initial_message += (
            "\n\n═══ TRANSACCIONES YA REGISTRADAS HOY (no las dupliques) ═══\n"
            f"{already}\n\n"
            "Un mismo pago suele llegar en DOS correos distintos (ej: notificación del banco + "
            "confirmación del operador/PSE, o débito de cuenta + comprobante) con remitentes y "
            "textos diferentes pero el MISMO monto. Si el movimiento de un correo ya está en la "
            "lista de arriba (mismo monto y misma naturaleza, aunque el concepto difiera), NO lo "
            "registres de nuevo. Lo mismo aplica entre los correos de este lote: si dos describen "
            "el mismo pago, registralo una sola vez."
        )
    return initial_message


def process_emails(
    account_id: int,
    emails: list[dict],
    day_txns: list[dict],
    *,
    notify: bool = True,
    tool_map: dict | None = None,
    provider=None,
    model: str | None = None,
) -> str:
    """Corre el agente sobre un lote de correos ya filtrados. Lo usan el modo en tiempo real
    (contexto = hoy, notify=True) y el backfill (contexto = el día del lote, notify=False y
    tool_map envuelto)."""
    initial_message = build_initial_message(emails, day_txns)
    tool_map = tool_map if tool_map is not None else _build_tool_map(account_id, notify=notify)
    provider = provider or build_llm_provider()
    return provider.run_agent(
        system_prompt=SYSTEM_PROMPT,
        tools=TOOLS,
        tool_map=tool_map,
        initial_message=initial_message,
        max_iterations=10,
        model=model or resolve_llm_model(),
    )


def run_gmail_push(account_id: int, history_id: str) -> None:
    """
    Procesa los correos nuevos desde history_id para el account dado.
    Llamado en background desde el endpoint /agents/gmail-push.
    """
    logger.info("[GmailPush] account=%s history_id=%s", account_id, history_id)

    access_token, bank_senders = _get_gmail_token(account_id)
    if not access_token:
        logger.warning("[GmailPush] account=%s sin token de Gmail", account_id)
        return

    message_ids = _fetch_new_messages(access_token, history_id)
    if not message_ids:
        logger.info("[GmailPush] account=%s sin mensajes nuevos", account_id)
        return

    emails = []
    currency_emails = []
    card_emails = []
    for mid in message_ids:
        msg = _fetch_message(access_token, mid)
        if msg:
            card_event = parse_card_email(msg)   # ASC-8: antes de las guardas (el pago de tarjeta es un traslado)
            if card_event is not None:
                card_emails.append((msg, card_event))
                continue
            email, reason = _prepare_email(msg)
            if email is None:
                logger.info("[GmailPush] ignoring email id=%s reason=%s", mid, reason)
                continue
            event = parse_currency_email(email)
            if event is not None:  # ASC-6: lo resuelve el adaptador de moneda, sin LLM
                currency_emails.append((email, event))
                continue
            emails.append(email)

    if card_emails:
        tool_map = _build_tool_map(account_id)
        currency_tools = _build_currency_tools(account_id)
        today = datetime.now(COLOMBIA_TZ).date()
        for email, event in card_emails:
            day = date.fromisoformat(email["received_on"]) if email.get("received_on") else today
            res = process_card_email(event, email, create_transaction=tool_map["create_transaction"],
                                     currency_tools=currency_tools, day=day)
            logger.info("[GmailPush] card email id=%s kind=%s created=%s needs_review=%s",
                        email["id"], event.kind, res.get("created"), res.get("needs_review", False))

    if currency_emails:
        tool_map = _build_tool_map(account_id)
        currency_tools = _build_currency_tools(account_id)
        today = datetime.now(COLOMBIA_TZ).date()
        for email, event in currency_emails:
            day = date.fromisoformat(email["received_on"]) if email.get("received_on") else today
            res = process_currency_email(event, email, create_transaction=tool_map["create_transaction"],
                                         currency_tools=currency_tools, day=day)
            logger.info("[GmailPush] currency email id=%s adapter=%s kind=%s created=%s",
                        email["id"], event.adapter, event.kind, res.get("created"))

    if not emails:
        logger.info("[GmailPush] account=%s mensajes sin contenido útil", account_id)
        return

    logger.info("[GmailPush] account=%s procesando %d correos", account_id, len(emails))

    today_txns = _fetch_today_transactions(account_id)
    process_emails(account_id, emails, today_txns)

    logger.info("[GmailPush] account=%s completado", account_id)
