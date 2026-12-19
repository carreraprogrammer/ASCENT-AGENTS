"""ASC-7 parte 2: las herramientas del cromo que alcanzan para organizar las finanzas.

Lectura (ascent:read): listar_transacciones, resumen_periodo, deudas, obligaciones_recurrentes, presupuesto,
fuentes_de_ingreso. Escritura (ascent:write, auditada e idempotente): confirmar_transaccion, reclasificar_transaccion,
registrar_gasto, registrar_ingreso, crear_o_editar_deuda, crear_o_editar_obligacion, fijar_presupuesto.
Sin herramientas de borrado. Demo: lee la cuenta demo, nunca escribe, nunca mezcla. Todo con dobles."""
import json
import logging
import time

import httpx
import jwt
import pytest
from starlette.testclient import TestClient

from cromo.manifest import MANIFEST
from cromo.server import DEMO_READ_ONLY, DemoAccount, make_server
from cromo.tokens import BrainTokenVerifier, Keys
from tests.test_cromo import HEADERS, ISSUER, JWKS, KEY, RESOURCE

DEMO_ID, OWNER_ID = "demo-7", "owner-1"
SECRET = "CONCEPTO-SECRETO-ASC7"
READ_TOOLS = {"listar_transacciones", "resumen_periodo", "deudas", "obligaciones_recurrentes", "presupuesto",
              "fuentes_de_ingreso"}
WRITE_TOOLS = {"confirmar_transaccion", "reclasificar_transaccion", "registrar_gasto", "registrar_ingreso",
               "crear_o_editar_deuda", "crear_o_editar_obligacion", "fijar_presupuesto"}
WRITE_CALLS = {
    "confirmar_transaccion": {"id": "41"},
    "reclasificar_transaccion": {"id": "41", "subcategoria": "transporte"},
    "registrar_gasto": {"monto": 12000, "concepto": "Café"},
    "registrar_ingreso": {"monto": 5000000, "concepto": "Nómina", "fecha": "2026-07-30"},
    "crear_o_editar_deuda": {"nombre": "Moto", "saldo_actual": 3000000},
    "crear_o_editar_obligacion": {"nombre": "Internet", "monto": 90000, "dia": 12},
    "fijar_presupuesto": {"mes": 8, "anio": 2026, "categoria": "discretionary", "monto": 700000},
}


def brain_token(scope="ascent:read ascent:write", **extra) -> str:
    now = int(time.time())
    return jwt.encode({"iss": ISSUER, "sub": "u_owner", "aud": RESOURCE, "scope": scope, "iat": now, "exp": now + 300,
                       "client_id": "claude-chat", "act": {"sub": ISSUER}} | extra,
                      KEY, algorithm="ES256", headers={"kid": "k1"})


class CromoApi:
    """El doble del RailsHttpAdapter para las herramientas de ASC-7: recuerda cuenta, lecturas y escrituras."""
    accounts: list = []
    reads: list = []
    writes: list = []
    fail_with = None

    def __init__(self, account_id=None):
        self.account_id = str(account_id) if account_id else OWNER_ID
        CromoApi.accounts.append(self.account_id)

    def cromo_get(self, path, params):
        CromoApi.reads.append((self.account_id, path, params))
        if path == "transactions":
            return {"data": [{"id": "41", "date": "2026-07-17", "time": "08:15", "amount": 1100000, "concept": SECRET,
                              "transaction_type": "expense", "status": "pending", "payment_source": "debit",
                              "category": {"id": 3, "code": "discretionary", "name": "Flexible",
                                           "category_type": "discretionary"},
                              "subcategory": {"id": 9, "code": "transporte", "name": "Transporte"},
                              "debt": {"id": 5, "name": "iPhone"}, "recurring_obligation": None,
                              "income_source": None, "source": "gmail"}],
                    "meta": {"total": 3, "page": 1, "per_page": 1, "total_pages": 3, "has_next_page": True,
                             "currency": "COP"}}
        if path == "period_summary":
            return {"data": {"from": params["from"], "to": params["to"], "currency": "COP",
                             "income": {"total": 5000000, "confirmed": 5000000, "pending": 0, "count": 1},
                             "expense": {"total": 180000, "confirmed": 130000, "pending": 50000, "count": 3},
                             "by_category": [{"id": 3, "code": "discretionary", "name": "Flexible",
                                              "category_type": "discretionary", "total": 180000, "confirmed": 130000,
                                              "pending": 50000, "count": 3,
                                              "subcategories": [{"id": 9, "code": "comida", "name": "Comida",
                                                                 "total": 150000, "confirmed": 100000,
                                                                 "pending": 50000, "count": 2}]}],
                             "income_by_source": []}}
        if path == "budget":
            return {"data": {"month": 7, "year": 2026, "currency": "COP", "total_limit": 500000, "total_spent": 200000,
                             "categories": [{"category_id": 3, "name": "Flexible", "code": "discretionary",
                                             "category_type": "discretionary", "limit": 500000, "spent": 200000,
                                             "remaining": 300000, "subcategories": []}]}}
        raise AssertionError(path)

    def cromo_write(self, path, payload, *, actor, client_id, idempotency_key=None):
        if CromoApi.fail_with:
            raise CromoApi.fail_with
        CromoApi.writes.append({"account": self.account_id, "path": path, "payload": payload, "actor": actor,
                                "client_id": client_id, "key": idempotency_key})
        return {"data": {"record_type": "Transaction", "record_id": "41", "record": {"id": 41}, "changed": True,
                         "replayed": False, "created": False, "audit_event_id": 7}}

    def get_debts(self):
        return [{"id": 5, "name": "iPhone", "debt_type": "credit_card", "current_balance": 2400000,
                 "monthly_payment": 400000, "interest_rate": "1.9", "status": "active", "payoff_date": None},
                {"id": 6, "name": "Vieja", "debt_type": "family", "current_balance": 0, "monthly_payment": 0,
                 "interest_rate": "0.0", "status": "paid_off", "payoff_date": None}]

    def get_recurring_obligations(self):
        return [{"id": 11, "name": "Cuota iPhone", "amount": 400000, "due_day": 10, "active": True,
                 "source_type": "Debt", "source_id": 5, "category_name": "Comprometido", "subcategory_name": "Créditos"},
                {"id": 12, "name": "Arriendo", "amount": 1500000, "due_day": 1, "active": True,
                 "source_type": None, "source_id": None}]

    def get_income_sources(self):
        return [{"id": 2, "name": "Salario", "expected_amount": 5000000, "expected_day_from": 28,
                 "expected_day_to": 30, "classification": "base", "cadence": "monthly", "is_variable": False,
                 "reliability_score": 100, "active": True}]


def make_client(resolve=lambda: DEMO_ID):
    CromoApi.accounts, CromoApi.reads, CromoApi.writes, CromoApi.fail_with = [], [], [], None
    verifier = BrainTokenVerifier(Keys("https://brain.test/jwks", fetch=lambda url: JWKS), ISSUER, RESOURCE)
    server = make_server(CromoApi, verifier, ISSUER, RESOURCE, demo_account=DemoAccount(resolve))
    return TestClient(server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0"),
                      base_url="https://ascent.test")


def rpc(client, bearer, method, params=None):
    answer = client.post("/mcp", json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}},
                         headers=HEADERS | {"Authorization": f"Bearer {bearer}"})
    assert answer.status_code == 200, answer.text
    return answer.json()["result"]


def call(client, name, arguments=None, bearer=None) -> dict:
    return rpc(client, bearer or brain_token(), "tools/call", {"name": name, "arguments": arguments or {}})


def payload(result) -> dict:
    assert not result.get("isError"), result
    return json.loads(result["content"][0]["text"])


def test_the_tools_are_listed_with_plain_names_and_no_delete_tool():
    with make_client() as client:
        names = {t["name"] for t in rpc(client, brain_token(), "tools/list")["tools"]}
    assert READ_TOOLS | WRITE_TOOLS <= names
    assert all("." not in n and n == n.lower() for n in names)
    assert not any(word in n for n in names for word in ("borrar", "eliminar", "delete"))


def test_the_manifest_lists_exactly_the_server_tools_with_their_access():
    with make_client() as client:
        names = {t["name"] for t in rpc(client, brain_token(), "tools/list")["tools"]}
    listed = {t["name"]: t["access"] for t in MANIFEST["tools"]}
    assert set(listed) == names
    assert {n for n, a in listed.items() if a == "write"} == WRITE_TOOLS | {"crear_cuenta", "registrar_saldo_inicial",
                                                                          "convertir_en_traslado",
                                                                          # ASC-14: las 3 de escritura nuevas
                                                                          "aplicar_pago_a_obligacion",
                                                                          "registrar_pago_deuda",
                                                                          "crear_o_editar_fuente_de_ingreso"}
    assert all(t["description"]["es"] and t["description"]["en"] for t in MANIFEST["tools"])


def test_listar_transacciones_filters_paginates_and_returns_the_classification():
    with make_client() as client:
        out = payload(call(client, "listar_transacciones", {
            "desde": "2026-07-01", "hasta": "2026-07-31", "tipo": "expense", "estado": "pending",
            "categoria": "3", "subcategoria": "transporte", "medio_de_pago": "debit", "texto": "nu",
            "pagina": 1, "por_pagina": 1}))
    _, path, params = CromoApi.reads[0]
    assert path == "transactions"
    assert params == {"from": "2026-07-01", "to": "2026-07-31", "transaction_type": "expense", "status": "pending",
                      "category_id": "3", "subcategory_code": "transporte", "payment_source": "debit", "q": "nu",
                      "page": 1, "per_page": 1}
    row = out["movimientos"][0]
    assert row == {"id": "41", "fecha": "2026-07-17", "hora": "08:15", "monto": 1100000, "moneda": "COP",
                   "concepto": SECRET, "tipo": "expense", "estado": "pending", "medio_de_pago": "debit",
                   "gaveta": "Flexible", "gaveta_codigo": "discretionary", "subcategoria": "Transporte",
                   "subcategoria_codigo": "transporte", "deuda": {"id": 5, "nombre": "iPhone"},
                   "obligacion": None, "fuente_de_ingreso": None, "monto_original": None, "cuenta": None,
                   "origen": "gmail"}
    assert out["pagina"] == 1 and out["total"] == 3 and out["hay_mas"] is True and out["moneda"] == "COP"


def test_resumen_periodo_gives_totals_by_gaveta_and_subcategory():
    with make_client() as client:
        out = payload(call(client, "resumen_periodo", {"desde": "2026-05-01", "hasta": "2026-08-31"}))
    assert CromoApi.reads[0][1:] == ("period_summary", {"from": "2026-05-01", "to": "2026-08-31"})
    assert out["gastos"] == {"total": 180000, "confirmado": 130000, "pendiente": 50000, "movimientos": 3}
    gaveta = out["por_gaveta"][0]
    assert gaveta["gaveta"] == "Flexible" and gaveta["total"] == 180000
    assert gaveta["subcategorias"][0] == {"subcategoria": "Comida", "codigo": "comida", "total": 150000,
                                          "confirmado": 100000, "pendiente": 50000, "movimientos": 2}


def test_deudas_shows_balance_payment_rate_remaining_term_and_status():
    with make_client() as client:
        active = payload(call(client, "deudas"))
        everything = payload(call(client, "deudas", {"estado": "todas"}))
    assert [d["nombre"] for d in active["deudas"]] == ["iPhone"]
    assert active["deudas"][0] == {"id": 5, "nombre": "iPhone", "tipo": "credit_card", "saldo": 2400000,
                                   "cuota": 400000, "tasa": 1.9, "plazo_restante_meses": 6, "fecha_fin": None,
                                   "estado": "active", "moneda": "COP"}
    assert {d["nombre"] for d in everything["deudas"]} == {"iPhone", "Vieja"}


def test_obligaciones_recurrentes_name_their_debt():
    with make_client() as client:
        out = payload(call(client, "obligaciones_recurrentes"))
    cuota = next(o for o in out["obligaciones"] if o["id"] == 11)
    assert cuota == {"id": 11, "nombre": "Cuota iPhone", "monto": 400000, "dia": 10, "activa": True,
                     "deuda": {"id": 5, "nombre": "iPhone"}, "gaveta": "Comprometido", "subcategoria": "Créditos",
                     "cuenta": None, "fecha_fin": None, "moneda": "COP"}


def test_presupuesto_compares_budget_and_spending():
    with make_client() as client:
        out = payload(call(client, "presupuesto", {"mes": 7, "anio": 2026}))
    assert CromoApi.reads[0][1:] == ("budget", {"month": 7, "year": 2026})
    assert out["categorias"][0] == {"gaveta": "Flexible", "codigo": "discretionary", "presupuesto": 500000,
                                    "gastado": 200000, "disponible": 300000, "subcategorias": []}


def test_fuentes_de_ingreso():
    with make_client() as client:
        out = payload(call(client, "fuentes_de_ingreso"))
    assert out["fuentes"][0] == {"id": 2, "nombre": "Salario", "monto_esperado": 5000000, "dia_desde": 28,
                                 "dia_hasta": 30, "clasificacion": "base", "cadencia": "monthly", "variable": False,
                                 "confiabilidad": 100, "activa": True, "moneda": "COP",
                                 "monto_esperado_nativo": None}


@pytest.mark.parametrize("name", sorted(WRITE_TOOLS))
def test_a_token_without_ascent_write_cannot_write(name):
    with make_client() as client:
        refused = call(client, name, WRITE_CALLS[name], bearer=brain_token(scope="ascent:read"))
    assert refused.get("isError") and "ascent:write" in str(refused)
    assert CromoApi.writes == []


@pytest.mark.parametrize("name", sorted(WRITE_TOOLS))
def test_writes_are_refused_in_demo_before_touching_any_account(name):
    with make_client() as client:
        refused = call(client, name, WRITE_CALLS[name], bearer=brain_token(demo=True))
    assert refused.get("isError") and DEMO_READ_ONLY in str(refused)
    assert CromoApi.writes == [] and CromoApi.accounts == []


@pytest.mark.parametrize("name", sorted(WRITE_TOOLS))
def test_every_write_carries_who_and_an_idempotency_key(name):
    with make_client() as client:
        out = payload(call(client, name, WRITE_CALLS[name] | {"clave_idempotencia": f"k-{name}"}))
    write = CromoApi.writes[0]
    assert write["account"] == OWNER_ID and write["actor"] == "u_owner" and write["client_id"] == "claude-chat"
    assert write["key"] == f"k-{name}"
    assert out["cambio"] is True and out["repetida"] is False and out["auditoria"] == 7


def test_the_write_endpoints_and_payloads():
    with make_client() as client:
        for name, args in WRITE_CALLS.items():
            payload(call(client, name, args))
    sent = {w["path"]: w["payload"] for w in CromoApi.writes}
    assert sent["transactions/41/confirm"] == {}
    assert sent["transactions/41/reclassify"] == {"subcategory_code": "transporte"}
    assert sent["expenses"]["amount"] == 12000 and sent["expenses"]["concept"] == "Café" and sent["expenses"]["date"]
    assert sent["incomes"] == {"amount": 5000000, "concept": "Nómina", "date": "2026-07-30"}
    assert sent["debts"] == {"name": "Moto", "current_balance": 3000000}
    assert sent["recurring_obligations"] == {"name": "Internet", "amount": 90000, "due_day": 12}
    assert sent["budgets"] == {"month": 8, "year": 2026, "category_code": "discretionary", "amount_limit": 700000}


def test_reclasificar_can_unlink_a_debt_and_an_obligation():
    with make_client() as client:
        payload(call(client, "reclasificar_transaccion", {"id": "41", "tipo": "income", "desvincular_deuda": True,
                                                          "desvincular_obligacion": True}))
    assert CromoApi.writes[0]["payload"] == {"transaction_type": "income", "debt_id": None,
                                             "recurring_obligation_id": None}


def test_reclasificar_needs_something_to_change():
    with make_client() as client:
        refused = call(client, "reclasificar_transaccion", {"id": "41"})
    assert refused.get("isError") and CromoApi.writes == []


def test_registering_without_a_key_derives_a_stable_one_so_a_retry_does_not_duplicate():
    args = {"monto": 5000000, "concepto": "Nómina", "fecha": "2026-07-30"}
    with make_client() as client:
        payload(call(client, "registrar_ingreso", args))
        payload(call(client, "registrar_ingreso", args))
        payload(call(client, "registrar_ingreso", args | {"monto": 5000001}))
    keys = [w["key"] for w in CromoApi.writes]
    assert keys[0] and keys[0] == keys[1] and keys[2] != keys[0]


def test_natural_idempotent_writes_do_not_invent_a_key():
    with make_client() as client:
        payload(call(client, "confirmar_transaccion", {"id": "41"}))
        payload(call(client, "fijar_presupuesto", WRITE_CALLS["fijar_presupuesto"]))
    assert [w["key"] for w in CromoApi.writes] == [None, None]


def test_api_errors_become_clear_tool_errors():
    from adapters.rails_http import CromoApiError
    with make_client() as client:
        CromoApi.fail_with = CromoApiError(409, "idempotency_conflict", "esa Idempotency-Key ya se usó con otra petición")
        conflict = call(client, "confirmar_transaccion", {"id": "41", "clave_idempotencia": "k"})
        CromoApi.fail_with = CromoApiError(403, "demo_read_only", "")
        demo = call(client, "confirmar_transaccion", {"id": "41"})
        CromoApi.fail_with = CromoApiError(404, "not_found", "movimiento no encontrado")
        missing = call(client, "confirmar_transaccion", {"id": "999"})
    assert conflict.get("isError") and "clave de idempotencia" in str(conflict)
    assert demo.get("isError") and DEMO_READ_ONLY in str(demo)
    assert missing.get("isError") and "movimiento no encontrado" in str(missing)


def test_demo_reads_only_the_demo_account_and_the_owner_reads_only_his():
    reads = {"listar_transacciones": {"desde": "2026-07-01", "hasta": "2026-07-31"},
             "resumen_periodo": {"desde": "2026-07-01", "hasta": "2026-07-31"}, "deudas": {},
             "obligaciones_recurrentes": {}, "presupuesto": {}, "fuentes_de_ingreso": {}}
    with make_client() as client:
        for name, args in reads.items():
            payload(call(client, name, args, bearer=brain_token(demo=True)))
    assert set(CromoApi.accounts) == {DEMO_ID}
    with make_client() as client:
        for name, args in reads.items():
            payload(call(client, name, args))
    assert set(CromoApi.accounts) == {OWNER_ID}


def test_an_unresolvable_demo_account_never_falls_back_to_the_owners():
    with make_client(lambda: "") as client:
        result = call(client, "listar_transacciones", {"desde": "2026-07-01", "hasta": "2026-07-31"},
                      bearer=brain_token(demo=True))
    assert result.get("isError") and CromoApi.accounts == []


def test_nothing_financial_reaches_the_logs(caplog):
    caplog.set_level(logging.DEBUG)
    with make_client() as client:
        payload(call(client, "listar_transacciones", {"desde": "2026-07-01", "hasta": "2026-07-31", "texto": SECRET}))
        payload(call(client, "registrar_ingreso", {"monto": 7654321, "concepto": SECRET}))
    assert SECRET not in caplog.text and "7654321" not in caplog.text and "1100000" not in caplog.text


# --- el adaptador HTTP ---------------------------------------------------------------------------------------------

def test_the_adapter_nests_the_arguments_and_sends_who_and_the_key(monkeypatch):
    from adapters import rails_http
    seen = {}

    def fake_post(url, headers=None, json=None, timeout=None):
        seen.update(url=url, headers=headers, json=json)
        return httpx.Response(201, json={"data": {"changed": True}}, request=httpx.Request("POST", url))

    def fake_get(url, headers=None, params=None, timeout=None):
        seen.update(get_url=url, params=params)
        return httpx.Response(200, json={"data": []}, request=httpx.Request("GET", url))

    monkeypatch.setattr(rails_http.httpx, "post", fake_post)
    monkeypatch.setattr(rails_http.httpx, "get", fake_get)
    api = rails_http.RailsHttpAdapter(account_id="42")
    assert api.cromo_write("incomes", {"amount": 1}, actor="u_owner", client_id="claude-chat",
                           idempotency_key="k1") == {"data": {"changed": True}}
    assert seen["url"].endswith("/api/v1/cromo/incomes") and seen["json"] == {"cromo": {"amount": 1}}
    assert seen["headers"]["X-Cromo-Actor"] == "u_owner" and seen["headers"]["X-Cromo-Client"] == "claude-chat"
    assert seen["headers"]["Idempotency-Key"] == "k1" and seen["headers"].get("X-Account-Id", "42") == "42"
    api.cromo_get("transactions", {"from": "2026-07-01", "q": None})
    assert seen["get_url"].endswith("/api/v1/cromo/transactions") and seen["params"] == {"cromo[from]": "2026-07-01"}


def test_the_adapter_turns_api_errors_into_cromo_errors(monkeypatch):
    from adapters import rails_http

    def fake_post(url, headers=None, json=None, timeout=None):
        return httpx.Response(409, json={"errors": [{"code": "idempotency_conflict", "detail": "otra petición"}]},
                              request=httpx.Request("POST", url))

    monkeypatch.setattr(rails_http.httpx, "post", fake_post)
    with pytest.raises(rails_http.CromoApiError) as error:
        rails_http.RailsHttpAdapter(account_id="42").cromo_write("incomes", {}, actor="a", client_id="c")
    assert error.value.status == 409 and error.value.code == "idempotency_conflict"


def test_httpx_never_logs_the_arguments_of_a_cromo_read(caplog):
    """httpx registra cada URL en INFO; en las lecturas del cromo la consulta (texto, fechas) no puede quedar ahí."""
    import adapters.rails_http  # noqa: F401  instala el filtro
    caplog.set_level(logging.INFO)
    url = httpx.URL("https://api.test/api/v1/cromo/transactions", params={"cromo[q]": SECRET, "cromo[from]": "2026-07-01"})
    logging.getLogger("httpx").info('HTTP Request: %s %s "%s %d %s"', "GET", url, "HTTP/1.1", 200, "OK")
    other = httpx.URL("https://api.test/api/v1/transactions", params={"month": 7})
    logging.getLogger("httpx").info('HTTP Request: %s %s "%s %d %s"', "GET", other, "HTTP/1.1", 200, "OK")
    assert SECRET not in caplog.text and "2026-07-01" not in caplog.text
    assert "/api/v1/cromo/transactions" in caplog.text and "month=7" in caplog.text
