"""ASC-10: la herramienta MCP ascent_flujo_de_caja y el consolidado diario usan las mismas cifras nuevas de
GET /api/v1/cash_flow (tests/fixtures/flujo_de_caja_asc10_*.json, hoy = 2026-12-09, todo ficticio).

Contrato nuevo de la API (atributos): neto_total, neto_solo_pesos, neto_hoy, titular{tipo, texto, texto_en, faltante_cop,
fecha, usd_a_convertir, usd_disponibles}, tarjeta_por_pagar.por_tarjeta[]{dia_corte, dia_limite_pago, dia_habitual_pago,
proximo_pago_habitual, limite_sin_intereses, pago_esperado_corte}, proyeccion[]{ingresos_usd, ingresos_usd_cop,
ingresos_extraordinarios, obligaciones_tarjeta, tarjeta_por_pagar}, hasta_fin_de_mes.margen_libre{dolares_cop,
ingresos_esperados_usd, ingresos_esperados_usd_cop, ingresos_extraordinarios, formula}.

Decisiones que fijan estas pruebas para el constructor (el agente solo presenta; las cuentas las hace la API):
  - ascent_flujo_de_caja acepta idioma ("es" por defecto, o "en"); devuelve las cifras de la API tal cual y
    titular_texto = titular.texto (es) o titular.texto_en (en).
  - El consolidado está en español: usa titular.texto. Sin "débito" en ninguna línea.
"""
import json
from datetime import date
from pathlib import Path

import pytest

from cromo import consolidado
from tests.test_asc8_flujo_de_caja import ConFlujo, FlujoApi, make_client
from tests.test_cromo_herramientas import OWNER_ID, brain_token, call, payload

FIXTURES = Path(__file__).parent / "fixtures"
NOMBRES = ["convertir_usd", "faltante", "alcanza"]


def cargar(nombre: str) -> dict:
    return json.loads((FIXTURES / f"flujo_de_caja_asc10_{nombre}.json").read_text())


CONVERTIR, FALTANTE, ALCANZA = (cargar(n) for n in NOMBRES)
NUEVAS = ["neto_total", "neto_solo_pesos", "neto_hoy", "titular", "tarjeta_por_pagar", "proyeccion", "hasta_fin_de_mes"]


def herramienta(datos, **argumentos) -> dict:
    with make_client() as client:
        FlujoApi.data = datos
        salida = payload(call(client, "ascent_flujo_de_caja", argumentos or None))
    assert FlujoApi.cash_flow_calls == [OWNER_ID]
    return salida


def nota(datos) -> str:
    return consolidado.build(ConFlujo(datos), date(2026, 12, 9))["body"]


# ── Los fixtures son consistentes (cuentas independientes) ──────────────────────────────────────────────────────

@pytest.mark.parametrize("nombre", NOMBRES)
def test_the_asc10_cash_flow_fixtures_add_up(nombre):
    d = cargar(nombre)
    assert d["dolares"]["equivalente_cop"] == round(d["dolares"]["monto_usd"] * d["dolares"]["trm"])
    assert d["neto_total"] == d["pesos_disponibles"] + d["dolares"]["equivalente_cop"] - d["tarjeta_por_pagar"]["total"]
    assert d["neto_solo_pesos"] == d["pesos_disponibles"] - d["tarjeta_por_pagar"]["total"]
    jueves = [f for f in d["proyeccion"] if f["ingresos_usd"]]
    assert [f["fecha"] for f in jueves] == ["2026-12-10", "2026-12-17", "2026-12-24", "2026-12-31"]
    assert all(date.fromisoformat(f["fecha"]).weekday() == 3 for f in jueves)
    assert all(f["ingresos_usd_cop"] == f["ingresos_usd"] * d["dolares"]["trm"] for f in jueves)
    margen = d["hasta_fin_de_mes"]["margen_libre"]
    assert margen["ingresos_esperados_usd"] == sum(f["ingresos_usd"] for f in d["proyeccion"]) == 800
    assert margen["ingresos_esperados_usd_cop"] == sum(f["ingresos_usd_cop"] for f in d["proyeccion"])
    assert margen["dolares_cop"] == d["dolares"]["equivalente_cop"]
    titular = d["titular"]
    if titular["tipo"] == "convertir_usd":
        assert titular["usd_a_convertir"] * d["dolares"]["trm"] == titular["faltante_cop"]
        assert titular["usd_a_convertir"] <= titular["usd_disponibles"] == d["dolares"]["monto_usd"]
    if titular["tipo"] == "faltante":
        assert titular["faltante_cop"] > d["dolares"]["equivalente_cop"] and titular["usd_a_convertir"] is None


# ── CA7: la herramienta MCP responde las cifras nuevas de la API ────────────────────────────────────────────────

@pytest.mark.parametrize("datos", [CONVERTIR, FALTANTE, ALCANZA], ids=NOMBRES)
def test_tcw_asc10_ca7_ascent_flujo_de_caja_answers_the_new_figures_untouched(datos):
    """ASC-10 CA7: la herramienta devuelve neto_total, neto_solo_pesos, neto_hoy, titular, por tarjeta y margen libre tal cual."""
    out = herramienta(datos)
    for clave in NUEVAS:
        assert out[clave] == datos[clave], clave
    assert out["neto_total"] == datos["pesos_disponibles"] + datos["dolares"]["equivalente_cop"] - 1200000
    assert out["neto_solo_pesos"] == datos["pesos_disponibles"] - 1200000
    margen = out["hasta_fin_de_mes"]["margen_libre"]
    assert margen["dolares_cop"] == datos["dolares"]["equivalente_cop"]
    assert (margen["ingresos_esperados_usd"], margen["ingresos_esperados_usd_cop"], margen["ingresos_extraordinarios"]) \
        == (800, 2780800, 0)
    assert margen["formula"] == datos["hasta_fin_de_mes"]["margen_libre"]["formula"]


# ── CA1: el titular dice cuánto convertir; "te faltan" solo si no alcanza ni con dólares ────────────────────────

def test_tcw_asc10_ca1_titular_says_how_many_dollars_to_convert_in_spanish_by_default():
    """ASC-10 CA1: pesos insuficientes y dólares suficientes: titular convertir_usd, 500 USD (~$1.738.000) el 24 de diciembre."""
    out = herramienta(CONVERTIR)
    assert out["titular"]["tipo"] == "convertir_usd"
    assert (out["titular"]["usd_a_convertir"], out["titular"]["faltante_cop"], out["titular"]["fecha"]) \
        == (500, 1738000, "2026-12-24")
    assert out["titular_texto"] == CONVERTIR["titular"]["texto"]
    assert "convierte 500 USD (~$1.738.000)" in out["titular_texto"] and "24 de diciembre" in out["titular_texto"]
    assert "faltan" not in out["titular_texto"].lower()


def test_tcw_asc10_ca1_titular_in_english_uses_texto_en():
    """ASC-10 CA1: con idioma "en" el titular sale de texto_en y no mezcla el español."""
    out = herramienta(CONVERTIR, idioma="en")
    assert out["titular_texto"] == CONVERTIR["titular"]["texto_en"]
    assert out["titular_texto"] == "On December 24, convert 500 USD (~$1,738,000) to pay the card: your pesos are not enough."
    assert "convierte" not in out["titular_texto"]


@pytest.mark.parametrize("idioma, clave", [("es", "texto"), ("en", "texto_en")])
def test_tcw_asc10_ca1_titular_faltante_only_when_not_even_dollars_cover_it(idioma, clave):
    """ASC-10 CA1: sin dólares suficientes (100 USD) el titular es faltante y sí dice que faltan $1.738.000 el 24 de diciembre."""
    out = herramienta(FALTANTE, idioma=idioma)
    assert out["titular"]["tipo"] == "faltante" and out["titular"]["usd_a_convertir"] is None
    assert out["titular_texto"] == FALTANTE["titular"][clave]
    assert ("Te faltan $1.738.000" if idioma == "es" else "You are short $1,738,000") in out["titular_texto"]


@pytest.mark.parametrize("idioma, clave", [("es", "texto"), ("en", "texto_en")])
def test_tcw_asc10_ca1_titular_alcanza_when_pesos_cover_everything(idioma, clave):
    """ASC-10 CA1: con pesos de sobra el titular es alcanza, en el idioma pedido."""
    out = herramienta(ALCANZA, idioma=idioma)
    assert out["titular"]["tipo"] == "alcanza" and out["titular_texto"] == ALCANZA["titular"][clave]


def test_tcw_asc10_ca1_the_agent_does_not_rewrite_the_titular_from_the_old_shortfall():
    """ASC-10 CA1: aunque faltante (solo pesos) siga lleno, el texto es el que decidió la API, no uno armado por el agente."""
    out = herramienta(CONVERTIR)
    assert out["faltante"] == {"monto": 1738000, "fecha": "2026-12-24"}        # lo trae la API, solo pesos
    assert out["titular_texto"] == CONVERTIR["titular"]["texto"]
    assert "Faltan" not in json.dumps(out, ensure_ascii=False)


# ── CA2: por tarjeta, cuándo suele pagar y hasta cuándo sin intereses; nunca "débito automático" ────────────────

def test_tcw_asc10_ca2_each_card_carries_usual_pay_day_and_interest_free_limit():
    """ASC-10 CA2: 7248 corte 24, límite de pago 10, suele pagar el 24, sin intereses hasta 2027-01-10; 1322 el 25 y 2027-01-08."""
    por_tarjeta = {t["terminacion"]: t for t in herramienta(CONVERTIR)["tarjeta_por_pagar"]["por_tarjeta"]}
    assert por_tarjeta["7248"] == {"terminacion": "7248", "saldo": 1200000, "dia_corte": 24, "dia_limite_pago": 10,
                                   "dia_habitual_pago": 24, "proximo_pago_habitual": "2026-12-24",
                                   "limite_sin_intereses": "2027-01-10", "pago_esperado_corte": 1200000}
    assert por_tarjeta["1322"]["dia_habitual_pago"] == 25 and por_tarjeta["1322"]["limite_sin_intereses"] == "2027-01-08"


@pytest.mark.parametrize("datos", [CONVERTIR, FALTANTE, ALCANZA], ids=NOMBRES)
def test_tcw_asc10_ca2_no_automatic_debit_anywhere_in_the_tool_answer(datos):
    """ASC-10 CA2: la respuesta no habla de débito automático ni conserva proximo_debito."""
    texto = json.dumps(herramienta(datos), ensure_ascii=False).lower()
    assert "débito" not in texto and "debito" not in texto and "automátic" not in texto
    assert "proximo_debito" not in texto


def test_tcw_asc10_ca2_the_tool_description_does_not_promise_a_debit():
    """ASC-10 CA2: la descripción de la herramienta (manifiesto y servidor) ya no menciona el "próximo débito"."""
    from cromo.manifest import MANIFEST
    from tests.test_cromo_herramientas import rpc
    [entrada] = [t for t in MANIFEST["tools"] if t["name"] == "ascent_flujo_de_caja"]
    assert entrada["description"]["es"] and entrada["description"]["en"] and entrada["description"]["es"] != entrada["description"]["en"]
    assert "débito" not in entrada["description"]["es"].lower() and "debit" not in entrada["description"]["en"].lower()
    with make_client() as client:
        [herr] = [t for t in rpc(client, brain_token(), "tools/list")["tools"] if t["name"] == "ascent_flujo_de_caja"]
    assert "débito" not in herr["description"].lower() and "debito" not in herr["description"].lower()
    assert "idioma" in herr["inputSchema"]["properties"]


# ── CA3: el ingreso semanal en USD de GEM aparece en la proyección ──────────────────────────────────────────────

def test_tcw_asc10_ca3_gem_usd_income_appears_on_each_thursday_of_the_projection():
    """ASC-10 CA3: 200 USD (~$695.200 a TRM 3.476) cada jueves: 10, 17, 24 y 31 de diciembre; ningún otro día."""
    filas = herramienta(CONVERTIR)["proyeccion"]
    con_usd = [(f["fecha"], f["ingresos_usd"], f["ingresos_usd_cop"]) for f in filas if f["ingresos_usd"]]
    assert con_usd == [(d, 200, 695200) for d in ("2026-12-10", "2026-12-17", "2026-12-24", "2026-12-31")]
    assert all(f["ingresos_usd_cop"] == 0 for f in filas if not f["ingresos_usd"])


def test_tcw_asc10_ca3_the_projection_rows_keep_card_obligations_apart_from_pesos():
    """ASC-10 CA3 y CA4: una fila con obligaciones_tarjeta (150.000 el 14 dic) sube tarjeta_por_pagar y no baja saldo_cop."""
    filas = {f["fecha"]: f for f in herramienta(CONVERTIR)["proyeccion"]}
    antes, dia = filas["2026-12-13"], filas["2026-12-14"]
    assert dia["obligaciones_tarjeta"] == 150000 and dia["tarjeta_por_pagar"] == antes["tarjeta_por_pagar"] + 150000
    assert dia["saldo_cop"] == antes["saldo_cop"]


# ── CA7: el consolidado diario usa las mismas cifras ────────────────────────────────────────────────────────────

def test_tcw_asc10_ca7_consolidado_carries_neto_total_and_neto_solo_pesos():
    """ASC-10 CA7: el consolidado dice Neto total $4.776k y Neto solo en pesos $1.300k (las del fixture y de la herramienta)."""
    lineas = nota(CONVERTIR).splitlines()
    assert "- Neto total: $4.776k" in lineas
    assert "- Neto solo en pesos: $1.300k" in lineas
    assert not any(l.startswith("- Neto de hoy") for l in lineas)


@pytest.mark.parametrize("datos, neto, solo_pesos", [(FALTANTE, "$1.648k", "$1.300k"), (ALCANZA, "$7.276k", "$3.800k")],
                         ids=["faltante", "alcanza"])
def test_tcw_asc10_ca7_consolidado_figures_follow_the_cash_flow(datos, neto, solo_pesos):
    """ASC-10 CA7: con otro escenario las dos cifras cambian con la API (no son constantes)."""
    lineas = nota(datos).splitlines()
    assert f"- Neto total: {neto}" in lineas and f"- Neto solo en pesos: {solo_pesos}" in lineas


def test_tcw_asc10_ca7_consolidado_titular_is_the_spanish_text_from_the_api():
    """ASC-10 CA7 y CA1: el consolidado usa titular.texto (español) en el flujo de caja y en las alertas."""
    texto = nota(CONVERTIR)
    assert f"- Titular: {CONVERTIR['titular']['texto']}" in texto.splitlines()
    alertas = texto.split("## Alertas", 1)[1].split("## Decisiones sugeridas", 1)[0]
    assert f"- {CONVERTIR['titular']['texto']}" in alertas.splitlines()
    assert "Faltan $1.738k" not in texto and "On December" not in texto


def test_tcw_asc10_ca1_consolidado_does_not_say_you_are_short_when_dollars_cover_it():
    """ASC-10 CA1: con convertir_usd no hay alerta "Faltan" ni se aconseja aplazar gastos; con faltante sí."""
    texto = nota(CONVERTIR)
    decisiones = texto.split("## Decisiones sugeridas", 1)[1]
    assert "Faltan" not in texto and "Aplazar gastos" not in decisiones
    con_faltante = nota(FALTANTE)
    alertas = con_faltante.split("## Alertas", 1)[1].split("## Decisiones sugeridas", 1)[0]
    assert f"- {FALTANTE['titular']['texto']}" in alertas.splitlines()
    assert "Aplazar gastos no esenciales" in con_faltante.split("## Decisiones sugeridas", 1)[1]


def test_tcw_asc10_ca7_consolidado_alcanza_has_no_missing_money_alert():
    """ASC-10 CA7: con titular alcanza no hay alerta de dinero faltante ni "Aplazar gastos"."""
    texto = nota(ALCANZA)
    alertas = texto.split("## Alertas", 1)[1].split("## Decisiones sugeridas", 1)[0]
    assert ALCANZA["titular"]["texto"] not in alertas and "Faltan" not in texto
    assert "Aplazar gastos" not in texto
    assert f"- Titular: {ALCANZA['titular']['texto']}" in texto.splitlines()


def test_tcw_asc10_ca2_consolidado_lists_each_card_with_usual_pay_day_and_interest_free_limit():
    """ASC-10 CA2: una línea por tarjeta: sueles pagar el 24 / sin intereses hasta 2027-01-10 (7248) y el 25 / 2027-01-08 (1322)."""
    lineas = nota(CONVERTIR).splitlines()
    assert "- Tarjeta 7248: sueles pagar el 24, sin intereses hasta 2027-01-10" in lineas
    assert "- Tarjeta 1322: sueles pagar el 25, sin intereses hasta 2027-01-08" in lineas


@pytest.mark.parametrize("datos", [CONVERTIR, FALTANTE, ALCANZA], ids=NOMBRES)
def test_tcw_asc10_ca2_consolidado_never_says_automatic_debit(datos):
    """ASC-10 CA2: la nota no dice "débito" (ni "próximo débito") en ningún caso."""
    texto = nota(datos).lower()
    assert "débito" not in texto and "debito" not in texto and "automátic" not in texto


def test_tcw_asc10_ca3_consolidado_reports_the_expected_usd_income_and_the_free_margin_formula():
    """ASC-10 CA3 y CA7: 800 USD esperados de GEM (~$2.781k), dólares $3.476k y la fórmula del margen libre tal como llega."""
    lineas = nota(CONVERTIR).splitlines()
    assert "- Ingresos esperados en USD: 800 USD (~$2.781k)" in lineas
    assert "- Margen libre: incluye $3.476k en dólares y $2.781k esperados en USD" in lineas
    assert f"- Fórmula del margen libre: {CONVERTIR['hasta_fin_de_mes']['margen_libre']['formula']}" in lineas


def test_tcw_asc10_ca3_consolidado_dollar_figures_follow_the_cash_flow():
    """ASC-10 CA3: con 100 USD en cuenta el margen libre baja a $348k en dólares (misma API, otras cifras)."""
    lineas = nota(FALTANTE).splitlines()
    assert "- Margen libre: incluye $348k en dólares y $2.781k esperados en USD" in lineas
