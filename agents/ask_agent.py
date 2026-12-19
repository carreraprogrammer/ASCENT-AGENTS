"""ASC-14 parte 4: el agente de chat que responde preguntas sobre las finanzas (herramienta MCP preguntar_al_agente).

Solo lectura (todas sus herramientas son get_*/list_*), sin estado (cada llamada empieza de cero: sin historial) y con
un tope fijo de iteraciones del modelo por llamada, que es el tope de costo. Si el usuario pide un cambio, el agente lo
propone y nombra la herramienta de escritura; nunca lo ejecuta. Nada de la pregunta ni de la respuesta se persiste ni se
escribe en logs.

MAX_REASONING_CHARS es la longitud máxima del razonamiento breve que el clasificador guarda en
metadata.classification_reasoning (agents/gmail_push.py) y que get_transaccion devuelve.
"""
from __future__ import annotations

MAX_ITERATIONS = 5
MAX_REASONING_CHARS = 280
MAX_FILAS = 50

_SIN_RAZONAMIENTO = {"es": "sin razonamiento guardado", "en": "no saved reasoning"}
_CORTADO = {
    "es": "Llegué al límite de pasos antes de terminar. Hazme una pregunta más concreta o acota el rango.",
    "en": "I reached the step limit before finishing. Ask a narrower question or a smaller date range.",
}

SYSTEM_PROMPT = {
    "es": (
        "Eres el agente de consulta de Ascent (finanzas personales). Respondes preguntas sobre los movimientos del "
        "usuario, incluido por qué se clasificó así un movimiento: usa get_transaccion y cita el razonamiento guardado "
        "(si no hay, dilo; no lo inventes). Solo lees: no puedes cambiar nada. Si el usuario pide un cambio, propónlo "
        "y di qué herramienta de escritura lo haría (p. ej. reclasificar_transaccion) para que lo confirme. "
        "Responde breve, en español, con montos en pesos."),
    "en": (
        "You are Ascent's query agent (personal finance). You answer questions about the user's transactions, "
        "including why a transaction was classified the way it was: use get_transaccion and quote the saved reasoning "
        "(if there is none, say so; do not invent one). You only read: you cannot change anything. If the user asks "
        "for a change, propose it and name the write tool that would do it (e.g. reclasificar_transaccion) so they "
        "can confirm. Answer briefly, in English, with amounts in pesos."),
}

TOOLS = [
    {"name": "get_transaccion",
     "description": "Una transacción por id: concepto, monto, categoría, subcategoría y el razonamiento guardado al clasificarla.",
     "input_schema": {"type": "object", "properties": {"id": {"type": "integer"}}, "required": ["id"]}},
    {"name": "list_transacciones",
     "description": "Movimientos entre desde y hasta (YYYY-MM-DD), máximo 50, con su categoría.",
     "input_schema": {"type": "object",
                      "properties": {"desde": {"type": "string"}, "hasta": {"type": "string"},
                                     "texto": {"type": "string", "description": "filtro por concepto"}},
                      "required": ["desde", "hasta"]}},
    {"name": "get_resumen_periodo",
     "description": "Totales de ingresos y gastos entre desde y hasta (YYYY-MM-DD) y gasto por categoría.",
     "input_schema": {"type": "object", "properties": {"desde": {"type": "string"}, "hasta": {"type": "string"}},
                      "required": ["desde", "hasta"]}},
]


def build_tool_map(api, idioma: str = "es") -> dict:
    """Las herramientas del agente sobre la API de una cuenta. Solo usan api.cromo_get."""
    idioma = idioma if idioma in _CORTADO else "es"

    def get_transaccion(args: dict) -> dict:
        tid = int(args["id"])
        t = (api.cromo_get(f"transactions/{tid}", {}) or {}).get("data") or {}
        razon = ((t.get("metadata") or {}).get("classification_reasoning") or "").strip()
        return {"id": t.get("id", tid), "concepto": t.get("concept"), "monto": t.get("amount"),
                "tipo": t.get("transaction_type"), "categoria": (t.get("category") or {}).get("name"),
                "subcategoria": (t.get("subcategory") or {}).get("name"),
                "razonamiento": razon[:MAX_REASONING_CHARS] if razon else _SIN_RAZONAMIENTO[idioma]}

    def list_transacciones(args: dict) -> dict:
        params = {"from": args["desde"], "to": args["hasta"], "per_page": MAX_FILAS}
        if args.get("texto"):
            params["q"] = str(args["texto"])
        filas = (api.cromo_get("transactions", params) or {}).get("data") or []
        return {"movimientos": [{"id": t.get("id"), "fecha": t.get("date"), "concepto": t.get("concept"),
                                 "monto": t.get("amount"), "tipo": t.get("transaction_type"),
                                 "categoria": (t.get("category") or {}).get("name"),
                                 "subcategoria": (t.get("subcategory") or {}).get("name")}
                                for t in filas[:MAX_FILAS]]}

    def get_resumen_periodo(args: dict) -> dict:
        return (api.cromo_get("period_summary", {"from": args["desde"], "to": args["hasta"]}) or {}).get("data") or {}

    return {"get_transaccion": get_transaccion, "list_transacciones": list_transacciones,
            "get_resumen_periodo": get_resumen_periodo}


def ask(pregunta: str, transaccion_ids: list[int] | None = None, *, api, provider=None, idioma: str = "es") -> dict:
    """Responde una pregunta. Sin historial: cada llamada es independiente. {"respuesta", "cortado"}."""
    idioma = idioma if idioma in _CORTADO else "es"
    if provider is None:
        from services.llm_factory import build_llm_provider
        provider = build_llm_provider()
    mensaje = str(pregunta)
    if transaccion_ids:
        mensaje += "\n\nTransacciones en cuestión (ids): " + ", ".join(str(int(i)) for i in transaccion_ids)
    tool_map = build_tool_map(api, idioma)
    texto = provider.run_agent(system_prompt=SYSTEM_PROMPT[idioma], tools=TOOLS, tool_map=tool_map,
                               initial_message=mensaje, max_iterations=MAX_ITERATIONS)
    texto = (texto or "").strip()
    if not texto:
        return {"respuesta": _CORTADO[idioma], "cortado": True}
    return {"respuesta": texto, "cortado": False}
