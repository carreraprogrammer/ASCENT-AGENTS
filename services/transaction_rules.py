"""Reglas compartidas para agentes que crean o clasifican transacciones."""

from __future__ import annotations

import os
import re


CARD_PAYMENT_RE = re.compile(
    r"(descuento\s+pago|pago|abono|abonad[oa]|pago\s+m[ií]nimo|d[eé]bito).*"
    r"(tarjeta\s+de\s+cr[eé]dito|tarjeta\s+credito|\btc\b)"
    r"|"
    r"(tarjeta\s+de\s+cr[eé]dito|tarjeta\s+credito|\btc\b).*"
    r"(pago|abono|abonad[oa]|pago\s+m[ií]nimo)",
    re.IGNORECASE,
)


def _owner_identity_pattern(full_name: str, transfer_key: str) -> str | None:
    """Alternativas que identifican al dueño como destinatario de una transferencia.

    full_name: "Nombre Segundo Apellido" → matchea el primer nombre seguido de
    cualquiera de los demás tokens. transfer_key: una o varias llaves (Bre-B,
    documento, celular) separadas por coma.
    """
    alternatives: list[str] = []
    first, *rest = full_name.split() or [""]
    if first and rest:
        others = "|".join(re.escape(token) for token in rest)
        alternatives.append(rf"{re.escape(first)}\s+({others})")
    alternatives.extend(re.escape(key.strip()) for key in transfer_key.split(",") if key.strip())
    return "|".join(alternatives) or None


def build_self_transfer_re(full_name: str, transfer_key: str) -> re.Pattern[str]:
    identity = _owner_identity_pattern(full_name, transfer_key)
    if identity is None:
        # Sin identidad configurada no hay forma de saber que el destino es propio:
        # nunca matchea y la transferencia cae en AMBIGUOUS_OUTBOUND_TRANSFER_RE (pending).
        return re.compile(r"(?!)")
    return re.compile(
        rf"(env[ií]o|transferencia\s+enviada).*(bre-b|llave).*({identity})",
        re.IGNORECASE,
    )


# La identidad del dueño vive en el entorno, no en el código.
SELF_TRANSFER_RE = build_self_transfer_re(
    os.environ.get("OWNER_FULL_NAME", ""),
    os.environ.get("OWNER_TRANSFER_KEY", ""),
)

INBOUND_TRANSFER_RE = re.compile(
    r"(abono|transferencia|recibiste|recibido).*(bre-b|llave|cta\s+de\s+ahorros|cuenta\s+de\s+ahorros)",
    re.IGNORECASE,
)
# Transferencia SALIENTE a una llave/Bre-B sin destinatario identificable: el banco no dice
# si la llave es propia o de otra persona, así que puede ser un pago real. No se descarta:
# se fuerza a pending para revisión. (SELF_TRANSFER_RE cubre el caso claramente propio → guard.)
AMBIGUOUS_OUTBOUND_TRANSFER_RE = re.compile(
    r"transferencia\s+a\s+una\s+llave|(env[ií]o|transferencia\s+enviada|descuento\s+transferencia).*(bre-b|llave)",
    re.IGNORECASE,
)


SUBCATEGORY_REFERENCE = """\
═══ CLASIFICÁS EN DOS EJES INDEPENDIENTES ═══
Cada gasto tiene un TIER (agencia) y una FUNCIÓN (qué es). Son ORTOGONALES: una misma
función puede ir con cualquier tier. Mandá SIEMPRE category_code (tier) + subcategory_code (función).

── EJE 1 · TIER (category_code) — pregunta única ──
  "Si mi situación empeora, ¿qué margen tengo sobre este gasto?"
    No puedo dejar de pagarlo sin incumplir una obligación   → committed
    Lo sigo necesitando aunque reduzca el monto (mínimo > 0)  → necessary
    Podría llevarlo a CERO en una crisis                      → discretionary (= "Flexible")

── EJE 2 · FUNCIÓN (subcategory_code) — qué es (lista plana, sirve para cualquier tier) ──
  arriendo, creditos, seguros, servicios_publicos, colegiaturas,
  mercado, almuerzo, gasolina, transporte, salud, ejercicio, celular, herramientas,
  restaurantes, delivery, ocio, ropa, tecnologia, suscripciones, cursos, suplementos, social
  income (category_code=income): salario, freelance, reembolso, arriendo_recibido, otros_ingreso
  unknown: si el tier no está claro — subcategory_code null

── La MISMA función abarca tiers (elegí el tier por la pregunta, no por la función) ──
  Medicina / EPS               → necessary + salud
  Tratamiento electivo, boxeo  → discretionary + salud   (elegido, cortable en crisis)
  Mercado básico               → necessary + mercado
  Restaurante con familia      → discretionary + social

── ALMUERZO (regla del usuario) ──
  Comida en horario de almuerzo (~12:00–15:00) → necessary + almuerzo. El almuerzo NO es
  negociable (necessary), no discretionary/restaurantes. El usuario suele ir a los mismos
  sitios, así que el historial (classification_hints) ya lo sugiere para esos comercios —
  respetalo. La comida fuera de ese horario sigue la pregunta única (cena/antojo → normalmente flexible).

═══ NOTA (RFC-0001) ═══
AHORRO / INVERSIÓN-INSTRUMENTO (aporte a fondo de emergencia, aporte o retiro de bolsillo,
CDT, acciones, cripto) NO es un gasto ni un tier. Usá las herramientas de ahorro/metas
(savings_goal / sinking_fund), no una categoría de gasto.
"""


AMBIGUITY_RULES = """\
═══ REGLA DE AMBIGÜEDAD EN SUBCATEGORÍA ═══
- Clasificar directamente si el contexto hace clara la subcategoría.
- Preguntar SOLO cuando la diferencia de categoría conductual cambia el análisis y el contexto no lo resuelve.
  * Casos donde SE clasifica directamente (nunca preguntar):
    - "Fui a restaurante con mis papás / familia / pareja / amigo" → discretionary/social
    - "Pagué el arriendo" → committed/arriendo
    - "Compré en el Éxito / tienda / supermercado" → necessary/mercado
    - "Tamales / comida / almuerzo" sin mención de persona → discretionary/restaurantes
    - "74.000 cafetería con familia" → discretionary/social
    - "Pagué un curso online" → discretionary/cursos
  * Casos donde SÍ se pregunta:
    - "Compré audífonos Sony" → ¿necessary/herramientas (si es para trabajo) o discretionary/tecnologia (si es ocio)?
- Si el mensaje menciona otra persona (familia, amigo, pareja, nombre propio), la subcategoría discretionary/social es implícita.
- Para montos menores a 50.000 COP con contexto claro, no preguntar — clasificar directamente.
- El usuario siempre puede cambiar la clasificación después.
- Si vas a preguntar la categoría con botones inline, primero creá la transacción con tu mejor clasificación provisional o status="pending"; luego enviá botones con callback_data "cat:{txn_id}:{subcat_code}".
"""


CREDIT_CARD_RULES = """\
═══ REGLA — DEUDA vs TARJETA DE CRÉDITO (NO las confundas) ═══
Son cosas opuestas. La distinción es semántica y vale para cualquier banco:

1) PAGO / ABONO / CUOTA DE UN CRÉDITO O PRÉSTAMO (libre inversión, vehículo, hipoteca,
   crédito de consumo; textos tipo "Pago a Crédito", "Abono a crédito", "Cuota crédito",
   "Pago de préstamo/obligación"):
   Es plata REAL saliendo de tu cuenta para servir una deuda → SÍ registrar como gasto con
   create_transaction, payment_source="debit", subcategoría "creditos". El backend lo vincula
   a la deuda / obligación recurrente automáticamente. NO lo ignores.

2) PAGO DE LA TARJETA DE CRÉDITO (pagar el estado de cuenta del plástico; textos que dicen
   explícitamente "tarjeta de crédito" o "TC": "Pago Tarjeta de Crédito", "Pago TC",
   "Abono TC", "pago mínimo de la tarjeta"):
   Es un traslado entre cuentas propias (baja la cuenta de dinero y el pasivo de la tarjeta),
   no un gasto nuevo → NO crear transacción. El código lo registra como traslado.
   Hay dos patrones, y los dos llegan con el mismo texto ("Descuento Pago Tarjeta de Credito")
   sin decir a cuál tarjeta van: el abono suelto (una compra o varias que se abonan desde la
   app, a veces el mismo día o 1-3 días después) y el pago del corte (el pago mínimo del
   estado de cuenta). La API decide tarjeta y patrón con el monto, las compras recientes, el
   saldo de cada pasivo y la ventana del corte. El agente no decide ni la tarjeta ni el
   patrón: no decidas nada de eso, solo manda monto, fecha y llave. Si no encaja con claridad,
   la API lo deja por revisar, sin mover saldos.
   Ninguno de los dos es un gasto del mes (las compras ya contaron al hacerse): nunca gasto.
   Solo el residuo de intereses y cargos va a "Costos financieros", y lo registra la API.

Regla de oro: si es un pago AL plástico (menciona "tarjeta de crédito"/"TC") → traslado, nunca gasto.
Si es un pago A un crédito o préstamo → registrar como gasto debit. "crédito" solo (sin
"tarjeta") significa préstamo/deuda, NO tarjeta.

3) COMPRAS con tarjeta de crédito: registrar con payment_source="credit_card".
   El gasto se imputa al momento de la compra, como cualquier otro gasto confirmado. Sube el
   pasivo de esa tarjeta (por su terminación de 4 dígitos, card_last4) y no resta de la cuenta
   de dinero. "Compra Reversada" no es un gasto nuevo: baja el pasivo y anula la compra.
"""


TRANSFER_RULES = """\
═══ REGLA — TRANSFERENCIAS ENTRE CUENTAS PROPIAS ═══
Mover plata entre cuentas propias, llaves propias, bolsillos o tarjeta propia NO es ingreso ni gasto.
Solo descartá cuando el texto identifica CLARAMENTE que el destino es tuyo (tu nombre, tu cédula,
tu propia cuenta/llave/tarjeta). En ese caso no registres una transacción confirmada.

⚠️ "Transferencia a una llave" / Bre-B SALIENTE sin destinatario identificable (ej. Davivienda:
"Descuento Transferencia a una llave", "App Davivienda", sin nombre de quien recibe): NO la descartes.
Una llave puede ser de OTRA persona → es un pago real (gasto). Como el banco no dice de quién es la
llave, registrala SIEMPRE como gasto pending (payment_source="debit", status="pending") para que el
usuario confirme si fue pago a un tercero o movimiento interno. Nunca la ignores por completo.
Si hay duda real sobre si es ingreso externo o movimiento interno, crea una transacción pending para revisión.
"""


ANNOUNCEMENT_VS_FACT_RULES = """\
═══ REGLA — HECHO VS. ANUNCIO ═══
Solo se registra lo que ya ocurrió. Un correo o mensaje confirma un hecho que ya ocurrió ("recibiste",
"llegó", "se acreditó", "se debitó") o anuncia algo que va a ocurrir o está en proceso ("va en camino",
"llegará el 15", "en tránsito", "programado", "fecha estimada"). Un anuncio no es un movimiento: no crees
una transacción confirmada con él. Si el texto no deja claro cuál de los dos es, no lo confirmes: déjalo
por revisar (pending) o descártalo si no hay nada que registrar. La confirmación de llegada, cuando
llegue, es la que se registra.
"""


POSSIBLE_TRANSFER_RULES = """\
═══ REGLA — POSIBLE TRASLADO PROPIO (possible_transfer) ═══
Una entrada de dinero puede ser un traslado entre cuentas del propio usuario y no un ingreso real. Antes de
registrar una entrada, llamá list_financial_accounts y list_recent_transactions (ventana de unos días antes
de la fecha del correo) y razoná con estas señales:
  - gateway_sender: el remitente es un intermediario de pagos o una plataforma de divisas, no el pagador final.
  - no_matching_income_source: ninguna fuente de ingreso del usuario coincide con el remitente o el monto.
  - account_other_currency: el usuario tiene una cuenta en otra moneda desde donde pudo salir el dinero.
  - near_outflow: hay una salida reciente propia de monto equivalente (misma moneda o tras conversión).
Si las señales indican un posible traslado: create_transaction con status="pending",
metadata.review_reason="possible_transfer" y metadata.possible_transfer = {reason (texto legible, obligatorio),
signals (lista de las señales anteriores), counterpart_transaction_id (id de la salida emparejada, o null si
hay entrada sin salida), suggested_account ({"institution": texto libre} si ninguna cuenta del usuario
corresponde a la institución, si no null)}. Sin sugerencia de cuenta, usá la cuenta por defecto.
Un ingreso con fuente conocida y sin salida cercana es un ingreso normal: sin marca.
No ejecutes el traslado ni lo registres como traslado: solo proponé el par para que el usuario decida.
No crees cuentas: suggested_account es solo un texto para que lo vea el usuario.
Una salida sin entrada no genera ingreso, traslado ni marca.
"""


TRANSACTION_CREATION_RULES = "\n\n".join([
    SUBCATEGORY_REFERENCE,
    ANNOUNCEMENT_VS_FACT_RULES,
    AMBIGUITY_RULES,
    CREDIT_CARD_RULES,
    TRANSFER_RULES,
    POSSIBLE_TRANSFER_RULES,
])


def transaction_guard_reason(text: str) -> str | None:
    """Razón determinística para impedir que un agente cree una transacción."""
    if CARD_PAYMENT_RE.search(text):
        return "credit_card_payment"
    if SELF_TRANSFER_RE.search(text):
        return "self_transfer"
    return None


def should_force_pending(text: str) -> bool:
    if SELF_TRANSFER_RE.search(text):
        # Transferencia claramente propia → la maneja el guard, no forzar pending aquí.
        return False
    return bool(INBOUND_TRANSFER_RE.search(text) or AMBIGUOUS_OUTBOUND_TRANSFER_RE.search(text))


def normalize_categories(raw_rows: list[dict]) -> list[dict]:
    categories: list[dict] = []
    for raw in raw_rows:
        attributes = raw.get("attributes", raw)
        subcategories = raw.get("relationships", {}).get("subcategories", {}).get("data", [])
        categories.append(
            {
                "id": raw.get("id"),
                "name": attributes.get("name"),
                "code": attributes.get("code"),
                "category_type": attributes.get("category_type"),
                "subcategories": [
                    {
                        "id": sub.get("id"),
                        "name": sub.get("attributes", {}).get("name"),
                        "code": sub.get("attributes", {}).get("code"),
                    }
                    for sub in subcategories
                ],
            }
        )
    return categories


def quick_category_buttons(categories: list[dict], transaction_type: str | None = None) -> list[dict]:
    preferred = (
        ["salario", "freelance", "reembolso", "otros_ingreso"]
        if transaction_type == "income"
        else ["restaurantes", "mercado", "transporte", "tecnologia", "social", "creditos"]
    )
    by_code = {
        sub.get("code"): sub
        for cat in categories
        for sub in cat.get("subcategories", [])
        if sub.get("code")
    }
    buttons = []
    for code in preferred:
        sub = by_code.get(code)
        if sub:
            buttons.append({"text": sub.get("name") or code, "code": code})
    return buttons
