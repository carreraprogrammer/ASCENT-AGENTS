"""ASC-7 parte 2: las herramientas del cromo que alcanzan para organizar las finanzas desde un chat.

  lectura (ascent:read)    listar_transacciones, resumen_periodo, deudas, obligaciones_recurrentes, presupuesto,
                           fuentes_de_ingreso
  escritura (ascent:write) confirmar_transaccion, reclasificar_transaccion, registrar_gasto, registrar_ingreso,
                           crear_o_editar_deuda, crear_o_editar_obligacion, fijar_presupuesto

Las lecturas van a /api/v1/cromo/* (rango de fechas, filtros, paginado) o a los listados de la app. Las escrituras van
a los endpoints auditados de la API: cada una deja un audit_event con quién (sub del token del cerebro y client_id),
cuándo, el antes y el después, y es idempotente (clave_idempotencia, una derivada para registrar_* o la idempotencia
natural de la operación). No hay herramientas de borrado: borrar sigue siendo solo desde la app.

Modo demo: las lecturas van a la cuenta demo (cromo.server.make_server.account_api) y las escrituras se rechazan antes
de tocar cualquier cuenta. Nada de lo que entra o sale de estas herramientas se escribe en logs.

ASC-6 (cuentas y monedas): cuentas_y_saldos, crear_cuenta, registrar_saldo_inicial y convertir_en_traslado viven en
cromo/cuentas.py con los mismos Ayudantes. Las filas llevan "moneda", "monto_original" y "cuenta" cuando la API los da.
"""
import hashlib
import json
import math
import re
from datetime import date

import httpx
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.mcpserver.exceptions import ToolError

from adapters.rails_http import CromoApiError

COP = "COP"
MAX_POR_PAGINA = 200
TIPOS_PAGO_DEUDA = ("cuota", "abono_capital")
_PERIODO = re.compile(r"\d{4}-(?:0[1-9]|1[0-2])")
_FECHA = re.compile(r"\d{4}-\d{2}-\d{2}")


def _periodo(valor: str, campo: str = "periodo") -> str:
    if not isinstance(valor, str) or not _PERIODO.fullmatch(valor):
        raise ToolError(f"{campo} debe tener el formato YYYY-MM")
    return valor


def _fecha(valor: str, campo: str) -> str:
    try:
        if not isinstance(valor, str) or not _FECHA.fullmatch(valor):
            raise ValueError
        date.fromisoformat(valor)
    except ValueError:
        raise ToolError(f"{campo} debe ser una fecha válida YYYY-MM-DD") from None
    return valor


def _tipo_pago(valor: str) -> str:
    if valor not in TIPOS_PAGO_DEUDA:
        raise ToolError("el tipo de pago debe ser cuota o abono_capital")
    return valor


def _id_o_codigo(valor, campo: str) -> dict:
    """categoria="3" va como category_id; categoria="discretionary" como category_code."""
    if valor is None or str(valor).strip() == "":
        return {}
    texto = str(valor).strip()
    return {f"{campo}_id": texto} if texto.isdigit() else {f"{campo}_code": texto}


def _sin_nulos(d: dict) -> dict:
    return {k: v for k, v in d.items() if v is not None}


def _error(e: CromoApiError, demo_read_only: str) -> ToolError:
    if e.status == 403 and e.code == "demo_read_only":
        return ToolError(demo_read_only)
    if e.status == 403:
        return ToolError("Ascent no le permite esta operación al agente (falta el scope en la delegación)")
    if e.status == 409:
        return ToolError("esa clave de idempotencia ya se usó con otra petición")
    if e.status in (404, 422) and e.detail:
        return ToolError(e.detail)
    return ToolError(f"Ascent respondió {e.status}")


def _cuenta(cuenta: dict | None) -> dict | None:
    """ASC-6: la cuenta de dinero de un movimiento (None si la API aún no la da: es la Principal, en COP)."""
    if not cuenta:
        return None
    return {"id": cuenta.get("id"), "nombre": cuenta.get("name"), "moneda": cuenta.get("currency")}


def _moneda(fila: dict, por_defecto: str = COP) -> str:
    return fila.get("currency") or por_defecto


def _plazo_restante(deuda: dict, hoy: date) -> int | None:
    fin = deuda.get("payoff_date")
    if fin:
        try:
            fin = date.fromisoformat(str(fin)[:10])
            return max(0, (fin.year - hoy.year) * 12 + fin.month - hoy.month)
        except ValueError:
            pass
    saldo, cuota = int(deuda.get("current_balance") or 0), int(deuda.get("monthly_payment") or 0)
    if saldo <= 0:
        return 0
    return math.ceil(saldo / cuota) if cuota > 0 else None


def _paginar(items: list, pagina: int, por_pagina: int) -> tuple[list, dict]:
    pagina, por_pagina = max(1, int(pagina)), max(1, min(int(por_pagina), MAX_POR_PAGINA))
    inicio = (pagina - 1) * por_pagina
    return items[inicio:inicio + por_pagina], {"pagina": pagina, "por_pagina": por_pagina, "total": len(items),
                                                "hay_mas": inicio + por_pagina < len(items)}


class Ayudantes:
    """leer, listado y escribir: el camino común de las herramientas del cromo (scopes, demo, errores de la API sin
    datos, auditoría e idempotencia). Lo usan este módulo y cromo/cuentas.py (ASC-6)."""

    def __init__(self, account_api, *, in_demo, need, today, read: str, write: str, demo_read_only: str):
        self.account_api, self.in_demo, self.need, self.today = account_api, in_demo, need, today
        self.read, self.write, self.demo_read_only = read, write, demo_read_only

    def leer(self, path: str, params: dict) -> dict:
        self.need(self.read)
        try:
            return self.account_api().cromo_get(path, params)
        except CromoApiError as e:
            raise _error(e, self.demo_read_only) from None
        except httpx.HTTPError:
            raise ToolError("Ascent no respondió") from None

    def listado(self, metodo: str):
        self.need(self.read)
        try:
            return getattr(self.account_api(), metodo)()
        except httpx.HTTPError:
            raise ToolError("Ascent no respondió") from None

    def puede_escribir(self) -> None:
        if self.in_demo():                                # antes de resolver cualquier cuenta
            raise ToolError(self.demo_read_only)
        self.need(self.write)

    def escribir(self, herramienta: str, path: str, cuerpo: dict, clave: str | None = None,
                 derivar_clave: bool = False) -> dict:
        self.puede_escribir()
        token = get_access_token()
        actor = str(getattr(token, "subject", None) or "desconocido")
        if not clave and derivar_clave:
            # Un reintento idéntico el mismo día repite la respuesta en vez de duplicar el registro.
            huella = json.dumps([herramienta, cuerpo, actor, self.today().isoformat()], sort_keys=True, ensure_ascii=False)
            clave = "auto:" + hashlib.sha256(huella.encode()).hexdigest()[:40]
        try:
            respuesta = self.account_api().cromo_write(path, cuerpo, actor=actor,
                                                       client_id=getattr(token, "client_id", None),
                                                       idempotency_key=clave)
        except CromoApiError as e:
            raise _error(e, self.demo_read_only) from None
        except httpx.HTTPError:
            raise ToolError("Ascent no respondió; reintenta con la misma clave_idempotencia") from None
        data = respuesta.get("data", respuesta) if isinstance(respuesta, dict) else {}
        return {"cambio": bool(data.get("changed")), "repetida": bool(data.get("replayed")),
                "creado": bool(data.get("created")), "id": data.get("record_id"),
                "auditoria": data.get("audit_event_id"), "clave_idempotencia": clave, "registro": data.get("record")}


def register(mcp, ayuda: Ayudantes) -> list:
    """Agrega las herramientas de ASC-7 al servidor con los Ayudantes del cromo (su account_api() da el adaptador de
    la cuenta que toca: la demo si el token trae demo: true). Devuelve las funciones registradas."""
    leer, listado, escribir, today = ayuda.leer, ayuda.listado, ayuda.escribir, ayuda.today

    # --- lectura ---------------------------------------------------------------------------------------------------

    def listar_transacciones(desde: str, hasta: str, tipo: str | None = None, estado: str | None = None,
                             categoria: str | int | None = None, subcategoria: str | int | None = None,
                             medio_de_pago: str | None = None, texto: str | None = None, pagina: int = 1,
                             por_pagina: int = 50) -> dict:
        """Movimientos entre desde y hasta (YYYY-MM-DD, inclusive), del más reciente al más antiguo, paginados.
        Filtros: tipo (expense|income), estado (confirmed|pending|transfer: convertido en traslado, no cuenta como
        ingreso ni gasto), categoria (gaveta: código o id), subcategoria
        (código o id), medio_de_pago (credit_card|debit|cash), texto (en el concepto). Cada movimiento trae id, fecha,
        hora si existe, monto (COP), concepto, gaveta y subcategoría, medio de pago, estado y la deuda, obligación o
        fuente de ingreso a la que está ligado."""
        params = _sin_nulos({"from": desde, "to": hasta, "transaction_type": tipo, "status": estado,
                             **_id_o_codigo(categoria, "category"), **_id_o_codigo(subcategoria, "subcategory"),
                             "payment_source": medio_de_pago, "q": texto, "page": int(pagina),
                             "per_page": max(1, min(int(por_pagina), MAX_POR_PAGINA))})
        respuesta = leer("transactions", params)
        meta = respuesta.get("meta") or {}
        moneda = meta.get("currency") or COP

        def fila(t: dict) -> dict:
            cat, sub = t.get("category") or {}, t.get("subcategory") or {}
            ligado = lambda x: {"id": x["id"], "nombre": x.get("name")} if x else None   # noqa: E731
            return {"id": t.get("id"), "fecha": t.get("date"), "hora": t.get("time"), "monto": t.get("amount"),
                    "moneda": _moneda(t, moneda), "concepto": t.get("concept"), "tipo": t.get("transaction_type"),
                    "estado": t.get("status"), "medio_de_pago": t.get("payment_source"),
                    "gaveta": cat.get("name"), "gaveta_codigo": cat.get("code"), "subcategoria": sub.get("name"),
                    "subcategoria_codigo": sub.get("code"), "deuda": ligado(t.get("debt")),
                    "obligacion": ligado(t.get("recurring_obligation")),
                    "fuente_de_ingreso": ligado(t.get("income_source")), "monto_original": t.get("original_amount"),
                    "cuenta": _cuenta(t.get("financial_account")),
                    "origen": t.get("source")}

        return {"movimientos": [fila(t) for t in respuesta.get("data") or []], "pagina": meta.get("page"),
                "por_pagina": meta.get("per_page"), "total": meta.get("total"), "total_paginas": meta.get("total_pages"),
                "hay_mas": bool(meta.get("has_next_page")), "moneda": moneda}

    def resumen_periodo(desde: str, hasta: str) -> dict:
        """Totales de ingresos y gastos entre desde y hasta (YYYY-MM-DD, cualquier rango, no solo un mes), y el gasto por
        gaveta y subcategoría, de mayor a menor. Confirmado y pendiente por separado. En COP."""
        data = leer("period_summary", {"from": desde, "to": hasta}).get("data") or {}

        def totales(t: dict) -> dict:
            return {"total": t.get("total"), "confirmado": t.get("confirmed"), "pendiente": t.get("pending"),
                    "movimientos": t.get("count")}

        return {"desde": data.get("from"), "hasta": data.get("to"), "moneda": data.get("currency") or COP,
                "ingresos": totales(data.get("income") or {}), "gastos": totales(data.get("expense") or {}),
                "por_gaveta": [{"gaveta": c.get("name"), "codigo": c.get("code"), **totales(c),
                                "subcategorias": [{"subcategoria": s.get("name"), "codigo": s.get("code"), **totales(s)}
                                                  for s in c.get("subcategories") or []]}
                               for c in data.get("by_category") or []],
                "ingresos_por_fuente": [{"fuente": s.get("name"), **totales(s)} for s in data.get("income_by_source") or []]}

    def deudas(estado: str = "active", pagina: int = 1, por_pagina: int = 50) -> dict:
        """Deudas con saldo, cuota mensual, tasa, plazo restante en meses (por fecha fin o saldo/cuota) y estado.
        estado: active (por defecto), paid_off, paused, disputed o todas."""
        hoy = today()
        filas = [{"id": d.get("id"), "nombre": d.get("name"), "tipo": d.get("debt_type"),
                  "saldo": d.get("current_balance"), "cuota": d.get("monthly_payment"),
                  "tasa": float(d.get("interest_rate") or 0), "plazo_restante_meses": _plazo_restante(d, hoy),
                  "fecha_fin": d.get("payoff_date"), "estado": d.get("status"), "moneda": _moneda(d)}
                 for d in listado("get_debts") if estado == "todas" or d.get("status") == estado]
        pagina_filas, meta = _paginar(filas, pagina, por_pagina)
        return {"deudas": pagina_filas, **meta}

    def obligaciones_recurrentes(pagina: int = 1, por_pagina: int = 50) -> dict:
        """Obligaciones recurrentes activas: monto, día de pago, gaveta, subcategoría y la deuda a la que pertenecen."""
        obligaciones = listado("get_recurring_obligations")
        nombres = {}
        if any(o.get("source_type") == "Debt" for o in obligaciones):
            nombres = {d.get("id"): d.get("name") for d in listado("get_debts")}
        filas = [{"id": o.get("id"), "nombre": o.get("name"), "monto": o.get("amount"), "dia": o.get("due_day"),
                  "activa": o.get("active"),
                  "deuda": ({"id": o.get("source_id"), "nombre": nombres.get(o.get("source_id"))}
                            if o.get("source_type") == "Debt" else None),
                  "gaveta": o.get("category_name"), "subcategoria": o.get("subcategory_name"),
                  "cuenta": o.get("account"), "fecha_fin": o.get("end_date"), "moneda": _moneda(o)}
                 for o in obligaciones]
        pagina_filas, meta = _paginar(filas, pagina, por_pagina)
        return {"obligaciones": pagina_filas, **meta}

    def presupuesto(mes: int | None = None, anio: int | None = None) -> dict:
        """El presupuesto del mes por gaveta (y subcategoría si lo tiene) contra lo gastado, confirmado y pendiente.
        mes y anio opcionales (por defecto, el mes en curso en Colombia)."""
        hoy = today()
        data = leer("budget", {"month": int(mes or hoy.month), "year": int(anio or hoy.year)}).get("data") or {}
        return {"mes": f"{data.get('year')}-{int(data.get('month') or 0):02d}", "moneda": data.get("currency") or COP,
                "presupuesto_total": data.get("total_limit"), "gastado_total": data.get("total_spent"),
                "categorias": [{"gaveta": c.get("name"), "codigo": c.get("code"), "presupuesto": c.get("limit"),
                                "gastado": c.get("spent"), "disponible": c.get("remaining"),
                                "subcategorias": [{"subcategoria": s.get("name"), "presupuesto": s.get("limit"),
                                                   "gastado": s.get("spent"), "disponible": s.get("remaining")}
                                                  for s in c.get("subcategories") or []]}
                               for c in data.get("categories") or []]}

    def fuentes_de_ingreso(pagina: int = 1, por_pagina: int = 50) -> dict:
        """Fuentes de ingreso activas: monto esperado, días en que suele llegar, clasificación, cadencia y confiabilidad."""
        filas = [{"id": s.get("id"), "nombre": s.get("name"), "monto_esperado": s.get("expected_amount"),
                  "dia_desde": s.get("expected_day_from"), "dia_hasta": s.get("expected_day_to"),
                  "clasificacion": s.get("classification"), "cadencia": s.get("cadence"),
                  "variable": s.get("is_variable"), "confiabilidad": s.get("reliability_score"),
                  "activa": s.get("active"), "moneda": _moneda(s),
                  "monto_esperado_nativo": s.get("expected_amount_native")}
                 for s in listado("get_income_sources")]
        pagina_filas, meta = _paginar(filas, pagina, por_pagina)
        return {"fuentes": pagina_filas, **meta}

    # --- escritura -------------------------------------------------------------------------------------------------

    def confirmar_transaccion(id: str, clave_idempotencia: str | None = None) -> dict:
        """Confirma un movimiento pendiente (regla de Daniel: nada queda en pending). Confirmar uno ya confirmado no
        cambia nada. Queda auditado."""
        return escribir("confirmar_transaccion", f"transactions/{_id(id)}/confirm", {}, clave_idempotencia)

    def reclasificar_transaccion(id: str, tipo: str | None = None, categoria: str | int | None = None,
                                 subcategoria: str | int | None = None, deuda_id: int | None = None,
                                 obligacion_id: int | None = None, fuente_ingreso_id: int | None = None,
                                 desvincular_deuda: bool = False, desvincular_obligacion: bool = False,
                                 tipo_pago: str | None = None, intereses: int | None = None,
                                 clave_idempotencia: str | None = None) -> dict:
        """Cambia la clasificación de un movimiento: tipo (expense|income), categoria (gaveta, código o id),
        subcategoria (código o id), la deuda u obligación ligada (deuda_id, obligacion_id) o la fuente de ingreso.
        desvincular_deuda / desvincular_obligacion quitan el vínculo. Con deuda_id, tipo_pago (cuota por defecto o
        abono_capital) e intereses (opcional) dicen cómo se aplica el pago a la deuda, igual que registrar_pago_deuda.
        Solo cambia lo que se pasa. Queda auditado."""
        if (tipo_pago is not None or intereses is not None) and deuda_id is None:
            raise ToolError("tipo_pago e intereses necesitan deuda_id")
        if tipo_pago is not None:
            _tipo_pago(tipo_pago)
        cuerpo = _sin_nulos({"transaction_type": tipo, **_id_o_codigo(categoria, "category"),
                             **_id_o_codigo(subcategoria, "subcategory"), "debt_id": deuda_id,
                             "recurring_obligation_id": obligacion_id, "income_source_id": fuente_ingreso_id,
                             "payment_type": tipo_pago, "interest": intereses})
        if desvincular_deuda:
            cuerpo["debt_id"] = None
        if desvincular_obligacion:
            cuerpo["recurring_obligation_id"] = None
        if not cuerpo:
            raise ToolError("no hay nada que reclasificar")
        return escribir("reclasificar_transaccion", f"transactions/{_id(id)}/reclassify", cuerpo, clave_idempotencia)

    def _registrar(herramienta: str, path: str, monto: int, concepto: str, fecha: str | None, extra: dict,
                   clave: str | None) -> dict:
        ayuda.puede_escribir()
        if int(monto) <= 0:
            raise ToolError("el monto debe ser positivo")
        cuerpo = _sin_nulos({"amount": int(monto), "concept": str(concepto).strip()[:200],
                             "date": fecha or today().isoformat(), **extra})
        return escribir(herramienta, path, cuerpo, clave, derivar_clave=True)

    def registrar_gasto(monto: int, concepto: str, fecha: str | None = None, categoria_code: str | None = None,
                        subcategoria: str | int | None = None, medio_de_pago: str | None = None,
                        clave_idempotencia: str | None = None) -> dict:
        """Registra un gasto confirmado: monto en pesos, concepto, fecha YYYY-MM-DD (hoy por defecto) y, si se conoce,
        la gaveta (categoria_code), la subcategoría y el medio de pago. Sin clave_idempotencia, repetir la misma
        llamada el mismo día no lo duplica; para dos gastos idénticos el mismo día pasa claves distintas."""
        extra = {"category_code": categoria_code, **_id_o_codigo(subcategoria, "subcategory"),
                 "payment_source": medio_de_pago}
        return _registrar("registrar_gasto", "expenses", monto, concepto, fecha, extra, clave_idempotencia)

    def registrar_ingreso(monto: int, concepto: str, fecha: str | None = None, fuente_ingreso_id: int | None = None,
                          subcategoria: str | int | None = None, clave_idempotencia: str | None = None) -> dict:
        """Registra un ingreso confirmado: monto en pesos, concepto, fecha YYYY-MM-DD (hoy por defecto) y, si se conoce,
        la fuente de ingreso. Misma regla de idempotencia que registrar_gasto."""
        extra = {"income_source_id": fuente_ingreso_id, **_id_o_codigo(subcategoria, "subcategory")}
        return _registrar("registrar_ingreso", "incomes", monto, concepto, fecha, extra, clave_idempotencia)

    def crear_o_editar_deuda(id: int | None = None, nombre: str | None = None, tipo: str | None = None,
                             saldo_actual: int | None = None, monto_original: int | None = None,
                             cuota_mensual: int | None = None, tasa_interes: float | None = None,
                             estado: str | None = None, fecha_fin: str | None = None, notas: str | None = None,
                             clave_idempotencia: str | None = None) -> dict:
        """Crea o edita una deuda. Con id edita esa; sin id edita la deuda con el mismo nombre o, si no existe, la crea
        (así repetir no duplica). tipo: credit_card|personal_loan|family|mortgage; estado: active|paid_off|paused|
        disputed. Solo cambia lo que se pasa. Queda auditado."""
        if id is None and not nombre:
            raise ToolError("pasa el id de la deuda o su nombre")
        cuerpo = _sin_nulos({"id": id, "name": nombre, "debt_type": tipo, "current_balance": saldo_actual,
                             "original_amount": monto_original, "monthly_payment": cuota_mensual,
                             "interest_rate": tasa_interes, "status": estado, "payoff_date": fecha_fin, "notes": notas})
        return escribir("crear_o_editar_deuda", "debts", cuerpo, clave_idempotencia)

    def crear_o_editar_obligacion(id: int | None = None, nombre: str | None = None, monto: int | None = None,
                                  dia: int | None = None, categoria: str | int | None = None,
                                  subcategoria: str | int | None = None, deuda_id: int | None = None,
                                  activa: bool | None = None, fecha_fin: str | None = None, notas: str | None = None,
                                  omitir_periodos: list[str] | None = None, pausar_hasta: str | None = None,
                                  clave_idempotencia: str | None = None) -> dict:
        """Crea o edita una obligación recurrente (monto mensual, día de pago, gaveta, subcategoría, deuda a la que
        pertenece). Con id edita esa; sin id edita la activa con el mismo nombre o la crea. La subcategoría creditos
        exige deuda_id. activa=false la desactiva (no se borra). omitir_periodos (lista de YYYY-MM) salta esos
        meses sin desactivarla; pausar_hasta (YYYY-MM-DD) la pausa hasta esa fecha. Queda auditado."""
        if id is None and not nombre:
            raise ToolError("pasa el id de la obligación o su nombre")
        if omitir_periodos is not None:
            omitir_periodos = [_periodo(p, "omitir_periodos") for p in omitir_periodos]
        if pausar_hasta is not None:
            _fecha(pausar_hasta, "pausar_hasta")
        cuerpo = _sin_nulos({"id": id, "name": nombre, "amount": monto, "due_day": dia,
                             **_id_o_codigo(categoria, "category"), **_id_o_codigo(subcategoria, "subcategory"),
                             "debt_id": deuda_id, "active": activa, "end_date": fecha_fin, "notes": notas,
                             "omit_periods": omitir_periodos, "pause_until": pausar_hasta})
        return escribir("crear_o_editar_obligacion", "recurring_obligations", cuerpo, clave_idempotencia)

    def fijar_presupuesto(mes: int, anio: int, categoria: str | int, monto: int, subcategoria: str | int | None = None,
                          clave_idempotencia: str | None = None) -> dict:
        """Fija el presupuesto del mes para una gaveta (código o id), o para una subcategoría dentro de ella. Fijar el
        mismo valor otra vez no cambia nada. Queda auditado."""
        cuerpo = _sin_nulos({"month": int(mes), "year": int(anio), **_id_o_codigo(categoria, "category"),
                             **_id_o_codigo(subcategoria, "subcategory"), "amount_limit": int(monto)})
        return escribir("fijar_presupuesto", "budgets", cuerpo, clave_idempotencia)

    def aplicar_pago_a_obligacion(transaccion_id: int, obligacion_id: int, periodo: str | None = None,
                                  desaplicar: bool = False, clave_idempotencia: str | None = None) -> dict:
        """Aplica un movimiento como pago de una obligación recurrente, para el periodo YYYY-MM (por defecto, el
        vencimiento más cercano sin cubrir). desaplicar=true deshace esa aplicación (no borra el movimiento). Queda
        auditado."""
        ayuda.puede_escribir()
        if periodo is not None:
            _periodo(periodo)
        if desaplicar:
            return escribir("aplicar_pago_a_obligacion", "obligation_payments/unapply",
                            {"transaction_id": transaccion_id}, clave_idempotencia, derivar_clave=True)
        cuerpo = _sin_nulos({"transaction_id": transaccion_id, "obligation_id": obligacion_id, "period": periodo})
        return escribir("aplicar_pago_a_obligacion", "obligation_payments", cuerpo, clave_idempotencia,
                        derivar_clave=True)

    def registrar_pago_deuda(transaccion_id: int, deuda_id: int, tipo: str = "cuota", intereses: int | None = None,
                             clave_idempotencia: str | None = None) -> dict:
        """Registra un movimiento como pago de una deuda. tipo: cuota (por defecto) o abono_capital. intereses es
        opcional: sin él la API reparte la cuota según la tasa de la deuda. La respuesta (registro) trae el saldo antes
        y después y el reparto a intereses y capital. Queda auditado."""
        ayuda.puede_escribir()
        _tipo_pago(tipo)
        cuerpo = _sin_nulos({"transaction_id": transaccion_id, "debt_id": deuda_id, "payment_type": tipo,
                             "interest": intereses})
        return escribir("registrar_pago_deuda", "debt_payments", cuerpo, clave_idempotencia, derivar_clave=True)

    def crear_o_editar_fuente_de_ingreso(id: int | None = None, nombre: str | None = None, monto: int | None = None,
                                         moneda: str | None = None, cadencia: str | None = None,
                                         dia_desde: int | None = None, dia_hasta: int | None = None,
                                         dias_de_pago: list[int] | None = None, dia_de_semana: int | None = None,
                                         clasificacion: str | None = None, activa: bool | None = None,
                                         clave_idempotencia: str | None = None) -> dict:
        """Crea o edita una fuente de ingreso: monto esperado, moneda, cadencia (monthly|biweekly|weekly...), días en
        que suele llegar (dia_desde, dia_hasta), dias_de_pago (p. ej. [7, 22] para una quincena), dia_de_semana,
        clasificacion y activa. Con id edita esa; sin id, la del mismo nombre o la crea. Solo cambia lo que se pasa.
        Queda auditado."""
        ayuda.puede_escribir()
        if id is None and not nombre:
            raise ToolError("pasa el id de la fuente de ingreso o su nombre")
        cuerpo = _sin_nulos({"id": id, "name": nombre, "amount": monto, "currency": moneda, "cadence": cadencia,
                             "expected_day_from": dia_desde, "expected_day_to": dia_hasta,
                             "payment_days": dias_de_pago, "day_of_week": dia_de_semana,
                             "classification": clasificacion, "active": activa})
        return escribir("crear_o_editar_fuente_de_ingreso", "income_sources", cuerpo, clave_idempotencia,
                        derivar_clave=True)

    def preguntar_al_agente(pregunta: str, transaccion_ids: list[int] | None = None, idioma: str = "es") -> dict:
        """Pregunta al agente de Ascent (solo lectura, sin memoria entre preguntas), p. ej. por qué se clasificó un
        movimiento: pasa transaccion_ids para que mire esos. Si pides un cambio, propone cuál herramienta usar; no lo
        hace. Respuesta: {respuesta, cortado}; cortado=true si llegó a su tope de pasos."""
        ayuda.need(ayuda.read)
        if not str(pregunta or "").strip():
            raise ToolError("escribe una pregunta")
        from agents import ask_agent
        api = ayuda.account_api()
        try:
            salida = ask_agent.ask(str(pregunta), transaccion_ids, api=api, idioma=idioma)
        except CromoApiError as e:
            raise _error(e, ayuda.demo_read_only) from None
        except httpx.HTTPError:
            raise ToolError("Ascent no respondió") from None
        except ToolError:
            raise
        except Exception:
            raise ToolError("el agente no pudo responder; intenta de nuevo") from None
        return {"respuesta": salida["respuesta"], "cortado": bool(salida["cortado"])}

    tools = [listar_transacciones, resumen_periodo, deudas, obligaciones_recurrentes, presupuesto, fuentes_de_ingreso,
             confirmar_transaccion, reclasificar_transaccion, registrar_gasto, registrar_ingreso, crear_o_editar_deuda,
             crear_o_editar_obligacion, fijar_presupuesto, aplicar_pago_a_obligacion, registrar_pago_deuda,
             crear_o_editar_fuente_de_ingreso, preguntar_al_agente]
    for tool in tools:
        mcp.add_tool(tool)
    return tools


def _id(valor) -> str:
    texto = str(valor).strip()
    if not texto.isdigit():
        raise ToolError("id inválido")
    return texto
