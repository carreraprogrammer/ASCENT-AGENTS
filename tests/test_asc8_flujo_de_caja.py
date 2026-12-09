"""ASC-8 CA4 y consolidado: la herramienta MCP ascent_flujo_de_caja, el adaptador que lee GET /api/v1/cash_flow y el
consolidado diario con las mismas cifras. Datos ficticios de tests/fixtures/flujo_de_caja_*.json (hoy = 2026-12-09).

Contrato (el del plan de ASC-8): pesos_disponibles, dolares{monto_usd, equivalente_cop, trm, fecha_trm},
tarjeta_por_pagar{total, por_tarjeta[], proximo_debito}, neto_hoy, proyeccion[]{fecha, ingresos, obligaciones,
debito_tarjeta, saldo_cop}, proximo_ingreso{fecha, fuente}, punto_mas_bajo{fecha, saldo}, faltante{monto, fecha}|null,
hasta_fin_de_mes{fecha_fin, punto_mas_bajo, faltante}. La API del agente expone get_cash_flow() -> ese diccionario."""
import json
from datetime import date
from pathlib import Path

import pytest
from starlette.testclient import TestClient

import adapters.rails_http as rails_http
from cromo import consolidado
from cromo.manifest import MANIFEST
from cromo.server import DemoAccount, make_server
from cromo.tokens import BrainTokenVerifier, Keys
from tests.gmail_fakes import FakeResponse
from tests.test_cromo import FakeApi, ISSUER, JWKS, RESOURCE
from tests.test_cromo_herramientas import DEMO_ID, OWNER_ID, CromoApi, brain_token, call, payload, rpc

FIXTURES = Path(__file__).parent / "fixtures"
NOMBRES = ["flujo_de_caja_con_faltante", "flujo_de_caja_sin_faltante"]


def cargar(nombre: str) -> dict:
    return json.loads((FIXTURES / f"{nombre}.json").read_text())


CON_FALTANTE, SIN_FALTANTE = cargar(NOMBRES[0]), cargar(NOMBRES[1])
CONTRATO = ["pesos_disponibles", "dolares", "tarjeta_por_pagar", "neto_hoy", "proyeccion", "proximo_ingreso",
            "punto_mas_bajo", "faltante", "hasta_fin_de_mes"]


# ── Los fixtures son consistentes (se verifican con cuentas independientes) ─────────────────────────────────────

@pytest.mark.parametrize("nombre", NOMBRES)
def test_the_cash_flow_fixtures_add_up(nombre):
    d = cargar(nombre)
    assert list(d) == CONTRATO
    assert d["dolares"]["equivalente_cop"] == round(d["dolares"]["monto_usd"] * d["dolares"]["trm"])
    tarjetas = d["tarjeta_por_pagar"]
    assert tarjetas["total"] == sum(t["saldo"] for t in tarjetas["por_tarjeta"])
    assert d["neto_hoy"] == d["pesos_disponibles"] - tarjetas["total"]      # los dólares no entran en pesos ni en neto
    filas = d["proyeccion"]
    assert filas[0]["saldo_cop"] == d["pesos_disponibles"] and filas[-1]["fecha"] == d["hasta_fin_de_mes"]["fecha_fin"]
    for antes, fila in zip(filas, filas[1:]):
        assert fila["saldo_cop"] == antes["saldo_cop"] + fila["ingresos"] - fila["obligaciones"] - fila["debito_tarjeta"]
    assert sum(f["debito_tarjeta"] for f in filas) == tarjetas["total"]
    assert [f["fecha"] for f in filas if f["debito_tarjeta"]] == [tarjetas["proximo_debito"]]
    ingreso = d["proximo_ingreso"]["fecha"]
    assert next(f for f in filas if f["ingresos"])["fecha"] == ingreso
    antes_del_ingreso = [f for f in filas if f["fecha"] < ingreso]
    bajo = min(antes_del_ingreso, key=lambda f: (f["saldo_cop"], f["fecha"]))
    assert d["punto_mas_bajo"] == {"fecha": bajo["fecha"], "saldo": bajo["saldo_cop"]}
    assert d["faltante"] == ({"monto": -bajo["saldo_cop"], "fecha": bajo["fecha"]} if bajo["saldo_cop"] < 0 else None)
    mes = min(filas, key=lambda f: (f["saldo_cop"], f["fecha"]))
    assert d["hasta_fin_de_mes"]["punto_mas_bajo"] == {"fecha": mes["fecha"], "saldo": mes["saldo_cop"]}


# ── El adaptador lee el endpoint ────────────────────────────────────────────────────────────────────────────────

def test_tcw_asc8_ca4_the_adapter_reads_the_cash_flow_endpoint(monkeypatch):
    """ASC-8 CA4: RailsHttpAdapter.get_cash_flow() lee GET /api/v1/cash_flow y devuelve el contrato."""
    visto = []

    def fake_get(url, headers=None, params=None, timeout=None, **_kw):
        visto.append((url, headers))
        return FakeResponse(200, {"data": CON_FALTANTE})

    monkeypatch.setattr(rails_http.httpx, "get", fake_get)
    assert rails_http.RailsHttpAdapter("7").get_cash_flow() == CON_FALTANTE
    [(url, headers)] = visto
    assert url.endswith("/api/v1/cash_flow") and headers["Authorization"].startswith("Bearer ")


# ── La herramienta MCP ──────────────────────────────────────────────────────────────────────────────────────────

class FlujoApi(CromoApi):
    """CromoApi de ASC-7 + get_cash_flow. data es lo que responde la API."""
    data = CON_FALTANTE
    cash_flow_calls: list = []

    def get_cash_flow(self):
        FlujoApi.cash_flow_calls.append(self.account_id)
        return FlujoApi.data


def make_client():
    CromoApi.accounts, CromoApi.reads, CromoApi.writes, CromoApi.fail_with = [], [], [], None
    FlujoApi.cash_flow_calls, FlujoApi.data = [], CON_FALTANTE
    verifier = BrainTokenVerifier(Keys("https://brain.test/jwks", fetch=lambda url: JWKS), ISSUER, RESOURCE)
    server = make_server(FlujoApi, verifier, ISSUER, RESOURCE, demo_account=DemoAccount(lambda: DEMO_ID))
    return TestClient(server.streamable_http_app(stateless_http=True, json_response=True, host="0.0.0.0"),
                      base_url="https://ascent.test")


def test_tcw_asc8_ca4_ascent_flujo_de_caja_is_listed_and_in_the_manifest_as_read():
    """ASC-8 CA4: ascent_flujo_de_caja aparece en el MCP y en el manifiesto (lectura, descripción en es y en)."""
    with make_client() as client:
        names = {t["name"] for t in rpc(client, brain_token(), "tools/list")["tools"]}
    assert "ascent_flujo_de_caja" in names
    [entrada] = [t for t in MANIFEST["tools"] if t["name"] == "ascent_flujo_de_caja"]
    assert entrada["access"] == "read"
    assert entrada["description"]["es"] and entrada["description"]["en"]
    assert entrada["description"]["es"] != entrada["description"]["en"]
    assert {t["name"] for t in MANIFEST["tools"]} == names             # el manifiesto sigue igual al servidor


@pytest.mark.parametrize("datos", [CON_FALTANTE, SIN_FALTANTE], ids=["con_faltante", "sin_faltante"])
def test_tcw_asc8_ca4_ascent_flujo_de_caja_answers_the_contract_figures(datos):
    """ASC-8 CA4: ascent_flujo_de_caja responde pesos, dólares con TRM, tarjeta por pagar, neto, proyección y faltante."""
    with make_client() as client:
        FlujoApi.data = datos
        out = payload(call(client, "ascent_flujo_de_caja"))
    for clave in CONTRATO:
        assert out[clave] == datos[clave], clave
    assert out["dolares"] == {"monto_usd": 850.0, "equivalente_cop": 3315000, "trm": 3900.0, "fecha_trm": "2026-12-09"}
    assert out["tarjeta_por_pagar"]["proximo_debito"] == "2026-12-26"
    assert len(out["proyeccion"]) == 23 and out["proximo_ingreso"]["fuente"] == "Salario Ficticio"
    assert FlujoApi.cash_flow_calls == [OWNER_ID]


def test_tcw_asc8_ca4_ascent_flujo_de_caja_in_the_negative_case_says_how_much_is_missing_and_when():
    """ASC-8 CA4: con saldo negativo antes del próximo ingreso, dice cuánto falta y qué día."""
    with make_client() as client:
        out = payload(call(client, "ascent_flujo_de_caja"))
    assert out["punto_mas_bajo"] == {"fecha": "2026-12-29", "saldo": -650000}
    assert out["faltante"] == {"monto": 650000, "fecha": "2026-12-29"}
    assert out["hasta_fin_de_mes"]["faltante"] == {"monto": 650000, "fecha": "2026-12-29"}


def test_tcw_asc8_ca4_ascent_flujo_de_caja_works_with_the_read_scope_alone():
    """ASC-8 CA4: la herramienta es de lectura: basta ascent:read y no escribe nada."""
    with make_client() as client:
        out = payload(call(client, "ascent_flujo_de_caja", bearer=brain_token(scope="ascent:read")))
    assert out["neto_hoy"] == 1750000 and CromoApi.writes == []


def test_tcw_asc8_ca4_ascent_flujo_de_caja_reads_the_demo_account_in_demo_mode():
    """ASC-8 CA4: con el claim demo, lee la cuenta demo y solo esa."""
    with make_client() as client:
        payload(call(client, "ascent_flujo_de_caja", bearer=brain_token(demo=True)))
    assert FlujoApi.cash_flow_calls == [DEMO_ID] and CromoApi.accounts == [DEMO_ID]


# ── El consolidado diario usa las mismas cifras ─────────────────────────────────────────────────────────────────

class ConFlujo(FakeApi):
    def __init__(self, datos):
        self.datos = datos

    def get_cash_flow(self):
        return self.datos


def nota(datos) -> str:
    return consolidado.build(ConFlujo(datos), date(2026, 12, 9))["body"]


def test_tcw_asc8_consolidado_uses_the_same_figures_as_the_cash_flow_card():
    """ASC-8 CA4: el consolidado trae pesos disponibles, neto, tarjeta por pagar con su débito y lo que falta."""
    texto = nota(CON_FALTANTE)
    lineas = texto.splitlines()
    assert "- Pesos disponibles: $3.200k" in lineas
    assert "- Neto de hoy: $1.750k" in lineas
    assert "- Tarjeta por pagar: $1.450k, próximo débito 2026-12-26" in lineas
    alertas = texto.split("## Alertas", 1)[1].split("## Decisiones sugeridas", 1)[0]
    faltan = [l for l in alertas.splitlines() if "$650k" in l]
    assert len(faltan) == 1 and "2026-12-29" in faltan[0] and "2026-12-30" in faltan[0]
    # el margen libre viejo (compromisos del mes) ya no contradice a la tarjeta de flujo de caja
    assert "El margen libre está en negativo" not in texto


def test_tcw_asc8_consolidado_without_a_shortfall_has_no_missing_money_alert():
    """ASC-8 CA4: sin faltante, el consolidado no avisa de dinero faltante y sus cifras cambian con el flujo de caja."""
    texto = nota(SIN_FALTANTE)
    lineas = texto.splitlines()
    assert "- Pesos disponibles: $7.000k" in lineas and "- Neto de hoy: $5.550k" in lineas
    assert "- Tarjeta por pagar: $1.450k, próximo débito 2026-12-26" in lineas
    assert "Faltan" not in texto and "El margen libre está en negativo" not in texto


@pytest.mark.parametrize("datos", [CON_FALTANTE, SIN_FALTANTE], ids=["con_faltante", "sin_faltante"])
def test_tcw_asc8_consolidado_note_carries_no_movements_and_no_account_data(datos):
    """ASC-8 CA4: la nota del cerebro sigue sin movimientos ni datos de cuentas (terminaciones, saldos por tarjeta, USD)."""
    texto = nota(datos)
    assert "- Neto de hoy: " in texto                  # la nota sí trae las cifras agregadas del flujo de caja
    for prohibido in ("7248", "1322", "$1.000k", "$450k", "850", "3.315", "3900", "Salario Ficticio",
                      "CONCEPTO-SECRETO", "987", "123456789"):
        assert prohibido not in texto, prohibido
    assert "Principal" not in texto


def test_tcw_asc8_consolidado_still_builds_when_the_api_has_no_cash_flow():
    """ASC-8 CA4: una API sin get_cash_flow no rompe el consolidado (la nota de siempre)."""
    texto = consolidado.build(FakeApi(), date(2026, 12, 9))["body"]
    assert "## Totales del mes" in texto and "Pesos disponibles" not in texto
