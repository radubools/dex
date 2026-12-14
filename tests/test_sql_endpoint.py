"""DEX-428: /api/sql must not trust a loopback address that is dex-web's own.

Every shipped topology fronts the API with dex-web, which relays /api over
127.0.0.1 — so the loopback check alone answered every proxied request from an
anonymous internet visitor. The proxy stamps relayed requests with `x-dex-web`
(`web/apiServer.ts`); a stamped request must authenticate like on any other
route, and an unstamped one keeps the unauthenticated loopback-only behaviour
the widget frame needs.

No database here: the guard runs before the pool, and the cases that get past
it have the pool's `run` replaced.
"""

from __future__ import annotations

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

from dex.sql import PROXY_HEADER, build_sql_router

DSN = "postgresql://127.0.0.1/dex_test"
QUERY = "SELECT 1 AS n"


async def _deny(request):  # noqa: ARG001
    raise HTTPException(status_code=401, detail="sign in required")


async def _accept(request):  # noqa: ARG001
    return None


def make_client(*, loopback: bool = False, authenticate=None, ran: list | None = None) -> TestClient:
    """A bare app with only the sql router; the pool's `run` records, never connects."""

    async def fake_run(self, sql, params, limit):  # noqa: ARG001
        if ran is not None:
            ran.append(sql)
        return {"rows": [{"n": 1}], "columns": ["n"], "rowcount": 1,
                "truncated": False, "elapsed_ms": 0.1}

    router = build_sql_router(DSN, authenticate=authenticate)
    router.state_pool.run = fake_run.__get__(router.state_pool)  # type: ignore[method-assign]
    app = FastAPI()
    app.include_router(router)
    # TestClient's default client is "testclient", which is not an address at
    # all; name one so the loopback check has something to judge.
    client_arg = ("127.0.0.1", 55555) if loopback else ("203.0.113.9", 55555)
    return TestClient(app, client=client_arg)


# ------------------------------------------------------------------ direct ----

def test_a_direct_request_from_off_machine_is_still_refused():
    client = make_client(loopback=False)
    response = client.get("/api/sql", params={"sql": QUERY})
    assert response.status_code == 403
    assert "loopback" in response.json()["error"]


def test_a_direct_loopback_request_needs_no_credentials():
    """The widget frame's path, unchanged: loopback in, no token, no marker."""
    ran: list = []
    client = make_client(loopback=True, authenticate=_deny, ran=ran)
    response = client.get("/api/sql", params={"sql": QUERY})
    assert response.status_code == 200
    assert response.json()["rows"] == [{"n": 1}]
    assert ran == [QUERY]  # and the access check was never consulted


# ----------------------------------------------------------------- proxied ----

def test_a_proxied_request_is_refused_when_no_auth_is_configured():
    """`build_sql_router` without `authenticate`: relayed means nobody vouches."""
    ran: list = []
    client = make_client(loopback=True, authenticate=None, ran=ran)
    response = client.get("/api/sql", params={"sql": QUERY},
                          headers={PROXY_HEADER: "1"})
    assert response.status_code == 403
    assert ran == []


def test_a_proxied_request_without_credentials_is_refused():
    ran: list = []
    client = make_client(loopback=True, authenticate=_deny, ran=ran)
    response = client.get("/api/sql", params={"sql": QUERY},
                          headers={PROXY_HEADER: "1"})
    assert response.status_code == 401
    assert response.json()["error"] == "sign in required"
    assert ran == []


def test_a_proxied_request_with_credentials_answers():
    """DEX_TOKEN (or a session) through the proxy: admitted, as on any route."""
    ran: list = []
    client = make_client(loopback=True, authenticate=_accept, ran=ran)
    response = client.get("/api/sql", params={"sql": QUERY},
                          headers={PROXY_HEADER: "1"})
    assert response.status_code == 200
    assert response.json()["rows"] == [{"n": 1}]
    assert ran == [QUERY]


def test_a_proxied_request_still_passes_the_statement_guard():
    ran: list = []
    client = make_client(loopback=True, authenticate=_accept, ran=ran)
    response = client.get("/api/sql", params={"sql": "DROP TABLE tasks"},
                          headers={PROXY_HEADER: "1"})
    assert response.status_code == 400
    assert ran == []


def test_the_marker_is_only_a_marker_its_value_is_not_checked():
    """Any value counts as stamped: a guess can only make the endpoint stricter."""
    ran: list = []
    client = make_client(loopback=True, authenticate=_deny, ran=ran)
    response = client.get("/api/sql", params={"sql": QUERY},
                          headers={PROXY_HEADER: "garbage"})
    assert response.status_code == 401
    assert ran == []


def test_the_answer_always_carries_the_cors_headers():
    """A refused proxied request is still readable by the sandboxed frame."""
    client = make_client(loopback=True, authenticate=_deny)
    response = client.get("/api/sql", params={"sql": QUERY},
                          headers={PROXY_HEADER: "1"})
    assert response.headers["access-control-allow-origin"] == "*"


# ------------------------------------------------------------- wired app ----

def test_the_wired_app_holds_proxied_requests_to_the_same_auth(
    config, dsn, monkeypatch, db
):
    """DEX-428 through `create_app`: the real access dependency and a real token.

    The pool never answers — `run` is replaced — but every request here has
    passed the guard that `api.py` wires up, which is the part under test.
    """
    from dex.api import create_app
    from dex.config import Config
    from dex.sql import ReadOnlyPool

    async def fake_run(self, sql, params, limit):  # noqa: ARG001
        return {"rows": [], "columns": [], "rowcount": 0,
                "truncated": False, "elapsed_ms": 0.0}

    monkeypatch.setattr(ReadOnlyPool, "run", fake_run)
    guarded = Config(**{**config.__dict__, "token": "secret"})
    with TestClient(create_app(guarded), client=("127.0.0.1", 55555)) as client:
        # Direct to loopback: the widget frame's path, still needs nothing.
        assert client.get("/api/sql", params={"sql": QUERY}).status_code == 200
        # Relayed by dex-web, nobody vouches for it: refused like every other
        # route — this is the request the issue describes.
        refused = client.get("/api/sql", params={"sql": QUERY},
                             headers={PROXY_HEADER: "1"})
        assert refused.status_code == 401
        # Relayed, but carrying the service credential: admitted.
        allowed = client.get("/api/sql", params={"sql": QUERY},
                             headers={PROXY_HEADER: "1", "x-dex-token": "secret"})
        assert allowed.status_code == 200
