"""ASC-13: un ingreso que puede ser un traslado propio no se confirma solo. Intermediarios, correos, cuentas y
montos inventados (tests/fixtures/asc13_posible_traslado.json).

Contrato que fijan estas pruebas para el agente (gmail_push):
- tool_map suma dos herramientas de solo lectura: `list_financial_accounts` ->
  {"ok": True, "accounts": [{id, institution, currency, is_default, ...}]} y `list_recent_transactions`
  (ventana de fechas date_from/date_to) -> {"ok": True, "transactions": [{id, concept, amount, ...}]}.
- create_transaction acepta `financial_account_id` y `metadata.possible_transfer`
  ({reason, signals, counterpart_transaction_id, suggested_account}); con la marca, el payload sale `pending`
  y con metadata.review_reason="possible_transfer".
- El modelo razona con esas herramientas; el LLM se simula con una política que lee lo que las herramientas
  devuelven (los ids de la contraparte salen de la herramienta, no del fixture)."""
import json
import re
import subprocess
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

import pytest

import agents.gmail_push as gp
import services.transaction_rules as rules
from tests.gmail_fakes import COLOMBIA_TZ, FakeResponse, FakeWorld

ROOT = Path(__file__).resolve().parent.parent
FIXTURE_PATH = ROOT / "tests" / "fixtures" / "asc13_posible_traslado.json"
FIXTURE = json.loads(FIXTURE_PATH.read_text())
ESCENARIOS = FIXTURE["escenarios"]
SIGNALS = {"gateway_sender", "no_matching_income_source", "account_other_currency", "near_outflow"}

REAL_PROVIDER_NAMES = [
    "arq", "arqfinance", "supra", "kamin", "nequi", "davivienda", "payoneer", "wise", "paypal", "upwork", "deel",
    "remitly", "binance", "stripe", "zelle", "venmo", "western union", "revolut", "mercado pago", "bancolombia",
    "daviplata", "bbva", "scotiabank", "itau", "lulo", "nubank",
]


def _name_hits(text: str) -> list[str]:
    low = text.lower()
    return [n for n in REAL_PROVIDER_NAMES if re.search(rf"\b{re.escape(n)}\b", low)]


def _day(days_ago: int) -> str:
    return (datetime.now(COLOMBIA_TZ).date() - timedelta(days=days_ago)).isoformat()


class World13(FakeWorld):
    """FakeWorld con cuentas y registro de creación de cuentas. /transactions filtra solo por month/year, como la API."""

    def __init__(self):
        super().__init__()
        self.income_sources = list(FIXTURE["fuentes_de_ingreso"])
        self.accounts = [dict(a) for a in FIXTURE["cuentas_usuario"]]
        self.account_creation_calls: list[tuple[str, dict]] = []

    def add_outflow(self, spec: dict) -> dict:
        row = self.add_transaction(date_str=_day(spec["dias_atras"]), amount=spec["amount"],
                                   ttype=spec["transaction_type"], source="gmail", concept=spec["concept"])
        row["attributes"]["currency"] = spec["currency"]
        row["attributes"]["financial_account_id"] = spec["financial_account_id"]
        return row

    def get(self, url, headers=None, params=None, timeout=None, **kw):
        path = urlparse(url).path
        params = dict(params or {})
        if path.endswith("/api/v1/financial_accounts"):
            self.get_calls.append((url, params))
            return FakeResponse(200, {"data": [{"id": str(a["id"]), "type": "financial_accounts", "attributes": a}
                                               for a in self.accounts]})
        if path.endswith("/api/v1/transactions"):
            # La API real solo filtra por month y year (por defecto, el mes actual); ignora date_from/date_to.
            today = datetime.now(COLOMBIA_TZ).date()
            params.setdefault("month", today.month)
            params.setdefault("year", today.year)
            params.setdefault("per_page", 100)
            return super().get(url, headers=headers, params=params, timeout=timeout, **kw)
        return super().get(url, headers=headers, params=params, timeout=timeout, **kw)

    def post(self, url, headers=None, json=None, timeout=None, **kw):
        if urlparse(url).path.endswith("/api/v1/financial_accounts"):
            self.post_calls.append((url, json))
            self.account_creation_calls.append((url, json))
            return FakeResponse(201, {"data": {"id": "999", "attributes": json}})
        resp = super().post(url, headers=headers, json=json, timeout=timeout, **kw)
        if urlparse(url).path.endswith("/api/v1/transactions") and resp.status_code == 201:
            self.last_created = json
        return resp


class ReasoningModel:
    """LLM doble que razona con las herramientas de lectura y decide como lo haría el modelo según el prompt."""

    def __init__(self, decision: str, scenario: dict):
        self.decision = decision
        self.scenario = scenario
        self.calls: list[dict] = []
        self.accounts: list[dict] = []
        self.recent: list[dict] = []
        self.usage_totals = {"prompt_tokens": 0, "completion_tokens": 0, "prompt_cache_hit_tokens": 0}

    def run_agent(self, *, system_prompt, tools, tool_map, initial_message, max_iterations=20, model=None,
                  prior_messages=None):
        self.calls.append({"system_prompt": system_prompt, "tools": tools, "tool_map": tool_map,
                           "initial_message": initial_message})
        email = self.scenario["correo"]
        assert f"[ID: {email['id']}]" in initial_message
        self.accounts = tool_map["list_financial_accounts"]({})["accounts"]
        self.recent = tool_map["list_recent_transactions"]({"date_from": _day(7), "date_to": _day(0)})["transactions"]
        tool_map["get_categories"]({})
        if self.decision == "nothing":
            return "sin movimiento que registrar"
        payload = {"date": _day(0), "concept": f"Ingreso {email['subject']}", "amount": self.scenario["monto"],
                   "transaction_type": "income", "source": "gmail", "subcategory_code": "otros_ingreso",
                   "metadata": {"source_event_id": email["id"], "raw_text": email["body"],
                                "subject": email["subject"]}}
        if self.decision == "income":
            payload["status"] = "confirmed"
        else:
            payload["status"] = "pending"
            counterpart = next((t["id"] for t in self.recent
                                if self.scenario.get("contraparte_contiene", "\0") in t["concept"]), None)
            mark = {"reason": "Posible traslado entre cuentas propias: el remitente es un intermediario y no hay "
                              "una fuente de ingreso que coincida.",
                    "signals": self.scenario["senales"], "counterpart_transaction_id": counterpart,
                    "suggested_account": None}
            if self.decision == "possible_transfer_suggest":
                known = {a["institution"] for a in self.accounts}
                assert self.scenario["institucion_sugerida"] not in known
                mark["suggested_account"] = {"institution": self.scenario["institucion_sugerida"]}
                default = next(a for a in self.accounts if a.get("is_default"))
                payload["financial_account_id"] = default["id"]
            payload["metadata"]["possible_transfer"] = mark
            payload["metadata"]["review_reason"] = "possible_transfer"
        tool_map["create_transaction"](payload)
        return "listo"

    def simple_complete(self, *a, **kw):
        return ""


class _ToolGrabber:
    """LLM doble que solo guarda el tool_map para llamar las herramientas directo."""

    usage_totals = {"prompt_tokens": 0, "completion_tokens": 0, "prompt_cache_hit_tokens": 0}

    def __init__(self):
        self.tool_map = None

    def run_agent(self, *, tool_map, **_kw):
        self.tool_map = tool_map
        return "listo"

    def simple_complete(self, *a, **kw):
        return ""


def _grab_tools(monkeypatch, rows: list[dict]):
    """Mundo con movimientos en fechas fijas; devuelve (world, tool_map, ids por etiqueta)."""
    world = World13()
    monkeypatch.setattr(gp.httpx, "get", world.get)
    monkeypatch.setattr(gp.httpx, "post", world.post)
    ids = {}
    for r in rows:
        ids[r["label"]] = world.add_transaction(date_str=r["date"], amount=r.get("amount", 100),
                                                ttype=r.get("ttype", "expense"), source="gmail",
                                                concept=r["label"])["id"]
    scenario = ESCENARIOS["ingreso_real_tercero"]
    world.add_message(scenario["correo"])
    world.history_ids = [scenario["correo"]["id"]]
    grabber = _ToolGrabber()
    monkeypatch.setattr(gp, "build_llm_provider", lambda: grabber)
    monkeypatch.setattr(gp, "resolve_llm_model", lambda **_kw: "modelo-x")
    gp.run_gmail_push(7, "123")
    world.get_calls.clear()
    return world, grabber.tool_map, ids


def _tx_queries(world):
    return [p for (u, p) in world.get_calls if urlparse(u).path.endswith("/api/v1/transactions")]


def _run(monkeypatch, scenario_key: str, decision: str, outflows_key: str = "salida_reciente"):
    scenario = ESCENARIOS[scenario_key]
    world = World13()
    monkeypatch.setattr(gp.httpx, "get", world.get)
    monkeypatch.setattr(gp.httpx, "post", world.post)
    outflows = []
    spec = scenario.get(outflows_key)
    for item in ([spec] if isinstance(spec, dict) else (spec or [])):
        outflows.append(world.add_outflow(item))
    world.add_message(scenario["correo"])
    world.history_ids = [scenario["correo"]["id"]]
    model = ReasoningModel(decision, scenario)
    monkeypatch.setattr(gp, "build_llm_provider", lambda: model)
    monkeypatch.setattr(gp, "resolve_llm_model", lambda **_kw: "modelo-x")
    gp.run_gmail_push(7, "123")
    return world, model, outflows


def _income_rows(world):
    return [c for c in world.created_rows() if c["transaction_type"] == "income"]


# -- CA7 ---------------------------------------------------------------------------------------------------

def test_asc13_ca7_cross_currency_transfer_is_pending_with_mark_and_counterpart(monkeypatch):
    """ASC-13 CA7: traslado entre monedas (salida en USD, entrada en COP de un intermediario) -> payload
    pending, con la marca (reason) y counterpart_transaction_id = id de la salida."""
    world, model, outflows = _run(monkeypatch, "entre_monedas", "possible_transfer")
    rows = _income_rows(world)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "pending"
    mark = row["metadata"]["possible_transfer"]
    assert mark["reason"].strip()
    assert mark["counterpart_transaction_id"] == outflows[0]["id"]
    assert {"gateway_sender", "account_other_currency"} <= set(mark["signals"]) <= SIGNALS
    assert row["metadata"]["review_reason"] == "possible_transfer"
    assert world.transfer_posts() == []


def test_asc13_ca7_read_tools_return_user_accounts_and_recent_outflows(monkeypatch):
    """ASC-13 CA7: el agente puede leer las cuentas del usuario y los movimientos recientes en una ventana
    de fechas (herramientas de solo lectura)."""
    world, model, outflows = _run(monkeypatch, "entre_monedas", "possible_transfer")
    assert [a["id"] for a in model.accounts] == [11, 12, 13]
    assert [t["id"] for t in model.recent] == [outflows[0]["id"]]
    tool_map = model.calls[0]["tool_map"]
    assert {"list_financial_accounts", "list_recent_transactions"} <= set(tool_map)
    names = {t["name"] for t in model.calls[0]["tools"]}
    assert {"list_financial_accounts", "list_recent_transactions"} <= names
    assert not [n for n in names | set(tool_map) if re.search(r"create_(financial_)?account|create_transfer", n)]


def test_asc13_ca7_possible_transfer_mark_forces_pending_even_if_model_says_confirmed():
    """ASC-13 CA7: el código no depende del modelo: con possible_transfer el payload sale pending."""
    mark = {"reason": "Posible traslado propio", "signals": ["gateway_sender"], "counterpart_transaction_id": 5,
            "suggested_account": None}
    payload, _sid, guard = gp._prepare_transaction({
        "date": _day(0), "concept": "Ingreso ficticio", "amount": 1560000, "transaction_type": "income",
        "status": "confirmed", "financial_account_id": 11,
        "metadata": {"source_event_id": "m-x", "possible_transfer": mark}})
    assert guard is None
    assert payload["status"] == "pending"
    assert payload["metadata"]["possible_transfer"] == mark
    assert payload["metadata"]["review_reason"] == "possible_transfer"
    assert payload["financial_account_id"] == 11


def test_asc13_ca7_create_transaction_schema_accepts_account_and_mark():
    """ASC-13 CA7: el esquema de create_transaction acepta financial_account_id y describe la marca."""
    schema = next(t for t in gp.TOOLS if t["name"] == "create_transaction")["input_schema"]
    assert "financial_account_id" in schema["properties"]
    assert "possible_transfer" in schema["properties"]["metadata"]["description"]


# -- CA8 ---------------------------------------------------------------------------------------------------

def test_asc13_ca8_same_currency_transfer_is_pending_with_near_outflow(monkeypatch):
    """ASC-13 CA8: traslado en la misma moneda (salida COP de 2.000.000 y entrada COP del mismo monto) ->
    pending con marca, contraparte = id de la salida y la señal near_outflow."""
    world, model, outflows = _run(monkeypatch, "misma_moneda", "possible_transfer")
    rows = _income_rows(world)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "pending" and row["amount"] == 2000000
    mark = row["metadata"]["possible_transfer"]
    assert mark["counterpart_transaction_id"] == outflows[0]["id"]
    assert "near_outflow" in mark["signals"]
    assert mark["reason"].strip()
    assert row["metadata"]["review_reason"] == "possible_transfer"


# -- CA9 ---------------------------------------------------------------------------------------------------

def test_asc13_ca9_real_third_party_income_has_no_mark(monkeypatch):
    """ASC-13 CA9: ingreso real de un tercero (fuente conocida, sin salida cercana) -> se crea sin
    possible_transfer, sin review_reason y sin forzarlo a pending."""
    world, model, _ = _run(monkeypatch, "ingreso_real_tercero", "income")
    assert model.recent == []
    rows = _income_rows(world)
    assert len(rows) == 1
    row = rows[0]
    assert row["amount"] == 3500000
    assert row["status"] == "confirmed"
    assert "possible_transfer" not in row["metadata"]
    assert "review_reason" not in row["metadata"]


# -- CA10 --------------------------------------------------------------------------------------------------

def test_asc13_ca10_outflow_without_inbound_creates_no_income_transfer_or_mark(monkeypatch):
    """ASC-13 CA10: una salida sin entrada no crea ingreso, ni traslado, ni marca."""
    world, model, outflows = _run(monkeypatch, "salida_sin_entrada", "nothing")
    assert [t["id"] for t in model.recent] == [outflows[0]["id"]]  # el agente leyó el contexto y no inventó el par
    assert world.created_rows() == []
    assert world.transfer_posts() == []
    assert world.account_creation_calls == []
    assert [t for t in world.transactions if "possible_transfer" in t["attributes"].get("metadata", {})] == []


# -- CA11 --------------------------------------------------------------------------------------------------

def test_asc13_ca11_inbound_alone_is_pending_with_account_suggestion_and_no_account_created(monkeypatch):
    """ASC-13 CA11: entrada sola, sin cuenta para la institución -> pending, counterpart null,
    suggested_account.institution presente, cuenta por defecto y cero llamadas a crear cuenta."""
    world, model, _ = _run(monkeypatch, "entrada_sola", "possible_transfer_suggest")
    rows = _income_rows(world)
    assert len(rows) == 1
    row = rows[0]
    assert row["status"] == "pending"
    mark = row["metadata"]["possible_transfer"]
    assert mark["counterpart_transaction_id"] is None
    assert mark["suggested_account"] == {"institution": "Monedero Nuevo Ejemplo"}
    assert row["metadata"]["review_reason"] == "possible_transfer"
    assert row.get("financial_account_id") in (None, 11)  # nunca una cuenta ajena; None -> la API usa la de defecto
    assert world.account_creation_calls == []
    assert [u for (u, _p) in world.post_calls if "financial_accounts" in u] == []


# -- Prompt genérico (CA7-CA11 dependen de que el modelo reciba la regla) -----------------------------------

def test_asc13_prompt_has_possible_transfer_rules_with_signals_and_no_automatic_transfer():
    """ASC-13 CA7-CA11: el prompt trae el bloque POSSIBLE_TRANSFER_RULES: señales, contraparte null sin
    salida, sugerencia de cuenta como texto libre, no ejecuta el traslado ni crea cuentas."""
    block = rules.POSSIBLE_TRANSFER_RULES
    assert block in rules.TRANSACTION_CREATION_RULES
    assert block in gp.SYSTEM_PROMPT
    for fragment in ("possible_transfer", "gateway_sender", "no_matching_income_source", "account_other_currency",
                     "near_outflow", "counterpart_transaction_id", "suggested_account", "pending",
                     "list_financial_accounts", "list_recent_transactions"):
        assert fragment in block, fragment
    assert re.search(r"no\s+(?:crees|ejecutes)\s+(?:el\s+)?traslado|no\s+ejecut", block, re.IGNORECASE)
    assert re.search(r"no\s+crees\s+cuentas?", block, re.IGNORECASE)
    assert re.search(r"null|sin\s+salida", block, re.IGNORECASE)


# -- CA12 --------------------------------------------------------------------------------------------------

def test_asc13_ca12_new_fixture_and_prompt_block_have_no_real_provider_names_or_personal_data():
    """ASC-13 CA12: 0 coincidencias de nombres de proveedor reales ni datos personales del dueño en los
    fixtures nuevos y en el bloque nuevo del prompt."""
    fixtures = sorted((ROOT / "tests" / "fixtures").glob("asc13_*.json"))
    assert fixtures, "falta el fixture asc13"
    for path in fixtures:
        assert _name_hits(path.read_text()) == [], path.name
        assert not re.search(r"daniel|15k", path.read_text(), re.IGNORECASE), path.name
    block = rules.POSSIBLE_TRANSFER_RULES
    assert _name_hits(block) == []
    assert not re.search(r"daniel|15k", block, re.IGNORECASE)


def test_asc13_ca12_added_code_lines_name_no_real_provider():
    """ASC-13 CA12: las líneas agregadas por la rama (código, prompts, fixtures) no nombran proveedores
    reales; el archivo de esta prueba, que lleva la lista, queda fuera."""
    base = subprocess.run(["git", "merge-base", "HEAD", "origin/main"], cwd=ROOT, capture_output=True, text=True)
    assert base.returncode == 0, base.stderr
    diff = subprocess.run(
        ["git", "diff", "-U0", base.stdout.strip(), "--", ".", ":(exclude)tests/test_asc13_*.py"],
        cwd=ROOT, capture_output=True, text=True)
    assert diff.returncode == 0, diff.stderr
    added = [line[1:] for line in diff.stdout.splitlines() if line.startswith("+") and not line.startswith("+++")]
    untracked = subprocess.run(["git", "ls-files", "--others", "--exclude-standard"], cwd=ROOT,
                               capture_output=True, text=True).stdout.split()
    for rel in untracked:
        if rel.endswith((".py", ".json", ".md")) and not Path(rel).name.startswith("test_asc13_"):
            added += (ROOT / rel).read_text().splitlines()
    offenders = [(line.strip()[:100], _name_hits(line)) for line in added if _name_hits(line)]
    assert offenders == []


# -- list_recent_transactions frente a la API real (solo month/year) ---------------------------------------

def test_asc13_ca7_window_spanning_two_months_queries_both_months_and_filters_by_date_on_client(monkeypatch):
    """ASC-13 CA7: salida el 28-feb y entrada el 01-mar, ventana 25-feb..02-mar -> consulta (2, 2026) y
    (3, 2026) con month/year, y devuelve solo lo que cae en la ventana (filtro por fecha en el cliente)."""
    world, tools, ids = _grab_tools(monkeypatch, [
        {"label": "fuera antes", "date": "2026-02-10"},
        {"label": "salida fin de mes", "date": "2026-02-28"},
        {"label": "entrada inicio de mes", "date": "2026-03-01", "ttype": "income"},
        {"label": "fuera despues", "date": "2026-03-20"},
    ])
    out = tools["list_recent_transactions"]({"date_from": "2026-02-25", "date_to": "2026-03-02"})
    assert out["ok"] is True
    assert sorted(t["id"] for t in out["transactions"]) == sorted(
        [ids["salida fin de mes"], ids["entrada inicio de mes"]])
    queries = _tx_queries(world)
    assert {(int(q["month"]), int(q["year"])) for q in queries} == {(2, 2026), (3, 2026)}
    assert all("month" in q and "year" in q for q in queries)


def test_asc13_ca7_window_spanning_two_years_queries_december_and_january(monkeypatch):
    """ASC-13 CA7: ventana 30-dic-2025..02-ene-2026 -> consulta (12, 2025) y (1, 2026)."""
    world, tools, ids = _grab_tools(monkeypatch, [
        {"label": "salida diciembre", "date": "2025-12-31"},
        {"label": "entrada enero", "date": "2026-01-01", "ttype": "income"},
        {"label": "fuera enero", "date": "2026-01-15"},
    ])
    out = tools["list_recent_transactions"]({"date_from": "2025-12-30", "date_to": "2026-01-02"})
    assert sorted(t["id"] for t in out["transactions"]) == sorted([ids["salida diciembre"], ids["entrada enero"]])
    assert {(int(q["month"]), int(q["year"])) for q in _tx_queries(world)} == {(12, 2025), (1, 2026)}


def test_asc13_ca7_window_inside_one_month_queries_only_that_month(monkeypatch):
    """ASC-13 CA7: ventana dentro de un solo mes -> una sola consulta (6, 2026), sin pedir meses de más, y sin
    filas de otros días del mes."""
    world, tools, ids = _grab_tools(monkeypatch, [
        {"label": "dentro", "date": "2026-06-12"},
        {"label": "fuera", "date": "2026-06-02"},
        {"label": "mes anterior", "date": "2026-05-30"},
    ])
    out = tools["list_recent_transactions"]({"date_from": "2026-06-10", "date_to": "2026-06-14"})
    assert [t["id"] for t in out["transactions"]] == [ids["dentro"]]
    assert {(int(q["month"]), int(q["year"])) for q in _tx_queries(world)} == {(6, 2026)}
