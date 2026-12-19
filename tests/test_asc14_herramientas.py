"""ASC-14 partes 1 a 4: las herramientas nuevas del cromo (manifest, scopes, payloads hacia ascent-api).

Contrato asumido con ascent-api (POST bajo /api/v1/cromo/, con Idempotency-Key y quien actua, como las demas):
(el contrato lo fijan las specs de ascent-api spec/requests/api/v1/cromo_*_spec.rb; el cliente envuelve los params en
`cromo`)
  aplicar_pago_a_obligacion   POST obligation_payments {transaction_id, obligation_id, period?: "YYYY-MM"}
                              desaplicar=true -> POST obligation_payments/unapply {transaction_id}
  registrar_pago_deuda        POST debt_payments {transaction_id, debt_id, payment_type: cuota|abono_capital, interest?}
  crear_o_editar_fuente_de_ingreso  POST income_sources {id?, name, amount, currency, cadence, expected_day_from,
                                    expected_day_to, payment_days?, day_of_week?, classification, active}
  crear_o_editar_obligacion   POST recurring_obligations + omit_periods: ["YYYY-MM"], pause_until: "YYYY-MM-DD"
  reclasificar_transaccion    POST transactions/:id/reclassify + payment_type, interest (con deuda_id)
  obligaciones_proximas       GET upcoming_obligations {days?} -> data: [{id, name, amount, due_date, period}]
Todo con doble de la API: nada de red."""
import json

import pytest

from adapters.rails_http import CromoApiError
from cromo.manifest import MANIFEST
from cromo.server import DEMO_READ_ONLY
from tests.test_cromo_herramientas import (OWNER_ID, CromoApi, brain_token, call, make_client, payload, rpc)

NUEVAS_ESCRITURA = {"aplicar_pago_a_obligacion", "registrar_pago_deuda", "crear_o_editar_fuente_de_ingreso"}
LLAMADAS = {
    "aplicar_pago_a_obligacion": {"transaccion_id": 41, "obligacion_id": 12, "periodo": "2027-01"},
    "registrar_pago_deuda": {"transaccion_id": 41, "deuda_id": 5, "tipo": "cuota"},
    "crear_o_editar_fuente_de_ingreso": {"nombre": "Quincena", "monto": 2500000, "moneda": "COP",
                                         "cadencia": "biweekly", "dia_desde": 15, "dia_hasta": 18,
                                         "clasificacion": "base", "activa": True},
}


def _escrituras(client, name, args, **extra):
    payload(call(client, name, args | extra))
    return CromoApi.writes


@pytest.mark.parametrize("name", sorted(NUEVAS_ESCRITURA | {"preguntar_al_agente"}))
def test_tcw_asc14_ca_new_tools_are_listed_in_the_server_and_the_manifest_with_description_in_both_languages(name):
    """ASC-14 CA1: las 4 herramientas nuevas aparecen en el servidor MCP y en el manifest con es y en."""
    with make_client() as client:
        names = {t["name"] for t in rpc(client, brain_token(), "tools/list")["tools"]}
    assert name in names
    listed = {t["name"]: t for t in MANIFEST["tools"]}
    assert name in listed
    assert listed[name]["description"]["es"] and listed[name]["description"]["en"]


def test_tcw_asc14_ca_manifest_scopes_preguntar_is_read_and_the_other_three_are_write():
    """ASC-14 CA4.1 y CA1.3/2.x/3.2: preguntar_al_agente es ascent:read; las otras tres, ascent:write."""
    acceso = {t["name"]: t["access"] for t in MANIFEST["tools"]}
    assert acceso["preguntar_al_agente"] == "read"
    assert {n: acceso[n] for n in NUEVAS_ESCRITURA} == {n: "write" for n in NUEVAS_ESCRITURA}


@pytest.mark.parametrize("name", sorted(NUEVAS_ESCRITURA))
def test_tcw_asc14_ca_a_read_only_token_cannot_use_the_new_write_tools(name):
    """ASC-14 CA1.4/2.6/3.2: un token solo ascent:read es rechazado y no se escribe nada."""
    with make_client() as client:
        refused = call(client, name, LLAMADAS[name], bearer=brain_token(scope="ascent:read"))
    assert refused.get("isError") and "ascent:write" in str(refused)
    assert CromoApi.writes == []


@pytest.mark.parametrize("name", sorted(NUEVAS_ESCRITURA))
def test_tcw_asc14_ca_the_new_write_tools_are_refused_in_demo_before_touching_any_account(name):
    """ASC-14 CA1.4/2.6/3.2: la cuenta demo nunca se escribe ni se mezcla con la real."""
    with make_client() as client:
        refused = call(client, name, LLAMADAS[name], bearer=brain_token(demo=True))
    assert refused.get("isError") and DEMO_READ_ONLY in str(refused)
    assert CromoApi.writes == [] and CromoApi.accounts == []


@pytest.mark.parametrize("name", sorted(NUEVAS_ESCRITURA))
def test_tcw_asc14_ca_the_new_write_tools_carry_who_and_the_idempotency_key(name):
    """ASC-14 CA1.3/2.6/3.2: quien actua y la misma clave de idempotencia viajan a la API (auditoria e idempotencia)."""
    with make_client() as client:
        out = payload(call(client, name, LLAMADAS[name] | {"clave_idempotencia": f"k-{name}"}))
    w = CromoApi.writes[0]
    assert (w["account"], w["actor"], w["client_id"], w["key"]) == (OWNER_ID, "u_owner", "claude-chat", f"k-{name}")
    assert out["cambio"] is True and out["auditoria"] == 7


@pytest.mark.parametrize("name", sorted(NUEVAS_ESCRITURA))
def test_tcw_asc14_ca_without_a_key_a_retry_derives_the_same_one(name):
    """ASC-14 CA1.3: sin clave, repetir la misma llamada deriva la misma clave (no duplica); otra llamada, otra clave."""
    cambiada = {k: (v + 1 if isinstance(v, int) and not isinstance(v, bool) else v) for k, v in LLAMADAS[name].items()}
    with make_client() as client:
        payload(call(client, name, LLAMADAS[name]))
        payload(call(client, name, LLAMADAS[name]))
        payload(call(client, name, cambiada))
    claves = [w["key"] for w in CromoApi.writes]
    assert claves[0] and claves[0] == claves[1] and claves[2] != claves[0]


def test_tcw_asc14_ca1_3_aplicar_pago_a_obligacion_sends_the_obligation_and_the_period():
    """ASC-14 CA1.3: transaccion, obligacion y periodo YYYY-MM van a transactions/41/apply_to_obligation."""
    with make_client() as client:
        w = _escrituras(client, "aplicar_pago_a_obligacion", LLAMADAS["aplicar_pago_a_obligacion"])[0]
    assert w["path"] == "obligation_payments"
    assert w["payload"] == {"transaction_id": 41, "obligation_id": 12, "period": "2027-01"}


def test_tcw_asc14_ca1_3_the_period_is_optional():
    """ASC-14 CA1.3: sin periodo no se manda (la API usa el vencimiento mas cercano sin cubrir)."""
    with make_client() as client:
        w = _escrituras(client, "aplicar_pago_a_obligacion", {"transaccion_id": 41, "obligacion_id": 12})[0]
    assert w["payload"] == {"transaction_id": 41, "obligation_id": 12}


def test_tcw_asc14_ca1_3_desaplicar_goes_to_the_unapply_endpoint_without_deleting():
    """ASC-14 CA1.3: desaplicar usa obligation_payments/unapply con solo la transaccion (nada de borrar)."""
    with make_client() as client:
        w = _escrituras(client, "aplicar_pago_a_obligacion",
                        {"transaccion_id": 41, "obligacion_id": 12, "desaplicar": True})[0]
    assert w["path"] == "obligation_payments/unapply"
    assert w["payload"] == {"transaction_id": 41}


@pytest.mark.parametrize("periodo", ["2027-1", "2027/01", "enero 2027", "2027-13", "27-01"])
def test_tcw_asc14_ca1_3_a_period_that_is_not_yyyy_mm_is_refused_without_writing(periodo):
    """ASC-14 CA1.3: periodo con formato distinto de YYYY-MM se rechaza antes de escribir."""
    with make_client() as client:
        refused = call(client, "aplicar_pago_a_obligacion",
                       {"transaccion_id": 41, "obligacion_id": 12, "periodo": periodo})
    assert refused.get("isError") and "YYYY-MM" in str(refused)
    assert CromoApi.writes == []


def test_tcw_asc14_ca1_4_a_foreign_account_transaction_answers_not_found_as_a_tool_error():
    """ASC-14 CA1.4: la API responde 404 para una transaccion de otra cuenta y la herramienta lo dice."""
    with make_client() as client:
        CromoApi.fail_with = CromoApiError(404, "not_found", "movimiento no encontrado")
        out = call(client, "aplicar_pago_a_obligacion", {"transaccion_id": 999, "obligacion_id": 12})
    assert out.get("isError") and "movimiento no encontrado" in str(out)


def test_tcw_asc14_ca2_1_registrar_pago_deuda_sends_debt_type_and_optional_interest():
    """ASC-14 CA2.1/2.2: cuota sin intereses indicados, cuota con intereses y abono_capital."""
    with make_client() as client:
        payload(call(client, "registrar_pago_deuda", {"transaccion_id": 41, "deuda_id": 5}))
        payload(call(client, "registrar_pago_deuda",
                     {"transaccion_id": 41, "deuda_id": 5, "tipo": "cuota", "intereses": 30000}))
        payload(call(client, "registrar_pago_deuda", {"transaccion_id": 41, "deuda_id": 5, "tipo": "abono_capital"}))
    cuotas_defecto, cuota_con_intereses, abono = CromoApi.writes
    assert cuotas_defecto["path"] == "debt_payments"
    assert cuotas_defecto["payload"] == {"transaction_id": 41, "debt_id": 5, "payment_type": "cuota"}
    assert cuota_con_intereses["payload"] == {"transaction_id": 41, "debt_id": 5, "payment_type": "cuota", "interest": 30000}
    assert abono["payload"] == {"transaction_id": 41, "debt_id": 5, "payment_type": "abono_capital"}


def test_tcw_asc14_ca2_1_registrar_pago_deuda_returns_the_api_split_untouched():
    """ASC-14 CA2.1/2.3: la respuesta trae saldo antes/despues, intereses/capital y la nota; la herramienta no recalcula."""
    registro = {"balance_before": 1000000, "balance_after": 920000, "interest": 20000, "principal": 80000,
                "note": "la deuda no tiene tasa: todo a capital"}
    with make_client() as client:
        original = CromoApi.cromo_write

        def con_registro(self, path, body, **kw):
            respuesta = original(self, path, body, **kw)
            respuesta["data"]["record"] = registro
            return respuesta

        CromoApi.cromo_write = con_registro
        try:
            out = payload(call(client, "registrar_pago_deuda", {"transaccion_id": 41, "deuda_id": 5}))
        finally:
            CromoApi.cromo_write = original
    assert out["registro"] == registro


@pytest.mark.parametrize("tipo", ["pago", "capital", "", "CUOTA "])
def test_tcw_asc14_ca2_registrar_pago_deuda_refuses_an_unknown_type_without_writing(tipo):
    """ASC-14 CA2: solo cuota o abono_capital; otro valor se rechaza antes de escribir."""
    with make_client() as client:
        refused = call(client, "registrar_pago_deuda", {"transaccion_id": 41, "deuda_id": 5, "tipo": tipo})
    assert refused.get("isError") and "abono_capital" in str(refused)
    assert CromoApi.writes == []


def test_tcw_asc14_ca2_4_reclasificar_with_a_debt_carries_the_payment_type_and_interest():
    """ASC-14 CA2.4: reclasificar_transaccion con deuda_id acepta tipo_pago e intereses (misma logica que
    registrar_pago_deuda)."""
    with make_client() as client:
        payload(call(client, "reclasificar_transaccion",
                     {"id": "41", "deuda_id": 5, "tipo_pago": "abono_capital"}))
        payload(call(client, "reclasificar_transaccion",
                     {"id": "41", "deuda_id": 5, "tipo_pago": "cuota", "intereses": 30000}))
    primero, segundo = CromoApi.writes
    assert primero["path"] == "transactions/41/reclassify"
    assert primero["payload"] == {"debt_id": 5, "payment_type": "abono_capital"}
    assert segundo["payload"] == {"debt_id": 5, "payment_type": "cuota", "interest": 30000}


def test_tcw_asc14_ca2_4_reclasificar_with_only_a_debt_leaves_the_default_type_to_the_api():
    """ASC-14 CA2.4: sin tipo_pago el cuerpo sigue siendo el de antes ({debt_id}); la API aplica cuota por defecto."""
    with make_client() as client:
        payload(call(client, "reclasificar_transaccion", {"id": "41", "deuda_id": 5}))
    assert CromoApi.writes[0]["payload"] == {"debt_id": 5}


def test_tcw_asc14_ca2_4_reclasificar_refuses_an_unknown_payment_type():
    """ASC-14 CA2.4: tipo_pago distinto de cuota o abono_capital se rechaza sin escribir."""
    with make_client() as client:
        refused = call(client, "reclasificar_transaccion", {"id": "41", "deuda_id": 5, "tipo_pago": "otro"})
    assert refused.get("isError") and CromoApi.writes == []


def test_tcw_asc14_ca3_1_crear_o_editar_obligacion_sends_skipped_periods_and_pause():
    """ASC-14 CA3.1: omitir_periodos y pausar_hasta viajan como omit_periods y pause_until; la obligacion sigue activa."""
    with make_client() as client:
        payload(call(client, "crear_o_editar_obligacion", {"id": 12, "omitir_periodos": ["2027-01"]}))
        payload(call(client, "crear_o_editar_obligacion", {"id": 12, "pausar_hasta": "2027-01-31"}))
    omitir, pausar = CromoApi.writes
    assert omitir["path"] == "recurring_obligations"
    assert omitir["payload"] == {"id": 12, "omit_periods": ["2027-01"]}
    assert pausar["payload"] == {"id": 12, "pause_until": "2027-01-31"}


@pytest.mark.parametrize("args", [{"omitir_periodos": ["2027-1"]}, {"omitir_periodos": ["2027-01", "enero"]},
                                  {"pausar_hasta": "31/01/2027"}, {"pausar_hasta": "2027-02-30"}])
def test_tcw_asc14_ca3_1_invalid_periods_or_dates_are_refused_without_writing(args):
    """ASC-14 CA3.1: periodos que no son YYYY-MM o fechas que no son YYYY-MM-DD validas no llegan a la API."""
    with make_client() as client:
        refused = call(client, "crear_o_editar_obligacion", {"id": 12} | args)
    assert refused.get("isError") and CromoApi.writes == []


def test_tcw_asc14_ca3_2_fuente_de_ingreso_sends_every_field_to_income_sources():
    """ASC-14 CA3.2: monto, moneda, cadencia, dias, clasificacion y activa."""
    with make_client() as client:
        w = _escrituras(client, "crear_o_editar_fuente_de_ingreso", LLAMADAS["crear_o_editar_fuente_de_ingreso"])[0]
    assert w["path"] == "income_sources"
    assert w["payload"] == {"name": "Quincena", "amount": 2500000, "currency": "COP", "cadence": "biweekly",
                            "expected_day_from": 15, "expected_day_to": 18, "classification": "base", "active": True}


def test_tcw_asc14_ca3_2_fuente_de_ingreso_edits_by_id_and_needs_an_id_or_a_name():
    """ASC-14 CA3.2: con id edita (solo lo que se pasa); sin id ni nombre se rechaza sin escribir."""
    with make_client() as client:
        payload(call(client, "crear_o_editar_fuente_de_ingreso", {"id": 2, "monto": 2600000}))
        refused = call(client, "crear_o_editar_fuente_de_ingreso", {"monto": 1})
    assert CromoApi.writes[0]["payload"] == {"id": 2, "amount": 2600000}
    assert refused.get("isError") and len(CromoApi.writes) == 1


def test_tcw_asc14_ca3_2_an_unknown_cadence_comes_back_as_the_api_422_detail():
    """ASC-14 CA3.2: la API responde 422 a una cadencia desconocida y la herramienta lo dice con su detalle."""
    with make_client() as client:
        CromoApi.fail_with = CromoApiError(422, "validation_error", "cadencia desconocida: cada_luna")
        out = call(client, "crear_o_editar_fuente_de_ingreso", {"nombre": "X", "cadencia": "cada_luna"})
    assert out.get("isError") and "cadencia desconocida" in str(out)


def test_tcw_asc14_ca_there_is_still_no_delete_tool():
    """ASC-14 (limites): las herramientas nuevas no abren ningun borrado."""
    with make_client() as client:
        names = {t["name"] for t in rpc(client, brain_token(), "tools/list")["tools"]}
    assert not any(word in n for n in names for word in ("borrar", "eliminar", "delete", "desaplicar"))


def test_tcw_asc14_ca3_3_fuente_de_ingreso_sends_the_payment_days_and_the_weekday():
    """ASC-14 CA3.3: una fuente quincenal manda sus dias de pago (payment_days) y, si aplica, day_of_week."""
    with make_client() as client:
        payload(call(client, "crear_o_editar_fuente_de_ingreso",
                     {"nombre": "Quincena", "cadencia": "biweekly", "dias_de_pago": [7, 22]}))
        payload(call(client, "crear_o_editar_fuente_de_ingreso",
                     {"nombre": "Semanal", "cadencia": "weekly", "dia_de_semana": 5}))
    quincena, semanal = CromoApi.writes
    assert quincena["payload"] == {"name": "Quincena", "cadence": "biweekly", "payment_days": [7, 22]}
    assert semanal["payload"] == {"name": "Semanal", "cadence": "weekly", "day_of_week": 5}


def test_tcw_asc14_ca1_1_obligaciones_proximas_asks_the_api_for_upcoming_obligations(monkeypatch):
    """ASC-14 CA1.1: obligaciones_proximas lee GET upcoming_obligations {days} (la API ya excluye los periodos cubiertos,
    omitidos y pausados) y no recalcula vencimientos con las obligaciones recurrentes."""
    pedidos = []

    def cromo_get(self, path, params):
        pedidos.append((self.account_id, path, params))
        return {"data": [{"id": 12, "name": "Credito moto", "amount": 800000, "due_date": "2026-12-29",
                          "period": "2026-12"},
                         {"id": 13, "name": "Internet", "amount": 90000, "due_date": "2027-01-12", "period": "2027-01"}]}

    monkeypatch.setattr(CromoApi, "cromo_get", cromo_get)
    recalculos = []
    monkeypatch.setattr(CromoApi, "get_recurring_obligations", lambda self: recalculos.append(1) or [], raising=False)
    with make_client() as client:
        result = call(client, "obligaciones_proximas", {"dias": 30}, bearer=brain_token(scope="ascent:read"))
    assert not result.get("isError"), result
    filas = [json.loads(c["text"]) for c in result["content"]]
    out = filas[0] if len(filas) == 1 and isinstance(filas[0], list) else filas
    assert recalculos == []
    assert pedidos == [(OWNER_ID, "upcoming_obligations", {"days": 30})]
    assert out == [{"nombre": "Credito moto", "monto": 800000, "vence": "2026-12-29", "periodo": "2026-12"},
                   {"nombre": "Internet", "monto": 90000, "vence": "2027-01-12", "periodo": "2027-01"}]
