"""Offline identity and browser-write contracts."""

import re
from collections import OrderedDict
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import pytest
from flask import Flask


EMAIL = "reader@example.test"
PASSWORD = "synthetic-password"


@pytest.fixture
def site(tmp_path, monkeypatch):
    dashboard = Path(__file__).resolve().parents[1] / "dashboard"
    monkeypatch.syspath_prepend(str(dashboard))
    monkeypatch.setenv("GDELT_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("GDELT_BOOTSTRAP_ADMIN_EMAIL", raising=False)
    monkeypatch.delenv("GDELT_COOKIE_SECURE", raising=False)

    import auth
    import models
    from routes import api_pills, auth as routes, social

    monkeypatch.setattr(models, "USERS_DB_PATH", tmp_path / "users.db")
    monkeypatch.setattr(auth, "SECRET_KEY_PATH", tmp_path / ".secret_key")
    monkeypatch.setattr(routes, "_login_failures", OrderedDict(), raising=False)
    models.init_user_db()
    app = Flask(__name__, template_folder=str(dashboard / "templates"))
    app.add_url_rule("/", endpoint="pages.index", view_func=lambda: "")
    for bp in (routes.bp, social.bp, api_pills.bp):
        app.register_blueprint(bp)
    auth.init_auth(app)
    return app, models, routes


def create_reader(models, *, admin=False):
    uid = models.create_user(EMAIL, "Reader", PASSWORD)
    models.approve_user(uid)
    if admin:
        with models.get_user_db() as db:
            db.execute("UPDATE users SET is_admin=1 WHERE id=?", (uid,))
    return uid


def login(client, password=PASSWORD, email=EMAIL):
    return client.post("/login", data={"email": email, "password": password})


def token(client):
    page = client.get("/account")
    assert page.status_code == 200
    match = re.search(r'name="csrf-token" content="([^"]+)"', page.text)
    assert match is not None, "signed-in account page must expose a CSRF token"
    return match[1]


@pytest.mark.parametrize("method,path", [
    ("POST", "/account"),
    ("POST", "/admin/users/42/approve"),
    ("POST", "/admin/users/42/reject"),
    ("POST", "/admin/social/synthetic/review"),
    ("POST", "/admin/social/mode"),
    ("POST", "/api/pills"),
    ("DELETE", "/api/pills/synthetic"),
    ("POST", "/logout"),
])
def test_mutations_require_csrf(site, monkeypatch, method, path):
    from routes import api_pills, social

    app, models, routes = site
    uid = create_reader(models, admin=True)
    client = app.test_client()
    assert login(client).location == "/"
    csrf = token(client)
    mutations = []

    def record(*args, **kwargs):
        mutations.append((args, kwargs))
        return True, "synthetic result"

    monkeypatch.setattr(routes, "approve_user", record)
    monkeypatch.setattr(routes, "reject_user", record)
    monkeypatch.setattr(social, "review_candidate", record)
    monkeypatch.setattr(social, "set_mode", record)
    monkeypatch.setattr(api_pills, "get_pill", lambda _: {"user_id": uid})
    monkeypatch.setattr(api_pills, "get_db", lambda: None)
    monkeypatch.setattr(api_pills, "delete_pill", record)
    for header in ({}, {"X-CSRF-Token": "invalid"}):
        kwargs = {"json": {"name": "Synthetic", "keywords": ["one", "two"]}} if path == "/api/pills" else {}
        if path == "/account":
            kwargs["data"] = {"action": "change_name", "display_name": "Updated reader"}
        response = client.open(path, method=method, headers=header, **kwargs)
        assert response.status_code == 403
        if path.startswith("/api/"):
            assert response.get_json() == {"error": "Invalid CSRF token"}
        assert not mutations
        assert models.get_user_by_id(uid)["display_name"] == "Reader"
        assert models.get_user_pills(uid) == []
        assert client.get("/account").status_code == 200

    if path == "/api/pills":
        response = client.post(path, headers={"X-CSRF-Token": csrf}, json=kwargs["json"])
        assert response.status_code == 201
        assert len(models.get_user_pills(uid)) == 1
    elif method == "DELETE":
        assert client.delete(path, headers={"X-CSRF-Token": csrf}).status_code == 200
        assert len(mutations) == 1
    elif path == "/logout":
        assert client.get(path).status_code == 405
        assert client.get("/account").status_code == 200
        assert client.post(path, data={"csrf_token": csrf}).status_code == 302
        assert client.get_cookie("remember_token") is None
        assert client.get("/account").status_code == 302
    else:
        form = {"csrf_token": csrf, "action": "change_name", "display_name": "Updated reader"}
        assert client.post(path, data=form).status_code == (200 if path == "/account" else 302)
        if path == "/account":
            assert models.get_user_by_id(uid)["display_name"] == "Updated reader"
        else:
            assert len(mutations) == 1


def test_login_budget_resets_on_success_and_expires(site, monkeypatch):
    app, models, routes = site
    create_reader(models)
    clock = [1000]
    monkeypatch.setattr(routes, "monotonic", lambda: clock[0], raising=False)
    client = app.test_client()
    for _ in range(9):
        assert login(client, "incorrect").status_code == 200
    assert login(client).location == "/"
    for _ in range(10):
        reply = login(client, "incorrect", " READER@example.test ")
        assert reply.status_code == 200
    limited = login(client)
    assert limited.status_code == 429
    assert limited.text == reply.text
    clock[0] += 900
    assert login(client).location == "/"


def test_login_store_is_bounded(site, monkeypatch):
    app, _, routes = site
    monkeypatch.setattr(routes, "_LOGIN_CAPACITY", 3, raising=False)
    client = app.test_client()
    for i in range(5):
        assert login(client, email=f"reader-{i}@example.test").status_code == 200
    assert len(routes._login_failures) == 3


def test_registration_responses_match_and_do_not_change_existing_account(site):
    app, models, _ = site
    uid = create_reader(models)
    original = models.get_user_by_id(uid)
    client = app.test_client()
    replies = [
        client.post("/register", data={"email": email, "display_name": "New", "password": PASSWORD})
        for email in (EMAIL, "new@example.test")
    ]
    assert [(r.status_code, r.location, r.data) for r in replies] == [
        (302, "/pending", replies[1].data),
    ] * 2
    assert models.get_user_by_id(uid) == original


def test_password_rotation_keeps_current_session_and_retires_previous_sessions(site):
    app, models, _ = site
    create_reader(models)
    changing = app.test_client()
    assert login(changing).location == "/"
    previous_session = app.test_client()
    previous_remember = app.test_client()
    for client, name in [(previous_session, "session"), (previous_remember, "remember_token")]:
        client.set_cookie(name, changing.get_cookie(name).value)
        assert client.get("/portal").status_code == 200
        if name == "remember_token":
            client.delete_cookie("session")

    assert changing.post("/account", data={
        "csrf_token": token(changing),
        "action": "change_password",
        "current_password": PASSWORD,
        "new_password": "new-synthetic-password",
    }).status_code == 200
    assert changing.get("/portal").status_code == 200
    for client in (previous_session, previous_remember):
        response = client.get("/portal")
        assert response.status_code == 302 and response.location.startswith("/login")
    assert login(app.test_client(), "new-synthetic-password").location == "/"
    assert login(app.test_client()).status_code == 200


@pytest.mark.parametrize("dev_override", [False, True])
def test_cookie_attributes(site, monkeypatch, dev_override):
    import auth

    _, models, routes = site
    if dev_override:
        monkeypatch.setenv("GDELT_COOKIE_SECURE", "0")
    app = Flask(__name__)
    app.add_url_rule("/", endpoint="pages.index", view_func=lambda: "")
    app.register_blueprint(routes.bp)
    auth.init_auth(app)
    create_reader(models)
    cookies = login(app.test_client()).headers.getlist("Set-Cookie")
    assert {c.split("=", 1)[0] for c in cookies} == {"session", "remember_token"}
    for cookie in cookies:
        assert "HttpOnly" in cookie and "SameSite=Lax" in cookie
        assert ("; Secure" in cookie) is not dev_override
    remember = next(c for c in cookies if c.startswith("remember_token="))
    expiry = parsedate_to_datetime(re.search(r"Expires=([^;]+)", remember)[1])
    assert abs(expiry - datetime.now(timezone.utc) - timedelta(days=30)) < timedelta(seconds=5)


@pytest.mark.parametrize("configured,nonempty,admin", [
    (None, False, 0),
    ("READER@example.test", False, 1),
    ("other@example.test", False, 0),
    ("READER@example.test", True, 0),
])
def test_registration_requires_explicit_empty_database_bootstrap(site, monkeypatch, configured, nonempty, admin):
    app, models, _ = site
    if configured:
        monkeypatch.setenv("GDELT_BOOTSTRAP_ADMIN_EMAIL", configured)
    if nonempty:
        models.create_user("prior@example.test", "Prior", PASSWORD)
    reply = app.test_client().post("/register", data={
        "email": EMAIL, "display_name": "Reader", "password": PASSWORD,
    })
    assert reply.status_code == 302
    assert reply.location == ("/" if admin else "/pending")
    row = models.authenticate(EMAIL, PASSWORD)
    assert (row["is_approved"], row["is_admin"]) == (admin, admin)
