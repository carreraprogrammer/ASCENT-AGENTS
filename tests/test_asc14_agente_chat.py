"""ASC-14 Parte 4: preguntar_al_agente (solo lectura, sin estado, con tope de costo) y el razonamiento breve que se
guarda al clasificar.

Contrato asumido (modulo nuevo agents/ask_agent.py):
  MAX_ITERATIONS: int              tope de iteraciones del modelo por llamada (el costo por llamada)
  MAX_REASONING_CHARS == 280       longitud maxima del razonamiento guardado
  TOOLS / build_tool_map(api, idioma="es")  herramientas del agente: solo de lectura (get_*/list_*/search_*)
  ask(pregunta, transaccion_ids=None, *, api, provider, idioma="es") -> {"respuesta": str, "cortado": bool}
      llama provider.run_agent(...) sin prior_messages y con max_iterations=MAX_ITERATIONS
  tool_map["get_transaccion"]({"id": N}) -> {"id", "concepto", "categoria", "subcategoria", "razonamiento"}; sin
      metadata.classification_reasoning devuelve "sin razonamiento guardado" ("no saved reasoning" con idioma en)
  GET cromo/transactions/:id de ascent-api -> {"data": {..., "metadata": {...}}}
El razonamiento lo escribe el modelo en metadata.classification_reasoning al clasificar (agents/gmail_push.py) y
_prepare_transaction lo recorta a MAX_REASONING_CHARS. El modelo es un doble."""
import re

import pytest

import importlib

from agents import gmail_push
from tests.test_cromo_herramientas import (DEMO_ID, OWNER_ID, CromoApi, brain_token, call, make_client, payload)

class _ModuloPerezoso:
    """agents.ask_agent se importa al usarlo: sin el modulo cada prueba falla por si sola (no la coleccion entera)."""

    def __getattr__(self, nombre):
        return getattr(importlib.import_module("agents.ask_agent"), nombre)

    def __setattr__(self, nombre, valor):
        setattr(importlib.import_module("agents.ask_agent"), nombre, valor)


ask_agent = _ModuloPerezoso()
RAZON ="Comercio de comida rapida; el patron del usuario lo manda a comida (3 de 3)."


class ApiLectura:
    """Doble de la API de lectura de una cuenta: cualquier escritura revienta."""

    def __init__(self, filas):
        self.filas, self.lecturas = filas, []

    def cromo_get(self, path, params):
        self.lecturas.append((path, params))
        tid = path.rsplit("/", 1)[-1]
        return {"data": self.filas[tid]}

    def cromo_write(self, *a, **k):
        raise AssertionError("el agente de chat no escribe")

    def __getattr__(self, name):
        if name.startswith(("create_", "update_", "delete_", "confirm_", "register_", "set_")):
            raise AssertionError(f"escritura prohibida: {name}")
        raise AttributeError(name)


def fila(id_, razon=None):
    metadata = {"classification_reasoning": razon} if razon else {}
    return {"id": id_, "concept": "COMIDA RAPIDA", "amount": 25000, "transaction_type": "expense",
            "category": {"name": "Flexible"}, "subcategory": {"name": "Comida"}, "metadata": metadata}


class Modelo:
    """Doble del proveedor LLM: guarda cada run_agent y responde lo programado."""

    def __init__(self, respuesta="Lo clasifique como comida por tu historial."):
        self.llamadas, self.respuesta = [], respuesta

    def run_agent(self, **kw):
        self.llamadas.append(kw)
        return self.respuesta

    def simple_complete(self, *a, **k):
        raise AssertionError("no se usa")


def test_tcw_asc14_ca4_1_the_agent_reads_the_saved_classification_and_reasoning():
    """ASC-14 CA4.1: la herramienta del agente devuelve clasificacion y razonamiento guardado de la transaccion."""
    api = ApiLectura({"41": fila(41, RAZON)})
    out = ask_agent.build_tool_map(api)["get_transaccion"]({"id": 41})
    assert api.lecturas[0][0] == "transactions/41"
    assert (out["categoria"], out["subcategoria"], out["razonamiento"]) == ("Flexible", "Comida", RAZON)


def test_tcw_asc14_ca4_4_old_transactions_answer_no_saved_reasoning_in_spanish_and_english():
    """ASC-14 CA4.4: un movimiento viejo (sin razonamiento) responde 'sin razonamiento guardado' / 'no saved reasoning'."""
    api = ApiLectura({"7": fila(7)})
    tool = ask_agent.build_tool_map(api)["get_transaccion"]
    assert tool({"id": 7})["razonamiento"] == "sin razonamiento guardado"
    assert ask_agent.build_tool_map(api, idioma="en")["get_transaccion"]({"id": 7})["razonamiento"] == \
        "no saved reasoning"


def test_tcw_asc14_ca4_1_ask_passes_the_question_and_the_transaction_ids_to_the_model():
    """ASC-14 CA4.1: la pregunta y los ids llegan al modelo; la respuesta vuelve intacta."""
    modelo = Modelo()
    out = ask_agent.ask("Por que clasificaste esto como comida?", [41], api=ApiLectura({}), provider=modelo)
    inicial = modelo.llamadas[0]["initial_message"]
    assert "Por que clasificaste esto como comida?" in inicial and "41" in inicial
    assert out == {"respuesta": "Lo clasifique como comida por tu historial.", "cortado": False}


def test_tcw_asc14_ca4_2_the_agent_has_only_read_tools_and_never_writes_when_a_change_is_suggested():
    """ASC-14 CA4.2: ninguna herramienta de escritura registrada; pedir un cambio devuelve propuesta, 0 escrituras."""
    modelo = Modelo("Propongo reclasificarla a Transporte; usa reclasificar_transaccion si estas de acuerdo.")
    api = ApiLectura({"41": fila(41, RAZON)})
    out = ask_agent.ask("Cambiala a transporte", [41], api=api, provider=modelo)
    llamada = modelo.llamadas[0]
    nombres = {t["name"] for t in llamada["tools"]}
    assert nombres and nombres == set(llamada["tool_map"]) == {t["name"] for t in ask_agent.TOOLS}
    assert all(re.match(r"(get|list|search)_", n) for n in nombres), nombres
    assert "Propongo" in out["respuesta"]
    for herramienta in llamada["tool_map"].values():          # ejecutarlas todas no escribe en la API
        try:
            herramienta({"id": 41})
        except (KeyError, TypeError, ValueError):
            pass


def test_tcw_asc14_ca4_3_two_calls_share_no_history():
    """ASC-14 CA4.3: dos preguntas seguidas no comparten historial: sin prior_messages y sin rastro de la primera."""
    modelo = Modelo()
    ask_agent.ask("primera pregunta SECRETA-A", None, api=ApiLectura({}), provider=modelo)
    ask_agent.ask("segunda pregunta", None, api=ApiLectura({}), provider=modelo)
    segunda = modelo.llamadas[1]
    assert not segunda.get("prior_messages")
    assert "SECRETA-A" not in segunda["initial_message"] and "SECRETA-A" not in segunda["system_prompt"]


def test_tcw_asc14_ca4_3_the_cost_cap_is_a_fixed_small_constant_passed_to_the_model():
    """ASC-14 CA4.3: tope fijo de iteraciones por llamada (entre 1 y 8) que se pasa al proveedor."""
    assert isinstance(ask_agent.MAX_ITERATIONS, int) and 1 <= ask_agent.MAX_ITERATIONS <= 8
    modelo = Modelo()
    ask_agent.ask("hola", None, api=ApiLectura({}), provider=modelo)
    assert modelo.llamadas[0]["max_iterations"] == ask_agent.MAX_ITERATIONS


@pytest.mark.parametrize("idioma, palabra", [("es", "límite"), ("en", "limit")])
def test_tcw_asc14_ca4_3_when_the_cap_is_hit_the_answer_is_cut_and_says_so(idioma, palabra):
    """ASC-14 CA4.3: el proveedor devuelve '' al agotar iteraciones: ask corta y lo dice en el idioma pedido."""
    out = ask_agent.ask("pregunta enorme", None, api=ApiLectura({}), provider=Modelo(respuesta=""), idioma=idioma)
    assert out["cortado"] is True and palabra in out["respuesta"].lower()


# --- la herramienta MCP ---------------------------------------------------------------------------------------------

def test_tcw_asc14_ca4_1_preguntar_al_agente_works_with_a_read_only_token_and_writes_nothing(monkeypatch):
    """ASC-14 CA4.1/4.2: con solo ascent:read responde via ask_agent.ask con la API de la cuenta del dueno."""
    vistos = []

    def falso_ask(pregunta, transaccion_ids=None, *, api, provider=None, idioma="es"):
        vistos.append((pregunta, transaccion_ids, api.account_id, idioma))
        return {"respuesta": "Porque tu historial lo manda a comida.", "cortado": False}

    monkeypatch.setattr(ask_agent, "ask", falso_ask)
    with make_client() as client:
        out = payload(call(client, "preguntar_al_agente",
                           {"pregunta": "Por que comida?", "transaccion_ids": [41], "idioma": "en"},
                           bearer=brain_token(scope="ascent:read")))
    assert vistos == [("Por que comida?", [41], OWNER_ID, "en")]
    assert out["respuesta"] == "Porque tu historial lo manda a comida." and out["cortado"] is False
    assert CromoApi.writes == []


def test_tcw_asc14_ca4_1_preguntar_al_agente_in_demo_only_touches_the_demo_account(monkeypatch):
    """ASC-14 CA4.1: en modo demo el agente lee la cuenta demo, nunca la del dueno."""
    cuentas = []
    monkeypatch.setattr(ask_agent, "ask", lambda *a, api, **k: cuentas.append(api.account_id) or
                        {"respuesta": "ok", "cortado": False})
    with make_client() as client:
        payload(call(client, "preguntar_al_agente", {"pregunta": "hola"}, bearer=brain_token(demo=True)))
    assert cuentas == [DEMO_ID]


def test_tcw_asc14_ca4_1_preguntar_al_agente_needs_a_question(monkeypatch):
    """ASC-14 CA4.1: una pregunta vacia es un error de herramienta y no llama al agente."""
    monkeypatch.setattr(ask_agent, "ask", lambda *a, **k: pytest.fail("no debe llamarse"))
    with make_client() as client:
        refused = call(client, "preguntar_al_agente", {"pregunta": "   "})
    assert refused.get("isError")


def test_tcw_asc14_ca4_nothing_the_agent_answers_reaches_the_logs(monkeypatch, caplog):
    """ASC-14 CA4: la respuesta del agente no se escribe en logs de Ascent."""
    import logging
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(ask_agent, "ask", lambda *a, **k: {"respuesta": "RESPUESTA-SECRETA-ASC14", "cortado": False})
    with make_client() as client:
        payload(call(client, "preguntar_al_agente", {"pregunta": "PREGUNTA-SECRETA-ASC14"}))
    assert "RESPUESTA-SECRETA-ASC14" not in caplog.text and "PREGUNTA-SECRETA-ASC14" not in caplog.text


# --- el razonamiento breve al clasificar ---------------------------------------------------------------------------

def _transaccion(razon):
    return {"date": "2026-12-17", "concept": "COMIDA RAPIDA", "amount": 25000, "transaction_type": "expense",
            "status": "confirmed", "metadata": {"source_event_id": "m-1", "raw_text": "compra", "subject": "s",
                                                "classification_reasoning": razon}}


def test_tcw_asc14_ca4_4_the_reasoning_limit_is_280_characters():
    """ASC-14 CA4.4: longitud maxima fija de 280."""
    assert ask_agent.MAX_REASONING_CHARS == 280


def test_tcw_asc14_ca4_4_a_short_reasoning_is_kept_as_is_and_a_long_one_is_cut_to_the_limit():
    """ASC-14 CA4.4: al clasificar, el razonamiento breve se guarda tal cual; uno de 500 caracteres se corta a 280."""
    payload_corto, _, guard = gmail_push._prepare_transaction(_transaccion(RAZON))
    assert guard is None and payload_corto["metadata"]["classification_reasoning"] == RAZON
    largo, _, _ = gmail_push._prepare_transaction(_transaccion("x" * 500))
    assert largo["metadata"]["classification_reasoning"] == "x" * 280


def test_tcw_asc14_ca4_4_a_transaction_without_reasoning_gets_no_invented_one():
    """ASC-14 CA4.4: sin razonamiento del modelo no se inventa uno (el movimiento viejo responde 'sin razonamiento')."""
    sin = _transaccion("x")
    del sin["metadata"]["classification_reasoning"]
    resultado, _, _ = gmail_push._prepare_transaction(sin)
    assert "classification_reasoning" not in resultado["metadata"]


def test_tcw_asc14_ca4_4_the_classifier_prompt_and_tool_ask_for_a_brief_reasoning():
    """ASC-14 CA4.4: el prompt del clasificador y la herramienta create_transaction piden metadata.
    classification_reasoning con el maximo de 280."""
    prompt = gmail_push.SYSTEM_PROMPT
    assert "classification_reasoning" in prompt and "280" in prompt
    crear = next(t for t in gmail_push.TOOLS if t["name"] == "create_transaction")
    assert "classification_reasoning" in crear["input_schema"]["properties"]["metadata"]["description"]
