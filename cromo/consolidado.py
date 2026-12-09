"""El consolidado diario de Ascent, al cerebro de The Cyborg Way (TCW-1 fase 4).

Cada mañana los agentes escriben una nota en projects/ascent/episodic/runs/YYYY-MM-DD-consolidado.md del cerebro,
con un cliente de máquina de Ascent (client_credentials, scope brain:write, solo el space ascent).

Solo conclusiones: totales del mes, desviaciones contra el presupuesto (en porcentaje), alertas y decisiones
sugeridas. Nunca movimientos, conceptos, saldos de cuenta ni números de cuenta: build() solo lee agregados, y
un test lo comprueba con movimientos y saldos marcados.

El envío por correo queda detrás de CONSOLIDADO_POR_CORREO (apagado). Hoy no existe un envío por correo del
consolidado: el flag deja constancia de la decisión y no activa nada.

Variables: BRAIN_ISSUER (https://thecyborgway.dev), BRAIN_CLIENT_ID, BRAIN_CLIENT_SECRET.
"""
import asyncio
import json
import logging
import os
from collections import defaultdict
from datetime import date, timedelta

import httpx

from cromo.server import category_id, category_names, today
from cromo.tokens import BRAIN_ISSUER

log = logging.getLogger(__name__)
POR_CORREO = os.environ.get("CONSOLIDADO_POR_CORREO", "false").lower() == "true"   # apagado: TCW-1
# ASC-5: días sin ningún movimiento de Gmail, con el token sano, antes de avisar (watch vencido o push caído).
SILENCIO_GMAIL_DIAS = 3


def miles(amount) -> str:
    """Un total redondeado a miles de pesos, sin centavos: $1.234k."""
    return f"${round(int(amount or 0) / 1000):,}k".replace(",", ".")


def build(api, day: date | None = None) -> dict:
    """{"path", "frontmatter", "body"} de la nota del día. Solo agregados del mes en curso."""
    day = day or today()
    m, y = day.month, day.year
    summary = api.get_summary(m, y)
    balance = summary.get("balance") or {}
    runway = summary.get("cash_flow_runway") or {}
    spent = defaultdict(int)
    for txn in api.get_transactions(m, y):
        attrs = txn.get("attributes", txn)
        if attrs.get("transaction_type") == "expense" and attrs.get("status") == "confirmed":
            spent[category_id(txn)] += int(attrs.get("amount") or 0)
    names = category_names(api)
    desviaciones = []
    for budget in api.get_budgets(m, y):
        limit = int(budget.get("amount_limit") or 0)
        used = spent.get(str(budget.get("category_id")), 0)
        if limit > 0 and used > limit:
            desviaciones.append((round((used - limit) * 100 / limit), budget.get("category_name")
                                 or names.get(str(budget.get("category_id"))) or "una categoría"))
    desviaciones.sort(reverse=True)
    pendientes = len(api.get_pending_transactions())
    proximas = [o for o in api.get_recurring_obligations() if _vence_en(o, day, 3)]

    flujo = flujo_de_caja(api)
    faltante = (flujo or {}).get("faltante")
    # Con flujo de caja, su faltante reemplaza al margen libre viejo (no se contradicen).
    margen_negativo = flujo is None and (runway.get("commitment_gap") or 0) < 0

    alertas = []
    titular = (flujo or {}).get("titular") if es_flujo_nuevo(flujo) else None
    if titular:
        # ASC-10: el titular lo decide la API; solo "convertir" y "faltante" son alertas.
        if titular.get("tipo") in ("convertir_usd", "faltante"):
            alertas.append(titular.get("texto"))
        faltante = titular.get("tipo") == "faltante"
    elif faltante:
        alertas.append(f"Faltan {miles(faltante.get('monto'))} el {faltante.get('fecha')}, antes del próximo ingreso"
                       f" ({(flujo.get('proximo_ingreso') or {}).get('fecha')}).")
    if margen_negativo:
        alertas.append("El margen libre está en negativo: los compromisos del mes superan lo disponible.")
    if proximas:
        alertas.append(f"{len(proximas)} obligación(es) recurrente(s) vencen en los próximos 3 días.")
    if pendientes:
        alertas.append(f"{pendientes} movimiento(s) pendientes de confirmar.")
    gmail = gmail_alertas(api, day)
    alertas += gmail

    decisiones = []
    for exceso, nombre in desviaciones[:3]:
        decisiones.append(f"Revisar {nombre}: va {exceso} % por encima de su presupuesto.")
    if margen_negativo or faltante:
        decisiones.append("Aplazar gastos no esenciales hasta el próximo ingreso.")
    if pendientes:
        decisiones.append("Confirmar o descartar los movimientos pendientes.")
    if gmail:
        decisiones.append("Reconectar Gmail en ascent.thecyborgway.dev y pedir el backfill de los días sin registrar.")
    if not decisiones:
        decisiones.append("Sin cambios: el mes va dentro de lo previsto.")

    lines = [f"# Consolidado de Ascent — {day.isoformat()}", "",
             "Conclusiones del día, sin movimientos ni datos de cuentas.", "", "## Totales del mes", "",
             f"- Ingresos confirmados: {miles(balance.get('income_confirmed'))}",
             f"- Gastos confirmados: {miles(balance.get('expense_confirmed'))}",
             f"- Gastos pendientes: {miles(balance.get('expense_pending'))}"]
    lines += moneda_lineas(balance)
    if es_flujo_nuevo(flujo):
        lines += ["", "## Flujo de caja", ""] + flujo_lineas(flujo)
    elif flujo:
        tarjeta = flujo.get("tarjeta_por_pagar") or {}
        lines += ["", "## Flujo de caja", "",
                  f"- Pesos disponibles: {miles(flujo.get('pesos_disponibles'))}",
                  f"- Tarjeta por pagar: {miles(tarjeta.get('total'))}, próximo débito {tarjeta.get('proximo_debito')}",
                  f"- Neto de hoy: {miles(flujo.get('neto_hoy'))}"]
    lines += ["", "## Desviaciones", ""]
    lines += [f"- {nombre}: +{exceso} % sobre su presupuesto" for exceso, nombre in desviaciones] or ["- Ninguna categoría pasa su presupuesto."]
    lines += ["", "## Alertas", ""] + ([f"- {a}" for a in alertas] or ["- Ninguna."])
    lines += ["", "## Decisiones sugeridas", ""] + [f"- {d}" for d in decisiones]
    meta = {"project": "ascent", "type": "run", "date": day.isoformat(), "source": "cromo:ascent"}
    return {"path": f"projects/ascent/episodic/runs/{day.isoformat()}-consolidado.md", "frontmatter": meta,
            "body": "\n".join(lines)}


def flujo_de_caja(api) -> dict | None:
    """ASC-8: el flujo de caja de la API (las mismas cifras de la tarjeta del panel), o None si no hay. Solo
    agregados: la nota no lleva terminaciones, saldos por tarjeta ni dólares."""
    get = getattr(api, "get_cash_flow", None)
    if get is None:
        return None
    try:
        return get() or None
    except Exception as exc:   # noqa: BLE001 — el consolidado sale igual, con la nota de siempre
        log.warning(json.dumps({"event": "consolidado", "cash_flow": type(exc).__name__}))
        return None


def es_flujo_nuevo(flujo: dict | None) -> bool:
    """ASC-10: la API trae neto con dólares y titular; si no, es la forma de ASC-8 y se formatea como antes."""
    return bool(flujo) and "neto_total" in flujo


def flujo_lineas(flujo: dict) -> list[str]:
    """ASC-10: las mismas cifras de la API que la tarjeta del panel y ascent_flujo_de_caja. Sin "débito": por tarjeta
    cuándo suele pagar Daniel y hasta cuándo puede pagar sin intereses. Solo la API hace las cuentas."""
    tarjeta = flujo.get("tarjeta_por_pagar") or {}
    margen = (flujo.get("hasta_fin_de_mes") or {}).get("margen_libre") or {}
    lineas = [f"- Pesos disponibles: {miles(flujo.get('pesos_disponibles'))}",
              f"- Tarjeta por pagar: {miles(tarjeta.get('total'))}",
              f"- Neto total: {miles(flujo.get('neto_total'))}",
              f"- Neto solo en pesos: {miles(flujo.get('neto_solo_pesos'))}"]
    if (flujo.get("titular") or {}).get("texto"):
        lineas.append(f"- Titular: {flujo['titular']['texto']}")
    for t in tarjeta.get("por_tarjeta") or []:
        lineas.append(f"- Tarjeta {t.get('terminacion')}: sueles pagar el {t.get('dia_habitual_pago')}, "
                      f"sin intereses hasta {t.get('limite_sin_intereses')}")
    if margen:
        lineas += [f"- Ingresos esperados en USD: {margen.get('ingresos_esperados_usd')} USD "
                   f"(~{miles(margen.get('ingresos_esperados_usd_cop'))})",
                   f"- Margen libre: incluye {miles(margen.get('dolares_cop'))} en dólares y "
                   f"{miles(margen.get('ingresos_esperados_usd_cop'))} esperados en USD",
                   f"- Fórmula del margen libre: {margen.get('formula')}"]
    return lineas


def moneda_lineas(balance: dict) -> list[str]:
    """ASC-6: el consolidado está en COP; si hay cuentas en otra moneda se dice cuántas y con qué TRM se
    convirtieron, sin saldos ni montos (la regla de este archivo: nunca saldos de cuenta)."""
    fx = balance.get("foreign_currency") or {}
    cuentas = [c for c in fx.get("accounts") or [] if c.get("currency") and c.get("currency") != "COP"]
    if not fx.get("includes_foreign") or not cuentas:
        return []
    por_moneda = defaultdict(int)
    for c in cuentas:
        por_moneda[c["currency"]] += 1
    detalle = ", ".join(f"{n} cuenta{'s' if n > 1 else ''} en {cur}" for cur, n in sorted(por_moneda.items()))
    fallback = any((c.get("exchange_rate") or {}).get("fallback") for c in cuentas)
    trm = "la TRM del último día hábil (hoy no hubo TRM publicada)" if fallback else "la TRM de hoy"
    return [f"- Montos en COP. El disponible incluye {detalle}, convertida(s) a COP con {trm}."]


def _ultimo_dia_gmail(api, day: date) -> date | None:
    """El día del último movimiento con source=gmail en este mes o el anterior (solo la fecha)."""
    previo = day.replace(day=1) - timedelta(days=1)
    last = None
    for m, y in ((previo.month, previo.year), (day.month, day.year)):
        for txn in api.get_transactions(m, y):
            attrs = txn.get("attributes", txn)
            if attrs.get("source") != "gmail":
                continue
            try:
                d = date.fromisoformat(str(attrs.get("date"))[:10])
            except ValueError:
                continue
            if d <= day and (last is None or d > last):
                last = d
    return last


def gmail_alertas(api, day: date) -> list[str]:
    """ASC-5: avisa cuando Gmail deja de registrar movimientos, en vez de dejar los totales en cero.
    Mira el token (refresh revocado o vencido → la API responde error) y, con el token sano, el silencio:
    ningún movimiento de Gmail en SILENCIO_GMAIL_DIAS días (watch vencido). Nunca escribe el token."""
    get_token = getattr(api, "get_gmail_token", None)
    if get_token is None:
        return []
    last = _ultimo_dia_gmail(api, day)
    desde = (last + timedelta(days=1)).isoformat() if last else "una fecha desconocida"
    try:
        conn = get_token()
    except httpx.HTTPStatusError:
        return [f"Gmail desconectado desde {desde}: los movimientos de esos días no se están registrando."]
    except Exception as exc:   # noqa: BLE001 — el consolidado sale igual; solo se dice que no se pudo mirar
        log.warning(json.dumps({"event": "consolidado", "gmail_check": type(exc).__name__}))
        return ["No se pudo comprobar la conexión de Gmail hoy."]
    if not conn:
        return ["Gmail no está conectado: los movimientos de los correos no se están registrando."]
    if last is None or (day - last).days >= SILENCIO_GMAIL_DIAS:
        return [f"No entra ningún movimiento de Gmail desde {desde}, aunque el token responde: "
                "revisar el watch de Gmail (la suscripción push)."]
    return []


def _vence_en(obligation: dict, day: date, dias: int) -> bool:
    attrs = obligation.get("attributes", obligation)
    if not attrs.get("active", True) or not attrs.get("due_day"):
        return False
    due_day = int(attrs["due_day"])
    return 0 <= due_day - day.day <= dias


def machine_token(issuer: str = BRAIN_ISSUER, http=None) -> str:
    """Un token del cerebro para el cliente de máquina de Ascent (client_credentials, brain:write)."""
    http = http or httpx
    answer = http.post(f"{issuer}/token", data={"grant_type": "client_credentials", "scope": "brain:write"},
                       auth=(os.environ["BRAIN_CLIENT_ID"], os.environ["BRAIN_CLIENT_SECRET"]), timeout=20)
    answer.raise_for_status()
    return answer.json()["access_token"]


async def write_note(note: dict, token: str, issuer: str = BRAIN_ISSUER) -> dict:
    """create_note en el MCP del cerebro, con el token de máquina. Nunca se registra el token."""
    import httpx2
    from mcp import ClientSession
    from mcp.client.streamable_http import streamable_http_client
    async with httpx2.AsyncClient(timeout=60, headers={"Authorization": f"Bearer {token}"}) as http:
        async with streamable_http_client(f"{issuer}/mcp", http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                answer = await session.call_tool("create_note", note)
                text = answer.content[0].text if answer.content else ""
                return {"error": text} if answer.is_error else json.loads(text)


async def run(api, demo_account_id: str | None = None) -> dict:
    """El trabajo diario del scheduler: arma el consolidado (en un hilo: la API de Rails es síncrona) y lo escribe
    en el cerebro. ASC-4: nunca desde la cuenta demo; si api apunta a ella, no se arma ni se envía nada."""
    if not os.environ.get("BRAIN_CLIENT_ID"):
        return {"skipped": "sin BRAIN_CLIENT_ID"}
    account = str(getattr(api, "account_id", "") or "")
    if demo_account_id and account == str(demo_account_id):
        log.warning(json.dumps({"event": "consolidado", "skipped": "cuenta demo"}))
        return {"skipped": "cuenta demo"}
    loop = asyncio.get_running_loop()
    note = await loop.run_in_executor(None, build, api)
    token = await loop.run_in_executor(None, machine_token)
    result = await write_note(note, token)
    log.info(json.dumps({"event": "consolidado", "path": note["path"], "ok": "error" not in result}))
    return result
