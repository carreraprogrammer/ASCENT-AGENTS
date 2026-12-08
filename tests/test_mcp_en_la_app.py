"""ASC-7: /mcp montado en la app real (main.app) autentica el token del cerebro.

En producción /mcp respondía 401 a todo token, válido o no, sin pasar por el verificador: main.py copiaba las
rutas del servidor MCP a la app de FastAPI pero no su middleware de autenticación (BearerAuthBackend), así que
RequireAuthMiddleware nunca veía un usuario. Las pruebas del cromo usan el servidor MCP solo y no lo veían.
"""
import json
import time
import uuid

import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import ec
from jwt.algorithms import ECAlgorithm
from starlette.testclient import TestClient

import main
from cromo import tokens

INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}}
HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture(scope="module")
def app_y_token():
    """Una sola app para todo el módulo: el gestor de sesiones del MCP solo arranca una vez por proceso."""
    monkeypatch = pytest.MonkeyPatch()
    key = ec.generate_private_key(ec.SECP256R1())
    jwk = json.loads(ECAlgorithm.to_jwk(key.public_key()))
    jwk.update(kid="k-test", alg="ES256", use="sig")
    monkeypatch.setattr(main.cromo_mcp._token_verifier.keys, "fetch", lambda url: {"keys": [jwk]})
    monkeypatch.setattr(main.cromo_mcp._token_verifier.keys, "keys", {})
    monkeypatch.setattr(main.sched, "start", lambda: None)
    monkeypatch.setattr(main.sched, "stop", lambda: None)

    def token(**cambios):
        now = int(time.time())
        claims = {"iss": tokens.BRAIN_ISSUER, "sub": "u1", "aud": tokens.ASCENT_RESOURCE,
                  "scope": "ascent:read ascent:write", "client_id": "c", "iat": now, "exp": now + 300,
                  "jti": uuid.uuid4().hex, "act": {"sub": tokens.BRAIN_ISSUER}} | cambios
        return jwt.encode(claims, key, algorithm="ES256", headers={"kid": "k-test"})
    with TestClient(main.app, base_url="https://daniel15k-agents-production.up.railway.app") as c:
        yield c, token
    monkeypatch.undo()


def test_un_token_valido_del_cerebro_entra_a_mcp_en_la_app_real(app_y_token):
    c, firmado = app_y_token
    r = c.post("/mcp", headers=HEADERS | {"Authorization": f"Bearer {firmado()}"}, json=INIT)
    assert r.status_code == 200, r.text[:200]


def test_un_token_para_otro_recurso_sigue_rechazado(app_y_token):
    c, firmado = app_y_token
    r = c.post("/mcp", headers=HEADERS | {"Authorization": f"Bearer {firmado(aud='https://thecyborgway.dev/mcp')}"},
               json=INIT)
    assert r.status_code == 401


def test_las_rutas_propias_de_la_app_siguen_respondiendo(app_y_token):
    c, _ = app_y_token
    assert c.get("/health").status_code == 200
    assert c.get("/.well-known/cromo.json").json()["slug"] == "ascent"
    assert c.get("/.well-known/oauth-protected-resource/mcp").status_code == 200
