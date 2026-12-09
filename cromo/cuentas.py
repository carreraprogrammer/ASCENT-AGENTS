"""ASC-7 sobre ASC-6: las herramientas de cuentas de dinero del cromo.

  lectura (ascent:read)    cuentas_y_saldos
  escritura (ascent:write) crear_cuenta, registrar_saldo_inicial, convertir_en_traslado

Mismo camino que cromo/herramientas.py (Ayudantes): auditadas en la API (audit_events), idempotentes, rechazadas en
demo antes de tocar cualquier cuenta, sin nada financiero en logs. El saldo inicial es un balance_adjustment (nunca una
transacción) y un traslado no es ingreso ni gasto (ASC-6).
"""
from mcp.server.mcpserver.exceptions import ToolError

from cromo.herramientas import Ayudantes, _sin_nulos


CONTRATO_FLUJO = ("pesos_disponibles", "dolares", "tarjeta_por_pagar", "neto_hoy", "proyeccion", "proximo_ingreso",
                  "punto_mas_bajo", "faltante", "hasta_fin_de_mes")


# ASC-10: cifras nuevas de la API (neto con dólares, titular, fechas por tarjeta, margen libre). Solo se agregan
# cuando la API las trae; una respuesta con la forma de ASC-8 se devuelve como antes.
CONTRATO_FLUJO_NUEVO = ("neto_total", "neto_solo_pesos", "titular")


def _tasa(tasa: dict | None) -> dict | None:
    if not tasa:
        return None
    return {"valor": tasa.get("rate"), "fecha": tasa.get("rate_date"), "fecha_fuente": tasa.get("source_date"),
            "de_respaldo": bool(tasa.get("fallback"))}


def register(mcp, ayuda: Ayudantes) -> list:
    """Agrega las herramientas de cuentas al servidor con los Ayudantes del cromo."""

    def cuentas_y_saldos() -> dict:
        """Las cuentas de dinero (bancos, efectivo, cuentas en USD; activos y pasivos) con su saldo en su moneda y en
        COP a la TRM de hoy, y el total consolidado en COP. de_respaldo: ese día no hubo TRM y se usó la del último día
        hábil. Los ajustes de conciliación ya están dentro del saldo."""
        respuesta = ayuda.listado("get_financial_accounts") or {}
        meta = respuesta.get("meta") or {}
        cuentas = []
        for fila in respuesta.get("data") or []:
            a = fila.get("attributes", fila)
            cuentas.append({"id": int(fila["id"]) if str(fila.get("id", "")).isdigit() else fila.get("id"),
                            "nombre": a.get("name"), "moneda": a.get("currency"), "tipo": a.get("kind"),
                            "institucion": a.get("institution"), "por_defecto": bool(a.get("is_default")),
                            "archivada": bool(a.get("archived")), "saldo": a.get("balance"),
                            "saldo_cop": a.get("balance_cop"), "tasa": _tasa(a.get("exchange_rate"))})
        return {"cuentas": cuentas, "moneda_principal": meta.get("main_currency") or "COP",
                "total_cop": meta.get("total_cop"), "activos_cop": meta.get("assets_cop"),
                "pasivos_cop": meta.get("liabilities_cop"), "nota": meta.get("note")}

    def ascent_flujo_de_caja(idioma: str = "es") -> dict:
        """Cuánto tienes y cuánto vas a necesitar: pesos, dólares con su TRM, tarjeta por pagar (por tarjeta: cuándo
        sueles pagar y hasta cuándo puedes pagar sin intereses), neto total y neto solo en pesos, la proyección día a
        día hasta fin de mes (con los ingresos en USD), el margen libre con su fórmula, el próximo ingreso y el
        punto más bajo. titular_texto dice qué hacer (por ejemplo cuántos dólares convertir) en el idioma pedido:
        "es" (por defecto) o "en". Las cuentas las hace la API; aquí solo se presentan."""
        data = ayuda.listado("get_cash_flow") or {}
        salida = {clave: data.get(clave) for clave in CONTRATO_FLUJO}
        if any(clave in data for clave in CONTRATO_FLUJO_NUEVO):
            salida.update({clave: data.get(clave) for clave in CONTRATO_FLUJO_NUEVO})
            titular = data.get("titular") or {}
            salida["titular_texto"] = titular.get("texto_en" if str(idioma).lower().startswith("en") else "texto")
        return salida

    def crear_cuenta(nombre: str, moneda: str = "COP", tipo: str = "asset", institucion: str | None = None,
                     clave_idempotencia: str | None = None) -> dict:
        """Crea una cuenta de dinero: moneda COP o USD, tipo asset (activo) o liability (pasivo). Si ya hay una cuenta
        con ese nombre no crea otra. Para el saldo inicial usa registrar_saldo_inicial. Queda auditado."""
        cuerpo = _sin_nulos({"name": nombre, "currency": moneda, "kind": tipo, "institution": institucion})
        return ayuda.escribir("crear_cuenta", "financial_accounts", cuerpo, clave_idempotencia)

    def registrar_saldo_inicial(cuenta_id: int, monto: float, fecha: str | None = None, descripcion: str | None = None,
                                clave_idempotencia: str | None = None) -> dict:
        """Registra el saldo inicial real de una cuenta, en su moneda (con signo), como ajuste de saldo: no toca
        ingresos, gastos ni presupuestos. fecha YYYY-MM-DD (hoy por defecto). Sin clave_idempotencia, repetir la
        misma llamada el mismo día no crea otro ajuste. Queda auditado."""
        ayuda.puede_escribir()
        cuerpo = _sin_nulos({"amount": monto, "date": fecha, "description": descripcion})
        return ayuda.escribir("registrar_saldo_inicial", f"financial_accounts/{_id(cuenta_id)}/initial_balance", cuerpo,
                              clave_idempotencia, derivar_clave=True)

    def convertir_en_traslado(transaccion_ids: list[int] | None = None, cuenta_origen_id: int | None = None,
                              moneda_origen: str | None = None, cuenta_destino_id: int | None = None,
                              moneda_destino: str | None = None, monto_origen: float | None = None,
                              monto_destino: float | None = None, comision_cop: int | None = None,
                              fecha: str | None = None, descripcion: str | None = None,
                              clave_idempotencia: str | None = None) -> dict:
        """Traslado entre cuentas propias (p. ej. Davivienda → Nu, o USD → COP). No es ingreso ni gasto.

        Con transaccion_ids (uno o dos: el gasto y, si existe, el ingreso espejo) convierte movimientos ya registrados:
        crea el traslado con sus montos y fecha. No borra nada: los movimientos se conservan con estado "transfer" y
        dejan de contar como ingreso o gasto (el saldo se mueve una sola vez, por el traslado). Convertir otra vez los
        mismos no hace nada. No convierte movimientos ligados a una deuda u obligación: primero
        reclasificar_transaccion para desvincularlos.

        Sin transaccion_ids registra un traslado nuevo: monto_origen y la cuenta de origen (cuenta_origen_id o
        moneda_origen) son obligatorios; el destino por defecto es la cuenta principal. Entre monedas distintas pasa los
        dos montos reales (monto_origen y monto_destino); la diferencia contra la TRM queda como costo financiero.
        Queda auditado."""
        ayuda.puede_escribir()
        cuerpo = _sin_nulos({"from_account_id": cuenta_origen_id, "from_currency": moneda_origen,
                             "to_account_id": cuenta_destino_id, "to_currency": moneda_destino,
                             "from_amount": monto_origen, "to_amount": monto_destino, "fee_amount": comision_cop,
                             "date": fecha, "description": descripcion})
        if transaccion_ids:
            ids = [_id(t) for t in transaccion_ids]
            if len(ids) > 2:
                raise ToolError("pasa uno o dos movimientos (el gasto y, si existe, el ingreso espejo)")
            return ayuda.escribir("convertir_en_traslado", "transactions/convert_to_transfer",
                                  {"transaction_ids": [int(i) for i in ids], **cuerpo}, clave_idempotencia)
        if monto_origen is None or (cuenta_origen_id is None and not moneda_origen):
            raise ToolError("pasa transaccion_ids, o monto_origen y la cuenta de origen (cuenta_origen_id o moneda_origen)")
        return ayuda.escribir("convertir_en_traslado", "account_transfers", cuerpo, clave_idempotencia,
                              derivar_clave=True)

    tools = [cuentas_y_saldos, ascent_flujo_de_caja, crear_cuenta, registrar_saldo_inicial, convertir_en_traslado]
    for tool in tools:
        mcp.add_tool(tool)
    return tools


def _id(valor) -> str:
    texto = str(valor).strip()
    if not texto.isdigit():
        raise ToolError("id inválido")
    return texto
