"""El manifiesto de Ascent como cromo: GET /.well-known/cromo.json (TCW-1 fase 3 y 4).

El cerebro lo lee al registrar el cromo por URL. resource es el recurso canónico: el aud que Ascent exige en los
tokens. space es el space del cerebro donde Ascent puede escribir (su consolidado diario).

demo (ASC-4) documenta el contrato del claim demo: cuando el token intercambiado trae "demo": true (el cerebro lo
agrega si el intercambio pide demo=true o si el interruptor "Mostrar con datos de ejemplo" está activo para este
cromo), todas las herramientas ascent.* responden con los datos ficticios de la cuenta demo, en solo lectura. El
cerebro valida que claim sea "demo" (cyborg-brain-server, brain_server/cromos.py, ADR-0015).
"""
from cromo.tokens import ASCENT_RESOURCE

MANIFEST = {
    "slug": "ascent",
    "name": {"es": "Ascent", "en": "Ascent"},
    "description": {
        "es": "Finanzas personales: lee tus gastos, encuentra patrones y arma tu presupuesto.",
        "en": "Personal finance: reads your spending, finds the patterns and builds your budget.",
    },
    "mcp_url": ASCENT_RESOURCE,
    "resource": ASCENT_RESOURCE,
    "scopes": ["ascent:read", "ascent:write"],
    "space": "ascent",
    "status": "available",
    # TCW-2 (cerebro, ADR-0016): lo que muestra la página de Cromos. Las herramientas son las de cromo/server.py.
    "app_url": "https://ascent.thecyborgway.dev",
    "tools": [
        {"name": "resumen_mes", "access": "read",
         "description": {"es": "Ingresos, gastos y margen del mes.", "en": "The month's income, spending and margin."}},
        {"name": "gasto_por_categoria", "access": "read",
         "description": {"es": "Cuánto va cada categoría contra su presupuesto.",
                         "en": "How each category is doing against its budget."}},
        {"name": "obligaciones_proximas", "access": "read",
         "description": {"es": "Pagos recurrentes que vencen pronto.", "en": "Recurring payments coming due."}},
        {"name": "ultimos_movimientos", "access": "read",
         "description": {"es": "Los movimientos más recientes.", "en": "The most recent transactions."}},
        # ASC-7: lo que alcanza para organizar las finanzas desde el chat.
        {"name": "listar_transacciones", "access": "read",
         "description": {"es": "Movimientos de cualquier rango, con filtros y paginados.",
                         "en": "Transactions for any date range, filtered and paginated."}},
        {"name": "resumen_periodo", "access": "read",
         "description": {"es": "Totales por gaveta y subcategoría de cualquier periodo.",
                         "en": "Totals by bucket and subcategory for any period."}},
        {"name": "deudas", "access": "read",
         "description": {"es": "Deudas: saldo, cuota, tasa, plazo restante y estado.",
                         "en": "Debts: balance, payment, rate, remaining term and status."}},
        {"name": "obligaciones_recurrentes", "access": "read",
         "description": {"es": "Pagos fijos del mes y la deuda a la que pertenecen.",
                         "en": "Fixed monthly payments and the debt they belong to."}},
        {"name": "presupuesto", "access": "read",
         "description": {"es": "El presupuesto del mes por categoría contra lo gastado.",
                         "en": "The month's budget per category against spending."}},
        {"name": "fuentes_de_ingreso", "access": "read",
         "description": {"es": "De dónde llega tu ingreso y cuándo.", "en": "Where your income comes from and when."}},
        {"name": "registrar_gasto", "access": "write",
         "description": {"es": "Registra un gasto en Ascent.", "en": "Records an expense in Ascent."}},
        {"name": "registrar_ingreso", "access": "write",
         "description": {"es": "Registra un ingreso en Ascent.", "en": "Records an income in Ascent."}},
        {"name": "confirmar_transaccion", "access": "write",
         "description": {"es": "Confirma un movimiento pendiente.", "en": "Confirms a pending transaction."}},
        {"name": "reclasificar_transaccion", "access": "write",
         "description": {"es": "Cambia tipo, categoría o la deuda u obligación de un movimiento.",
                         "en": "Changes a transaction's type, category or linked debt or obligation."}},
        {"name": "crear_o_editar_deuda", "access": "write",
         "description": {"es": "Crea o actualiza una deuda.", "en": "Creates or updates a debt."}},
        {"name": "crear_o_editar_obligacion", "access": "write",
         "description": {"es": "Crea o actualiza un pago recurrente.", "en": "Creates or updates a recurring payment."}},
        {"name": "fijar_presupuesto", "access": "write",
         "description": {"es": "Fija el presupuesto del mes de una categoría.",
                         "en": "Sets a category's budget for a month."}},
        # Sobre ASC-6: cuentas de dinero en COP y USD.
        {"name": "cuentas_y_saldos", "access": "read",
         "description": {"es": "Tus cuentas, su saldo en su moneda y el total en pesos.",
                         "en": "Your accounts, their balance in their currency and the total in pesos."}},
        {"name": "ascent_flujo_de_caja", "access": "read",
         "description": {"es": "Cuánto tienes hoy (pesos y dólares), la tarjeta por pagar con cuándo sueles pagar y qué hacer si no alcanza.",
                         "en": "What you have today (pesos and dollars), the credit card balance due with your usual pay day and what to do if it is not enough."}},
        {"name": "crear_cuenta", "access": "write",
         "description": {"es": "Crea una cuenta (COP o USD).", "en": "Creates an account (COP or USD)."}},
        {"name": "registrar_saldo_inicial", "access": "write",
         "description": {"es": "Registra el saldo inicial real de una cuenta.",
                         "en": "Records an account's real starting balance."}},
        {"name": "convertir_en_traslado", "access": "write",
         "description": {"es": "Registra un traslado entre tus cuentas, o convierte en traslado un movimiento mal "
                               "registrado (sin borrarlo).",
                         "en": "Records a transfer between your accounts, or turns a mis-recorded transaction into "
                               "one (without deleting it)."}},
        # ASC-14: pagos a obligaciones y deudas, fuentes de ingreso y el agente de consulta.
        {"name": "aplicar_pago_a_obligacion", "access": "write",
         "description": {"es": "Aplica un movimiento como pago de una obligación (o deshace la aplicación).",
                         "en": "Applies a transaction as a payment of an obligation (or undoes it)."}},
        {"name": "registrar_pago_deuda", "access": "write",
         "description": {"es": "Registra un movimiento como cuota o abono a capital de una deuda.",
                         "en": "Records a transaction as an installment or principal payment on a debt."}},
        {"name": "crear_o_editar_fuente_de_ingreso", "access": "write",
         "description": {"es": "Crea o actualiza una fuente de ingreso: monto, cadencia y días de pago.",
                         "en": "Creates or updates an income source: amount, cadence and pay days."}},
        {"name": "preguntar_al_agente", "access": "read",
         "description": {"es": "Pregunta al agente de Ascent, por ejemplo por qué clasificó un movimiento. Solo lee.",
                         "en": "Asks Ascent's agent, for example why it classified a transaction. Read only."}},
    ],
    "scope_descriptions": {
        "ascent:read": {"es": "Leer tus finanzas en Ascent: movimientos, resúmenes, deudas, obligaciones, presupuesto "
                              "e ingresos.",
                        "en": "Read your finances in Ascent: transactions, summaries, debts, obligations, budget "
                              "and income."},
        "ascent:write": {"es": "Organizar tus finanzas en Ascent en tu nombre: registrar, confirmar y reclasificar "
                               "movimientos; editar deudas, obligaciones y presupuesto. Cada cambio queda auditado; "
                               "nunca borra.",
                         "en": "Organize your finances in Ascent on your behalf: record, confirm and reclassify "
                               "transactions; edit debts, obligations and budget. Every change is audited; it never "
                               "deletes."},
    },
    "demo": {
        "claim": "demo",
        "effect": {
            "es": "Las herramientas responden con los datos ficticios de la cuenta demo, en solo lectura.",
            "en": "The tools answer with the demo account's fictional data, read only.",
        },
    },
}
