"""ASC-5: el consolidado diario avisa cuando Gmail deja de registrar movimientos, en vez de mostrar
totales en cero como si no hubiera gastos. Dos señales: el token de Gmail falla (refresh revocado o
vencido) o, con el token sano, no entra ningún movimiento de Gmail en varios días (watch vencido)."""
from datetime import date

import httpx

from cromo import consolidado
from tests.test_cromo import FakeApi


def _http_error(status: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://api.test/api/v1/me/email_connection/token")
    return httpx.HTTPStatusError("x", request=request, response=httpx.Response(status, request=request))


class GmailApi(FakeApi):
    """FakeApi con movimientos de Gmail hasta last_gmail_day y un token que responde según token_status."""

    def __init__(self, token_status: int = 200, last_gmail_day: str | None = "2026-11-29"):
        self.token_status = token_status
        self.last_gmail_day = last_gmail_day

    def get_transactions(self, m, y):
        rows = super().get_transactions(m, y)
        if self.last_gmail_day and date.fromisoformat(self.last_gmail_day).month == m:
            rows.append({"id": "g1", "attributes": {"date": self.last_gmail_day, "concept": "x", "amount": 1000,
                                                    "transaction_type": "expense", "status": "confirmed",
                                                    "source": "gmail"}})
        return rows

    def get_gmail_token(self):
        if self.token_status == 404:
            return None
        if self.token_status != 200:
            raise _http_error(self.token_status)
        return {"access_token": "NUNCA-EN-LA-NOTA", "provider": "gmail"}


def body(api, day=date(2026, 12, 3)) -> str:
    return consolidado.build(api, day)["body"]


def test_a_failing_gmail_token_is_an_alert_with_the_day_it_stopped():
    text = body(GmailApi(token_status=422))
    assert "Gmail desconectado desde 2026-11-30: los movimientos de esos días no se están registrando." in text
    assert "Reconectar Gmail" in text
    assert "NUNCA-EN-LA-NOTA" not in text


def test_gmail_not_connected_is_an_alert():
    assert "Gmail no está conectado" in body(GmailApi(token_status=404))


def test_a_healthy_token_with_days_of_silence_points_at_the_watch():
    text = body(GmailApi(last_gmail_day="2026-11-29"), day=date(2026, 12, 3))
    assert "No entra ningún movimiento de Gmail desde 2026-11-30" in text
    assert "watch" in text


def test_a_healthy_gmail_adds_no_alert():
    text = body(GmailApi(last_gmail_day="2026-12-02"), day=date(2026, 12, 3))
    assert "Gmail" not in text


def test_the_token_is_never_written_and_a_broken_check_is_said_plainly():
    class Boom(GmailApi):
        def get_gmail_token(self):
            raise RuntimeError("sin red")
    text = body(Boom())
    assert "No se pudo comprobar la conexión de Gmail" in text
