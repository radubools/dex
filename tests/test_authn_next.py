"""The `next` parameter of the Google sign-in start route.

A crafted link like `/api/auth/google?next=/\\evil.com` runs the real OAuth
flow and then bounces the victim -- freshly signed in, with a real session
cookie -- to an attacker's origin: an open redirect after authentication
(CWE-601), useful for phishing that arrives dressed as a trusted flow. The
guard must therefore accept only a root-relative path, including once a
browser would have normalised the value (backslashes count as slashes, tabs
and newlines vanish -- WHATWG URL spec).
"""

from __future__ import annotations

import dataclasses
import urllib.parse

import pytest
from fastapi.testclient import TestClient

from dex.api import create_app
from dex.authn import _safe_destination


# The cases the prefix check alone let through, per the WHATWG URL spec.
BAD = [
    "/\\evil.com",           # backslash reads as a slash -> https://evil.com
    "/\\\\evil.com",         # same, doubled
    "//evil.com",            # the obvious protocol-relative one
    "\\/evil.com",           # backslash first -> normalises to //evil.com
    "/\t/evil.com",          # the tab is stripped by browsers -> //evil.com
    "/\n/evil.com",          # same with a newline
    "https://evil.com",      # absolute
    "//evil.com/path",
    "/\\evil.com/path?q=1#f",
]


@pytest.mark.parametrize("value", BAD)
def test_an_attacker_destination_is_replaced_by_root(value):
    assert _safe_destination(value) == "/"


@pytest.mark.parametrize(
    "value",
    [
        "/",
        "/tasks",
        "/projects/algorithms",
        "/a/b?q=1#frag",
    ],
)
def test_a_plain_root_relative_path_is_kept(value):
    assert _safe_destination(value) == value


@pytest.fixture
def google_app(config, db, monkeypatch):
    """The API with Google sign-in configured, so the start route answers."""
    enabled = dataclasses.replace(
        config, google_client_id="client-id", google_client_secret="client-secret"
    )
    monkeypatch.setattr(
        "dex.queue.TaskRunner",
        __import__("tests.conftest", fromlist=["InstantRunner"]).InstantRunner,
    )
    # follow_redirects off: the start route answers 302 to Google, which the
    # test must not actually visit.
    with TestClient(create_app(enabled), follow_redirects=False) as client:
        yield client, enabled


async def test_the_route_stores_a_sanitised_destination(google_app, db):
    """The guard's verdict reaches the database the callback redirects from."""
    client, _enabled = google_app

    async def destination_for(value: str) -> str:
        response = client.get("/api/auth/google", params={"next": value})
        assert response.status_code == 302
        query = urllib.parse.parse_qs(urllib.parse.urlsplit(response.headers["location"]).query)
        row = await db.pool.fetchrow(
            "SELECT redirect_to FROM oauth_states WHERE state = $1", query["state"][0]
        )
        assert row is not None, "begin_oauth did not record the state"
        return row["redirect_to"]

    assert await destination_for("/\\evil.com") == "/"
    assert await destination_for("/\t/evil.com") == "/"
    assert await destination_for("//evil.com") == "/"
    assert await destination_for("https://evil.com") == "/"
    assert await destination_for("/tasks/42") == "/tasks/42"
