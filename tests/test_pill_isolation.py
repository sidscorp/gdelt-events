"""Offline contracts for the custom-pill feed and creation endpoints."""

from pathlib import Path

import pytest
from flask import Flask, g, jsonify, request


@pytest.fixture
def pill_app(tmp_path, monkeypatch):
    root = Path(__file__).resolve().parents[1]
    monkeypatch.syspath_prepend(str(root / "dashboard"))
    monkeypatch.syspath_prepend(str(root / "pipeline"))
    monkeypatch.setenv("GDELT_DATA_DIR", str(tmp_path))

    import articles
    import auth
    import models
    from routes import api_feed, api_pills
    from routes.auth import bp as auth_bp

    monkeypatch.setattr(models, "USERS_DB_PATH", tmp_path / "users.db")
    monkeypatch.setattr(auth, "SECRET_KEY_PATH", tmp_path / ".secret_key")
    monkeypatch.setattr(api_feed, "_feed_cache", {})

    models.init_user_db()
    owners = []
    for name in ("Alice", "Bob"):
        email = f"{name.lower()}@example.test"
        uid = models.create_user(email, name, "synthetic-password")
        models.approve_user(uid)
        pill_id = models.create_pill(uid, "Shared label", ["one", "two"])
        owners.append((email, pill_id))

    app = Flask(__name__)
    app.config["TESTING"] = False
    app.add_url_rule("/", endpoint="pages.index", view_func=lambda: "")

    @app.before_request
    def init_request_phases():
        g._req_phases = {}

    auth.init_auth(app)
    for bp in (auth_bp, api_feed.bp, api_pills.bp):
        app.register_blueprint(bp)

    class EmptyConnection:
        def close(self):
            pass

    calls = []

    def feed(_con):
        view = articles._resolve_view(request)
        calls.append(view)
        return jsonify({"view": view["id"] if view else None, "generation": len(calls)})

    monkeypatch.setattr(api_feed, "get_db", EmptyConnection)
    monkeypatch.setattr(api_feed, "_arm_statement_timeout", lambda _con: lambda: None)
    monkeypatch.setattr(api_feed, "_api_articles_inner", feed)
    return app, owners, calls


def _login(app, email):
    from secrets import token_urlsafe

    client = app.test_client()
    response = client.post("/login", data={"email": email, "password": "synthetic-password"})
    assert response.status_code == 302
    assert response.location == "/"
    with client.session_transaction() as stored:
        client.environ_base["HTTP_X_CSRF_TOKEN"] = stored["csrf_token"] = token_urlsafe(32)
    return client


def test_custom_feed_is_resolved_for_each_access_context(pill_app):
    app, ((alice_email, alice_pill), (bob_email, _)), _calls = pill_app
    alice = _login(app, alice_email)
    bob = _login(app, bob_email)
    view = f"custom-{alice_pill}"
    url = f"/api/articles?view={view}"
    assert alice.get(url).get_json()["view"] == view
    assert app.test_client().get(url).get_json()["view"] is None
    assert bob.get(url).get_json()["view"] is None


def test_same_named_pills_have_distinct_feed_results(pill_app):
    app, owners, _calls = pill_app
    assert owners[0][1] != owners[1][1]
    for email, pill_id in owners:
        client = _login(app, email)
        view = f"custom-{pill_id}"
        assert client.get(f"/api/articles?view={view}").get_json()["view"] == view


def test_curated_feed_cache_hit_and_warm_refresh(pill_app):
    from views import VIEWS

    app, _, calls = pill_app
    view = VIEWS[0]["id"]
    client = app.test_client()
    url = f"/api/articles?view={view}"
    initial = client.get(url).get_json()
    assert initial["view"] == view
    assert client.get(url).get_json() == initial
    assert len(calls) == 1
    refreshed = client.get(url + "&warm=1").get_json()
    assert refreshed != initial
    assert client.get(url).get_json() == refreshed
    assert len(calls) == 2


@pytest.mark.parametrize("payload", [
    [1, 2],
    "str",
    {"name": ["a"]},
    {"name": "Example", "pill_type": "semantic", "description": 123},
    {"name": "Example", "pill_type": ["keyword"], "keywords": ["one", "two"]},
    {"name": "Example", "keywords": ["one", "two"], "scan_description": []},
])
def test_pill_creation_rejects_invalid_types(pill_app, payload):
    app, owners, _ = pill_app
    client = _login(app, owners[0][0])
    response = client.post("/api/pills", json=payload)
    assert response.status_code == 400
    assert response.get_json()["error"]


def test_pill_creation_hides_embedding_failure(pill_app, monkeypatch):
    import embedder

    def unavailable(_description):
        raise RuntimeError("synthetic internal diagnostic")

    monkeypatch.setattr(embedder, "embed_query", unavailable)
    app, owners, _ = pill_app
    client = _login(app, owners[0][0])
    response = client.post("/api/pills", json={
        "name": "Example", "pill_type": "semantic", "description": "Synthetic description",
    })
    assert response.status_code == 503
    assert response.get_json() == {"error": "Embedding service unavailable"}
