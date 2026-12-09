"""
adapters/rails_http.py — Implementación concreta del RailsApiPort usando httpx.

Esta es la única clase que conoce la URL de Rails y el token JWT.
"""

import os
import logging
import httpx

from ports.rails_api import RailsApiPort

logger = logging.getLogger(__name__)

BASE_URL = os.environ.get("DANIEL15K_API_URL", "https://daniel15k-api-production.up.railway.app")
API_TOKEN = os.environ.get("DANIEL15K_API_TOKEN", "")
SERVICE_TOKEN = os.environ.get("DANIEL15K_SERVICE_TOKEN", "")
DEFAULT_ACCOUNT_ID = os.environ.get("DANIEL15K_ACCOUNT_ID", "")
AGENT_TYPE = os.environ.get("DANIEL15K_AGENT_TYPE", "finance_coach")
TIMEOUT = 15


def build_auth_headers(account_id: str | None = None) -> dict:
    """Construye headers de autenticación. Acepta account_id explícito o cae al env."""
    aid = account_id or DEFAULT_ACCOUNT_ID
    if SERVICE_TOKEN and aid:
        return {
            "Authorization": f"Bearer {SERVICE_TOKEN}",
            "X-Account-Id": str(aid),
            "X-Agent-Type": AGENT_TYPE,
            "Content-Type": "application/json",
        }
    return {
        "Authorization": f"Bearer {API_TOKEN}",
        "Content-Type": "application/json",
    }


def build_service_headers() -> dict:
    """Headers de service account sin X-Account-Id — para endpoints admin del agente."""
    return {
        "Authorization": f"Bearer {SERVICE_TOKEN}",
        "Content-Type": "application/json",
    }


class _HideCromoQuery(logging.Filter):
    """ASC-7: httpx registra cada URL en INFO. En /api/v1/cromo/* la consulta lleva los argumentos de las herramientas
    (texto buscado, fechas, filtros): se quita del registro antes de que llegue a cualquier handler."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple):
            record.args = tuple(_without_cromo_query(a) for a in record.args)
        return True


def _without_cromo_query(value):
    text = str(value)
    if "/api/v1/cromo/" in text and "?" in text and isinstance(value, (str, httpx.URL)):
        return text.split("?", 1)[0]
    return value


logging.getLogger("httpx").addFilter(_HideCromoQuery())


class CromoApiError(Exception):
    """ASC-7: un error de los endpoints del cromo (/api/v1/cromo/*). status, code y detail vienen de la API, que
    nunca pone montos ni conceptos en sus mensajes."""

    def __init__(self, status: int, code: str = "", detail: str = ""):
        super().__init__(f"{status} {code}".strip())
        self.status, self.code, self.detail = status, code or "", detail or ""


def _cromo_error(resp: httpx.Response) -> CromoApiError:
    try:
        body = resp.json()
    except ValueError:
        body = {}
    first = (body.get("errors") or [{}])[0] if isinstance(body, dict) else {}
    code = first.get("code") or (body.get("error") if isinstance(body, dict) else "") or ""
    return CromoApiError(resp.status_code, str(code), str(first.get("detail") or ""))


class RailsHttpAdapter(RailsApiPort):
    """
    Adaptador HTTP hacia Rails. Cada instancia opera sobre una account específica.

    Uso:
        api = RailsHttpAdapter(account_id="42")   # para el usuario 42
        api = RailsHttpAdapter()                  # usa DANIEL15K_ACCOUNT_ID del env
    """

    def __init__(self, account_id: str | None = None) -> None:
        self._account_id = str(account_id) if account_id else DEFAULT_ACCOUNT_ID

    @property
    def account_id(self) -> str:
        """La cuenta sobre la que opera este adaptador (X-Account-Id)."""
        return self._account_id

    def headers(self) -> dict:
        """Headers de autenticación escopados a esta cuenta."""
        return build_auth_headers(self._account_id)

    def _get(self, path: str, params: dict | None = None) -> dict | list:
        url = f"{BASE_URL}{path}"
        resp = httpx.get(url, headers=self.headers(), params=params, timeout=TIMEOUT)
        resp.raise_for_status()
        return resp.json()

    def _post(self, path: str, body: dict | list) -> dict | list:
        url = f"{BASE_URL}{path}"
        payload = body
        if isinstance(body, dict) and "metadata" in body and body["metadata"] is not None:
            payload = {**body, "metadata": dict(body["metadata"])}

        resp = httpx.post(url, headers=self.headers(), json=payload, timeout=TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        return data.get("data", data) if isinstance(data, dict) and "data" in data else data

    def _patch(self, path: str, body: dict) -> dict:
        url = f"{BASE_URL}{path}"
        resp = httpx.patch(url, headers=self.headers(), json=body, timeout=TIMEOUT)
        resp.raise_for_status()
        data = resp.json()
        return data.get("data", data) if isinstance(data, dict) and "data" in data else data

    # --- agent admin ---

    def get_active_accounts(self) -> list[dict]:
        """
        Devuelve todas las accounts activas. Usa service headers sin X-Account-Id.
        Solo llamar desde el scheduler — no está escopado a una cuenta específica.
        """
        url = f"{BASE_URL}/api/v1/agent/accounts/active"
        resp = httpx.get(url, headers=build_service_headers(), timeout=TIMEOUT)
        resp.raise_for_status()
        return resp.json().get("data", [])

    def get_demo_account_id(self) -> str:
        """ASC-4: el id de la cuenta demo (GET /api/v1/agent/accounts/demo, service token sin X-Account-Id).
        El cromo la usa cuando el token del cerebro trae demo: true. Responde {"data": {"id": ..., "demo": true}}."""
        resp = httpx.get(f"{BASE_URL}/api/v1/agent/accounts/demo", headers=build_service_headers(), timeout=TIMEOUT)
        resp.raise_for_status()
        body = resp.json()
        data = body.get("data", body) if isinstance(body, dict) else {}
        return str(data.get("id") or data.get("account_id") or "") if isinstance(data, dict) else ""

    def reset_demo(self) -> dict:
        """ASC-4: restablece la cuenta demo con sus datos ficticios (POST /api/v1/agent/demo/reset). Scheduler."""
        resp = httpx.post(f"{BASE_URL}/api/v1/agent/demo/reset", headers=build_service_headers(), timeout=TIMEOUT)
        resp.raise_for_status()
        body = resp.json()
        return body.get("data", body) if isinstance(body, dict) else {}

    def renew_gmail_watches(self) -> dict:
        """
        Renueva los gmail.watch() próximos a expirar. Usa service headers sin
        X-Account-Id. Sin esto el watch expira cada ~7 días y el push muere
        en silencio. Devuelve {candidates, renewed, failed}.
        """
        url = f"{BASE_URL}/api/v1/agent/gmail/renew_watches"
        resp = httpx.post(url, headers=build_service_headers(), timeout=TIMEOUT)
        resp.raise_for_status()
        return resp.json().get("data", {})

    # --- cromo (ASC-7): lecturas por rango y escrituras auditadas e idempotentes ---

    def cromo_get(self, path: str, params: dict) -> dict:
        """GET /api/v1/cromo/<path>. Los argumentos van dentro de cromo[...] (la API los filtra de sus logs)."""
        query = {f"cromo[{k}]": v for k, v in (params or {}).items() if v is not None}
        resp = httpx.get(f"{BASE_URL}/api/v1/cromo/{path}", headers=self.headers(), params=query, timeout=TIMEOUT)
        if resp.status_code >= 400:
            raise _cromo_error(resp)
        return resp.json()

    def cromo_write(self, path: str, payload: dict, *, actor: str, client_id: str | None,
                    idempotency_key: str | None = None) -> dict:
        """POST /api/v1/cromo/<path> con {"cromo": payload}. La API audita la escritura con el actor (sub del token del
        cerebro) y el client_id, y la hace idempotente con Idempotency-Key. Devuelve {"data": {...}}."""
        headers = {**self.headers(), "X-Cromo-Actor": str(actor or ""), "X-Cromo-Client": str(client_id or "")}
        if idempotency_key:
            headers["Idempotency-Key"] = str(idempotency_key)
        resp = httpx.post(f"{BASE_URL}/api/v1/cromo/{path}", headers=headers, json={"cromo": payload or {}},
                          timeout=TIMEOUT)
        if resp.status_code >= 400:
            raise _cromo_error(resp)
        return resp.json()

    # --- summary ---

    def get_summary(self, month: int, year: int) -> dict:
        return self._get("/api/v1/summary", {"month": month, "year": year})

    def get_health_metrics(self) -> dict:
        data = self._get("/api/v1/health_metrics")
        return data.get("data", data) if isinstance(data, dict) else {}

    # --- transactions ---

    def create_transaction(self, payload: dict) -> dict:
        """POST /api/v1/transactions (el cromo: registrar_gasto). {"ok", "id"}; 409 = ya existía."""
        resp = httpx.post(f"{BASE_URL}/api/v1/transactions", headers=self.headers(), json=payload, timeout=TIMEOUT)
        if resp.status_code == 409:
            return {"ok": True, "id": resp.json().get("existing_id"), "already_existed": True}
        resp.raise_for_status()
        data = resp.json().get("data", {})
        return {"ok": True, "id": data.get("id")}

    # --- ASC-6: cuentas en varias monedas ---

    def get_financial_accounts(self) -> dict:
        """GET /api/v1/financial_accounts → {"data": [...], "meta": {"total_cop", "note", ...}}."""
        return self._get("/api/v1/financial_accounts")

    def create_account_transfer(self, payload: dict) -> dict:
        """POST /api/v1/account_transfers (idempotente por client_key: 200 + created=false si ya existía)."""
        resp = httpx.post(f"{BASE_URL}/api/v1/account_transfers", headers=self.headers(), json=payload,
                          timeout=TIMEOUT)
        resp.raise_for_status()
        data = resp.json().get("data", {})
        return {"ok": True, "id": data.get("id"), "created": (data.get("attributes") or {}).get("created", True)}

    def get_cash_flow(self) -> dict:
        """ASC-8: GET /api/v1/cash_flow → el flujo de caja (pesos, dólares, tarjeta por pagar, neto, proyección,
        punto más bajo, faltante y hasta fin de mes). La API responde JSON:API {"data": {"attributes": {...}}}."""
        body = self._get("/api/v1/cash_flow")
        data = body.get("data", body) if isinstance(body, dict) else {}
        return data.get("attributes", data) if isinstance(data, dict) else {}

    def get_transactions(self, month: int, year: int) -> list[dict]:
        data = self._get("/api/v1/transactions", {"month": month, "year": year, "page": 1, "per_page": 100})
        return data if isinstance(data, list) else data.get("data", [])

    def get_pending_transactions(self) -> list[dict]:
        data = self._get("/api/v1/transactions/pending")
        return data if isinstance(data, list) else data.get("data", [])

    def get_balance(self) -> dict:
        return self._get("/api/v1/transactions/balance")

    def update_transaction(self, txn_id: int | str, **attrs) -> dict:
        return self._patch(f"/api/v1/transactions/{txn_id}", attrs)

    def transaction_exists(self, txn_id: int | str) -> bool:
        """True si la transacción existe en la cuenta. False solo ante 404;
        otros errores (red, 5xx) se propagan para poder fail-open aguas arriba."""
        try:
            self._get(f"/api/v1/transactions/{txn_id}")
            return True
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return False
            raise

    # --- pending actions ---

    def get_active_pending_action(self) -> dict | None:
        try:
            data = self._get("/api/v1/pending_actions/active")
            return data.get("data") or None
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise

    def create_pending_action(
        self,
        action_type: str,
        total_steps: int,
        context: dict,
        expires_at: str | None = None,
    ) -> dict:
        body = {
            "action_type": action_type,
            "total_steps": total_steps,
            "context": context,
            "status": "in_progress",
        }
        if expires_at:
            body["expires_at"] = expires_at
        return self._post("/api/v1/pending_actions", body)

    def update_pending_action(self, action_id: int | str, **attrs) -> dict:
        return self._patch(f"/api/v1/pending_actions/{action_id}", attrs)

    # --- financial context ---

    def get_financial_context(self) -> dict | None:
        try:
            data = self._get("/api/v1/financial_context")
            # _get no unwrapea — Rails devuelve {"data": ...}
            return data.get("data") or None
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise

    def update_financial_context(self, **attrs) -> dict:
        return self._patch("/api/v1/financial_context", attrs)

    # --- budgets ---

    def get_budgets(self, month: int, year: int) -> list[dict]:
        data = self._get("/api/v1/budgets", {"month": month, "year": year})
        return data if isinstance(data, list) else data.get("data", [])

    def create_budgets_bulk(self, budgets: list[dict]) -> list[dict]:
        data = self._post("/api/v1/budgets", {"budgets": budgets})
        return data if isinstance(data, list) else data.get("data", [])

    # --- monthly plans ---

    def get_current_monthly_plan(self, month: int, year: int) -> dict | None:
        data = self._get("/api/v1/monthly_plans/current", {"month": month, "year": year})
        return data.get("data") if isinstance(data, dict) else None

    def generate_monthly_plan(self, month: int, year: int, mode: str = "conservative") -> dict:
        return self._post("/api/v1/monthly_plans/generate", {"month": month, "year": year, "mode": mode})

    def confirm_monthly_plan(self, plan_id: int | str, *, budgets: list[dict] | None = None, **attrs) -> dict:
        body = {**attrs}
        if budgets is not None:
          body["budgets"] = budgets
        return self._post(f"/api/v1/monthly_plans/{plan_id}/confirm", body)

    def get_completeness(self, month: int, year: int) -> dict:
        data = self._get("/api/v1/completeness", {"month": month, "year": year})
        return data.get("data", data) if isinstance(data, dict) else {}

    def preflight_agent(self, *, intent: str, month: int, year: int) -> dict:
        return self._post("/api/v1/agents/preflight", {"intent": intent, "month": month, "year": year})

    # --- debts ---

    def get_debts(self) -> list[dict]:
        data = self._get("/api/v1/debts")
        return data if isinstance(data, list) else data.get("data", [])

    # --- categories ---

    def get_categories(self) -> list[dict]:
        data = self._get("/api/v1/categories")
        return data if isinstance(data, list) else data.get("data", [])

    # --- income sources ---

    def get_income_sources(self) -> list[dict]:
        data = self._get("/api/v1/income_sources")
        return data if isinstance(data, list) else data.get("data", [])

    def create_income_source(
        self,
        *,
        name: str,
        expected_amount: int,
        expected_day_from: int,
        expected_day_to: int,
        classification: str = "base",
        cadence: str = "monthly",
        reliability_score: int = 100,
        schedules: list[dict] | None = None,
        notes: str | None = None,
        is_variable: bool = False,
    ) -> dict:
        payload = {
            "name": name,
            "expected_amount": expected_amount,
            "expected_day_from": expected_day_from,
            "expected_day_to": expected_day_to,
            "classification": classification,
            "cadence": cadence,
            "reliability_score": reliability_score,
            "is_variable": is_variable,
        }
        if schedules is not None:
            payload["schedules"] = schedules
        if notes:
            payload["notes"] = notes
        result = self._post("/api/v1/income_sources", payload)
        return result.get("data", result) if isinstance(result, dict) else result

    # --- recurring obligations ---

    def get_recurring_obligations(self) -> list[dict]:
        data = self._get("/api/v1/recurring_obligations")
        return data if isinstance(data, list) else data.get("data", [])

    # --- planned expenses ---

    def get_planned_expenses(self) -> list[dict]:
        data = self._get("/api/v1/planned_expenses")
        return data if isinstance(data, list) else data.get("data", [])

    # --- sinking funds ---

    def get_sinking_funds(self) -> list[dict]:
        data = self._get("/api/v1/sinking_funds")
        return data if isinstance(data, list) else data.get("data", [])

    def create_sinking_fund(self, **attrs) -> dict:
        result = self._post("/api/v1/sinking_funds", attrs)
        return result.get("data", result) if isinstance(result, dict) else result

    def update_sinking_fund(self, sinking_fund_id: int | str, **attrs) -> dict:
        return self._patch(f"/api/v1/sinking_funds/{sinking_fund_id}", attrs)

    def run_sinking_fund_auto_debits(self) -> dict:
        """POST /api/v1/sinking_funds/run_auto_debits — aporta la cuota mensual a los bolsillos auto_debit."""
        result = self._post("/api/v1/sinking_funds/run_auto_debits", {})
        return result.get("data", result) if isinstance(result, dict) else result

    # --- savings goals (metas de ahorro: fondo de emergencia, etc.) ---

    def get_savings_goals(self) -> list[dict]:
        data = self._get("/api/v1/savings_goals")
        return data if isinstance(data, list) else data.get("data", [])

    def create_savings_goal(self, **attrs) -> dict:
        result = self._post("/api/v1/savings_goals", attrs)
        return result.get("data", result) if isinstance(result, dict) else result

    def update_savings_goal(self, savings_goal_id: int | str, **attrs) -> dict:
        return self._patch(f"/api/v1/savings_goals/{savings_goal_id}", attrs)

    def create_planned_expense(
        self,
        *,
        name: str,
        amount_estimated: int,
        target_date: str,
        planning_type: str,
        status: str = "planned",
        category_id: int,
        subcategory_id: int,
        notes: str | None = None,
    ) -> dict:
        payload = {
            "name": name,
            "amount_estimated": amount_estimated,
            "target_date": target_date,
            "planning_type": planning_type,
            "status": status,
            "category_id": category_id,
            "subcategory_id": subcategory_id,
        }
        if notes:
            payload["notes"] = notes

        result = self._post("/api/v1/planned_expenses", payload)
        return result.get("data", result) if isinstance(result, dict) else result

    def update_planned_expense(self, planned_expense_id: int | str, **attrs) -> dict:
        return self._patch(f"/api/v1/planned_expenses/{planned_expense_id}", attrs)

    # --- milestones ---

    def get_milestones(self) -> list[dict]:
        data = self._get("/api/v1/milestones")
        return data if isinstance(data, list) else data.get("data", [])

    def create_milestone(self, code: str, metadata: dict) -> dict:
        result = self._post("/api/v1/milestones", {"code": code, "metadata": metadata or {}})
        return result.get("data", result) if isinstance(result, dict) else result

    def withdraw_sinking_fund(self, sinking_fund_id: int | str, amount: int | None = None) -> dict:
        body = {}
        if amount is not None:
            body["amount"] = amount
        result = self._post(f"/api/v1/sinking_funds/{sinking_fund_id}/withdraw", body)
        return result.get("data", result) if isinstance(result, dict) else result

    # --- gmail oauth ---

    def get_gmail_token(self) -> dict | None:
        """
        GET /api/v1/me/email_connection/token
        Devuelve {"access_token": "...", "provider": "gmail"} si la cuenta tiene Gmail conectado.
        Devuelve None si no hay conexión (404).
        Requiere service account con agent:write scope.
        """
        try:
            data = self._get("/api/v1/me/email_connection/token")
            return data.get("data") or None
        except httpx.HTTPStatusError as e:
            if e.response.status_code == 404:
                return None
            raise

    # --- agent ui events ---

    def create_agent_ui_event(self, event_type: str, payload: dict, session_id: str | None = None) -> dict:
        body: dict = {"event_type": event_type, "payload": payload}
        if session_id:
            body["session_id"] = session_id
        return self._post("/api/v1/agent_events", body)

    def create_chat_message(self, role: str, content: str, channel: str = "app") -> dict:
        return self._post("/api/v1/chat_messages", {"role": role, "content": content, "channel": channel})
