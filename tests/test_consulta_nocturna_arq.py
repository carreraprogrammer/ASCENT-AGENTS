"""ASC-6: el nocturno sin bank_senders (modo keywords) debe alcanzar los correos de ARQ en dólares.

"You received <monto> USD from <pagador>" no contiene ninguna de las palabras financieras en español o inglés
de la consulta universal, así que el remitente de ARQ entra por dominio en la misma consulta.
"""
from agents import nightly


def test_la_consulta_universal_incluye_el_remitente_de_arq():
    assert "from:arqfinance.com" in nightly._GMAIL_FINANCIAL_QUERY


def test_la_consulta_universal_incluye_received():
    assert " received " in f" {nightly._GMAIL_FINANCIAL_QUERY} "
