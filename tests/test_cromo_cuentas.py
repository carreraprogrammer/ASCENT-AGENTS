"""ASC-7 sobre ASC-6: las herramientas de cuentas del cromo.

cuentas_y_saldos (ascent:read); crear_cuenta, registrar_saldo_inicial y convertir_en_traslado (ascent:write, auditadas
en la API e idempotentes, solo lectura en demo). Y la moneda de cada movimiento en listar_transacciones."""
import pytest

from cromo.manifest import MANIFEST
from cromo.server import DEMO_READ_ONLY
from tests.test_cromo_herramientas import DEMO_ID, OWNER_ID, CromoApi, brain_token, call, make_client, payload, rpc

ACCOUNT_WRITES = {
    "crear_cuenta": {"nombre": "Nu", "moneda": "COP"},
    "registrar_saldo_inicial": {"cuenta_id": 2, "monto": 850, "fecha": "2026-12-03"},
    "convertir_en_traslado": {"transaccion_ids": [41, 42], "cuenta_destino_id": 3},
}
ACCOUNTS = {"data": [
    {"id": "1", "type": "financial_accounts", "attributes": {
        "name": "Principal", "currency": "COP", "kind": "asset", "institution": None, "is_default": True,
        "archived": False, "balance": 1234567.0, "balance_cop": 1234567, "exchange_rate": None}},
    {"id": "2", "type": "financial_accounts", "attributes": {
        "name": "ARQ", "currency": "USD", "kind": "asset", "institution": "ARQ", "is_default": False,
        "archived": False, "balance": 850.0, "balance_cop": 2954600,
        "exchange_rate": {"currency": "USD", "rate": 3476.0, "rate_date": "2026-12-07", "source_date": "2026-12-05",
                          "fallback": True, "source": "trm"}}}],
    "meta": {"main_currency": "COP", "total_cop": 4189167, "assets_cop": 4189167, "liabilities_cop": 0,
             "note": "Incluye 850,00 USD a TRM de hoy (3.476,00)"}}


@pytest.fixture(autouse=True)
def accounts(monkeypatch):
    monkeypatch.setattr(CromoApi, "get_financial_accounts",
                        lambda self: CromoApi.reads.append((self.account_id, "financial_accounts", {})) or ACCOUNTS,
                        raising=False)


def test_the_account_tools_are_listed_and_in_the_manifest():
    with make_client() as client:
        names = {t["name"] for t in rpc(client, brain_token(), "tools/list")["tools"]}
    assert {"cuentas_y_saldos", *ACCOUNT_WRITES} <= names
    listed = {t["name"]: t["access"] for t in MANIFEST["tools"]}
    assert set(listed) == names
    assert listed["cuentas_y_saldos"] == "read" and all(listed[n] == "write" for n in ACCOUNT_WRITES)


def test_cuentas_y_saldos_gives_each_account_in_its_currency_and_the_total_in_cop():
    with make_client() as client:
        out = payload(call(client, "cuentas_y_saldos"))
    assert out["cuentas"][1] == {"id": 2, "nombre": "ARQ", "moneda": "USD", "tipo": "asset", "institucion": "ARQ",
                                 "por_defecto": False, "archivada": False, "saldo": 850.0, "saldo_cop": 2954600,
                                 "tasa": {"valor": 3476.0, "fecha": "2026-12-07", "fecha_fuente": "2026-12-05",
                                          "de_respaldo": True}}
    assert out["cuentas"][0]["tasa"] is None
    assert out["total_cop"] == 4189167 and out["activos_cop"] == 4189167 and out["pasivos_cop"] == 0
    assert out["nota"].startswith("Incluye") and out["moneda_principal"] == "COP"


@pytest.mark.parametrize("name", sorted(ACCOUNT_WRITES))
def test_account_writes_need_ascent_write(name):
    with make_client() as client:
        refused = call(client, name, ACCOUNT_WRITES[name], bearer=brain_token(scope="ascent:read"))
    assert refused.get("isError") and "ascent:write" in str(refused) and CromoApi.writes == []


@pytest.mark.parametrize("name", sorted(ACCOUNT_WRITES))
def test_account_writes_are_refused_in_demo(name):
    with make_client() as client:
        refused = call(client, name, ACCOUNT_WRITES[name], bearer=brain_token(demo=True))
    assert refused.get("isError") and DEMO_READ_ONLY in str(refused)
    assert CromoApi.writes == [] and CromoApi.accounts == []


def test_demo_reads_the_demo_accounts_only():
    with make_client() as client:
        payload(call(client, "cuentas_y_saldos", bearer=brain_token(demo=True)))
    assert CromoApi.accounts == [DEMO_ID]


def test_crear_cuenta_payload_and_audit_fields():
    with make_client() as client:
        out = payload(call(client, "crear_cuenta", {"nombre": "ARQ", "moneda": "USD", "institucion": "ARQ",
                                                    "clave_idempotencia": "c1"}))
    write = CromoApi.writes[0]
    assert write["path"] == "financial_accounts" and write["account"] == OWNER_ID
    assert write["payload"] == {"name": "ARQ", "currency": "USD", "kind": "asset", "institution": "ARQ"}
    assert write["actor"] == "u_owner" and write["client_id"] == "claude-chat" and write["key"] == "c1"
    assert out["auditoria"] == 7


def test_registrar_saldo_inicial_derives_a_stable_key():
    args = ACCOUNT_WRITES["registrar_saldo_inicial"]
    with make_client() as client:
        payload(call(client, "registrar_saldo_inicial", args))
        payload(call(client, "registrar_saldo_inicial", args))
    first, second = CromoApi.writes
    assert first["path"] == "financial_accounts/2/initial_balance"
    assert first["payload"] == {"amount": 850, "date": "2026-12-03"}
    assert first["key"] and first["key"] == second["key"]


def test_convertir_en_traslado_from_existing_movements():
    with make_client() as client:
        payload(call(client, "convertir_en_traslado", ACCOUNT_WRITES["convertir_en_traslado"]))
    write = CromoApi.writes[0]
    assert write["path"] == "transactions/convert_to_transfer"
    assert write["payload"] == {"transaction_ids": [41, 42], "to_account_id": 3}


def test_convertir_en_traslado_as_a_new_transfer_between_currencies():
    with make_client() as client:
        payload(call(client, "convertir_en_traslado", {"moneda_origen": "USD", "cuenta_destino_id": 1,
                                                       "monto_origen": 1700, "monto_destino": 5800000,
                                                       "fecha": "2026-12-10"}))
    write = CromoApi.writes[0]
    assert write["path"] == "account_transfers"
    assert write["payload"] == {"from_currency": "USD", "to_account_id": 1, "from_amount": 1700, "to_amount": 5800000,
                                "date": "2026-12-10"}
    assert write["key"]                                   # derivada: un reintento no crea otro traslado


def test_convertir_en_traslado_needs_movements_or_an_amount():
    with make_client() as client:
        refused = call(client, "convertir_en_traslado", {"cuenta_destino_id": 1})
    assert refused.get("isError") and CromoApi.writes == []


def test_listar_transacciones_shows_currency_native_amount_and_account(monkeypatch):
    original = CromoApi.cromo_get

    def with_currency(self, path, params):
        answer = original(self, path, params)
        if path == "transactions":
            answer["data"][0] |= {"currency": "USD", "original_amount": 1000.0,
                                  "financial_account": {"id": 2, "name": "ARQ", "currency": "USD"}}
        return answer
    monkeypatch.setattr(CromoApi, "cromo_get", with_currency)
    with make_client() as client:
        row = payload(call(client, "listar_transacciones", {"desde": "2026-12-01", "hasta": "2026-12-31"}))["movimientos"][0]
    assert row["moneda"] == "USD" and row["monto_original"] == 1000.0
    assert row["cuenta"] == {"id": 2, "nombre": "ARQ", "moneda": "USD"}


def test_the_tool_descriptions_say_conversion_keeps_the_movements():
    with make_client() as client:
        tools = {t["name"]: t["description"] for t in rpc(client, brain_token(), "tools/list")["tools"]}
    assert "no borra" in tools["convertir_en_traslado"].lower() and "quita" not in tools["convertir_en_traslado"]
    assert "transfer" in tools["listar_transacciones"]
