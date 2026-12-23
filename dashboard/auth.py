"""Flask-Login integration for the GDELT dashboard."""

import os
import secrets
from datetime import timedelta
from functools import wraps
from pathlib import Path

from flask import Flask, abort, jsonify, request, session
from flask_login import LoginManager, UserMixin, login_user

from models import get_user_by_id, USERS_DB_PATH

SECRET_KEY_PATH = Path(__file__).resolve().parent.parent / "data" / ".secret_key"


class User(UserMixin):
    def __init__(self, user_dict):
        self._data = user_dict

    def get_id(self):
        return f"{self.id}:{self._data['auth_version']}"

    @property
    def id(self):
        return self._data["id"]

    @property
    def email(self):
        return self._data["email"]

    @property
    def display_name(self):
        return self._data["display_name"]

    @property
    def is_approved(self):
        return bool(self._data["is_approved"])

    @property
    def is_admin(self):
        return bool(self._data["is_admin"])


def _load_or_create_secret_key() -> str:
    if SECRET_KEY_PATH.exists():
        return SECRET_KEY_PATH.read_text().strip()
    key = os.urandom(32).hex()
    SECRET_KEY_PATH.parent.mkdir(parents=True, exist_ok=True)
    SECRET_KEY_PATH.write_text(key)
    return key


def csrf_token():
    if "csrf_token" not in session:
        session["csrf_token"] = secrets.token_urlsafe(32)
    return session["csrf_token"]


def csrf_required(view):
    @wraps(view)
    def protected(*args, **kwargs):
        expected = session.get("csrf_token")
        supplied = request.headers.get("X-CSRF-Token") or request.form.get("csrf_token", "")
        if not expected or not secrets.compare_digest(expected.encode(), supplied.encode()):
            if request.path.startswith("/api/"):
                return jsonify({"error": "Invalid CSRF token"}), 403
            abort(403)
        return view(*args, **kwargs)

    return protected


def start_session(data):
    session.pop("csrf_token", None)
    login_user(User(data), remember=True)


def init_auth(app: Flask):
    app.secret_key = _load_or_create_secret_key()
    secure = os.environ.get("GDELT_COOKIE_SECURE") != "0"
    app.config.update(
        SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE="Lax", SESSION_COOKIE_SECURE=secure,
        REMEMBER_COOKIE_HTTPONLY=True, REMEMBER_COOKIE_SAMESITE="Lax", REMEMBER_COOKIE_SECURE=secure,
        REMEMBER_COOKIE_DURATION=timedelta(days=30),
    )
    app.context_processor(lambda: {"csrf_token": csrf_token})

    login_manager = LoginManager()
    login_manager.login_view = "auth.login"
    login_manager.init_app(app)

    @login_manager.user_loader
    def load_user(identity):
        try:
            user_id, version = (int(part) for part in identity.split(":"))
            if not 1 <= user_id <= 2**63 - 1:
                return None
        except ValueError:
            return None
        data = get_user_by_id(user_id)
        if data and data["is_approved"] and data["auth_version"] == version:
            return User(data)
        return None
