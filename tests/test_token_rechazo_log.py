"""ASC-7: cuando Ascent rechaza un token del cerebro deja una línea de log con la razón, sin el token.

En producción /mcp responde 401 y no se ve por qué. La línea dice la clase de la excepción (o la regla que falló),
el iss y el aud del token sin verificar (URLs públicas), los esperados y si el kid es conocido. Nunca el token, el
sub, ni el contenido de los scopes.
"""
import json
import logging
import time

import jwt
from cryptography.hazmat.primitives.asymmetric import ec

from cromo.tokens import BrainTokenVerifier, Keys

ISSUER = "https://brain.test"
RESOURCE = "https://ascent.test/mcp"
KEY = ec.generate_private_key(ec.SECP256R1())
OTHER = ec.generate_private_key(ec.SECP256R1())
JWKS = {"keys": [jwt.algorithms.ECAlgorithm.to_jwk(KEY.public_key(), as_dict=True) | {"kid": "k1", "alg": "ES256"}]}
SUB = "u_sujeto_privado_123"
SCOPE = "ascent:read scope-secreto-xyz"


def token(aud=RESOURCE, iss=ISSUER, exp=300, key=KEY, kid="k1", **extra) -> str:
    now = int(time.time())
    claims = {"iss": iss, "sub": SUB, "aud": aud, "scope": SCOPE, "iat": now, "exp": now + exp} | extra
    return jwt.encode(claims, key, algorithm="ES256", headers={"kid": kid})


def verifier() -> BrainTokenVerifier:
    return BrainTokenVerifier(Keys("https://brain.test/jwks", fetch=lambda url: JWKS), ISSUER, RESOURCE)


def rejected_lines(caplog) -> list[dict]:
    lines = []
    for record in caplog.records:
        if record.name != "cromo.tokens":
            continue
        data = json.loads(record.getMessage())
        if data.get("event") == "token_rejected":
            lines.append(data)
    return lines


def assert_sin_secretos(caplog, raw: str):
    text = caplog.text
    assert raw not in text
    assert raw.split(".")[2] not in text  # ni la firma
    assert SUB not in text
    assert "scope-secreto-xyz" not in text


def test_aud_equivocado_registra_razon_iss_y_aud(caplog):
    caplog.set_level(logging.INFO, logger="cromo.tokens")
    raw = token(aud="https://otro.test/mcp")
    assert verifier().claims(raw) is None
    [line] = rejected_lines(caplog)
    assert line["reason"] == "InvalidAudienceError"
    assert line["aud"] == "https://otro.test/mcp"
    assert line["iss"] == ISSUER
    assert line["expected_aud"] == RESOURCE
    assert line["expected_iss"] == ISSUER
    assert line["kid_known"] is True
    assert_sin_secretos(caplog, raw)


def test_iss_equivocado_registra_razon(caplog):
    caplog.set_level(logging.INFO, logger="cromo.tokens")
    raw = token(iss="https://otro-cerebro.test")
    assert verifier().claims(raw) is None
    [line] = rejected_lines(caplog)
    assert line["reason"] == "InvalidIssuerError"
    assert line["iss"] == "https://otro-cerebro.test"
    assert_sin_secretos(caplog, raw)


def test_kid_desconocido_lo_dice(caplog):
    caplog.set_level(logging.INFO, logger="cromo.tokens")
    raw = token(kid="k-rotada")
    assert verifier().claims(raw) is None
    [line] = rejected_lines(caplog)
    assert line["reason"] == "unknown_kid"
    assert line["kid_known"] is False
    assert line["aud"] == RESOURCE
    assert_sin_secretos(caplog, raw)


def test_firma_invalida_y_expirado(caplog):
    caplog.set_level(logging.INFO, logger="cromo.tokens")
    v = verifier()
    firmado_por_otro, vencido = token(key=OTHER), token(exp=-60)
    assert v.claims(firmado_por_otro) is None
    assert v.claims(vencido) is None
    reasons = [line["reason"] for line in rejected_lines(caplog)]
    assert reasons == ["InvalidSignatureError", "ExpiredSignatureError"]
    assert_sin_secretos(caplog, firmado_por_otro)
    assert_sin_secretos(caplog, vencido)


def test_aud_en_lista_se_registra_como_lista(caplog):
    caplog.set_level(logging.INFO, logger="cromo.tokens")
    raw = token(aud=["https://a.test/mcp", "https://b.test/mcp"])
    assert verifier().claims(raw) is None
    [line] = rejected_lines(caplog)
    assert line["aud"] == ["https://a.test/mcp", "https://b.test/mcp"]


def test_token_basura_no_rompe_y_registra(caplog):
    caplog.set_level(logging.INFO, logger="cromo.tokens")
    assert verifier().claims("esto-no-es-un-jwt") is None
    [line] = rejected_lines(caplog)
    assert line["reason"] == "DecodeError"
    assert line["iss"] is None and line["aud"] is None
    assert "esto-no-es-un-jwt" not in caplog.text


def test_token_valido_no_registra_rechazo(caplog):
    caplog.set_level(logging.INFO, logger="cromo.tokens")
    assert verifier().claims(token())["sub"] == SUB
    assert rejected_lines(caplog) == []
