"""Auth + admin routes: login, register, account, portal, admin user mgmt."""

from collections import OrderedDict, deque
from threading import Lock
from time import monotonic

from flask import (
    Blueprint, render_template, request, jsonify,
    redirect, url_for, flash,
)
from flask_login import logout_user, login_required, current_user
from werkzeug.security import check_password_hash, generate_password_hash

from models import (
    authenticate, get_user_db, register_user,
    get_user_pills, list_users, approve_user, reject_user,
)
from auth import csrf_required, start_session

bp = Blueprint("auth", __name__)

_LOGIN_WINDOW = 15 * 60
_LOGIN_LIMIT = 10
_LOGIN_CAPACITY = 10_000
_login_failures = OrderedDict()
_login_lock = Lock()
_login_buckets = tuple(Lock() for _ in range(64))


def _authenticate_login(email, password):
    with _login_buckets[hash(email) % len(_login_buckets)]:
        now = monotonic()
        with _login_lock:
            while _login_failures:
                oldest_email = next(iter(_login_failures))
                if _login_failures[oldest_email][-1] > now - _LOGIN_WINDOW:
                    break
                del _login_failures[oldest_email]
            failures = _login_failures.get(email)
            if failures:
                while failures and failures[0] <= now - _LOGIN_WINDOW:
                    failures.popleft()
                if not failures:
                    del _login_failures[email]
                elif len(failures) >= _LOGIN_LIMIT:
                    return None, 429

        user_data = authenticate(email, password)
        with _login_lock:
            if user_data:
                _login_failures.pop(email, None)
            else:
                failures = _login_failures.setdefault(email, deque(maxlen=_LOGIN_LIMIT))
                failures.append(monotonic())
                _login_failures.move_to_end(email)
                if len(_login_failures) > _LOGIN_CAPACITY:
                    _login_failures.popitem(last=False)
        return user_data, 200


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        password = request.form.get("password", "")
        user_data, status = _authenticate_login(email, password)
        if not user_data:
            flash("Invalid email or password.", "error")
            return render_template("login.html"), status
        if not user_data["is_approved"]:
            return redirect(url_for("auth.pending"))
        start_session(user_data)
        return redirect(url_for("pages.index"))
    return render_template("login.html")


@bp.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        email = request.form.get("email", "").strip()
        display_name = request.form.get("display_name", "").strip()
        password = request.form.get("password", "")
        if not email or not display_name or len(password) < 8:
            flash("All fields required. Password must be at least 8 characters.", "error")
            return render_template("register.html")
        user_data = register_user(email, display_name, password)
        if user_data and user_data["is_approved"]:
            start_session(user_data)
            return redirect(url_for("pages.index"))
        return redirect(url_for("auth.pending"))
    return render_template("register.html")


@bp.route("/pending")
def pending():
    return render_template("pending.html")


@bp.post("/logout")
@login_required
@csrf_required
def logout():
    logout_user()
    return redirect(url_for("pages.index"))


@bp.route("/account", methods=["GET", "POST"])
@login_required
def account():
    if request.method == "POST":
        return update_account()
    return render_template("account.html")


@csrf_required
def update_account():
    action = request.form.get("action")
    if action == "change_password":
        current = request.form.get("current_password", "")
        new_pw = request.form.get("new_password", "")
        if len(new_pw) < 8:
            flash("New password must be at least 8 characters.", "error")
        else:
            db = get_user_db()
            updated = None
            try:
                row = db.execute("SELECT * FROM users WHERE id=?", (current_user.id,)).fetchone()
                if row and check_password_hash(row["password_hash"], current):
                    updated = db.execute(
                        "UPDATE users SET password_hash=?, auth_version=auth_version+1 "
                        "WHERE id=? AND auth_version=? RETURNING *",
                        (generate_password_hash(new_pw), current_user.id, row["auth_version"]),
                    ).fetchone()
                    db.commit()
                    if updated:
                        start_session(dict(updated))
                        flash("Password updated.", "success")
            finally:
                db.close()
            if not updated:
                flash("Current password is incorrect.", "error")
    elif action == "change_name":
        new_name = request.form.get("display_name", "").strip()
        if new_name:
            db = get_user_db()
            db.execute("UPDATE users SET display_name=? WHERE id=?", (new_name, current_user.id))
            db.commit()
            db.close()
            flash("Display name updated.", "success")
    return render_template("account.html")


@bp.route("/portal")
@login_required
def portal():
    pills = get_user_pills(current_user.id)
    return render_template("portal.html", pills=pills, is_admin=current_user.is_admin)


# ---------------------------------------------------------------------------
# Admin routes
# ---------------------------------------------------------------------------

@bp.route("/admin/users")
@login_required
def admin_users():
    if not current_user.is_admin:
        return redirect(url_for("pages.index"))
    users = list_users()
    return render_template("admin.html", users=users)


@bp.route("/admin/users/<int:user_id>/approve", methods=["POST"])
@login_required
@csrf_required
def admin_approve(user_id):
    if not current_user.is_admin:
        return jsonify({"error": "forbidden"}), 403
    approve_user(user_id)
    return redirect(url_for("auth.admin_users"))


@bp.route("/admin/users/<int:user_id>/reject", methods=["POST"])
@login_required
@csrf_required
def admin_reject(user_id):
    if not current_user.is_admin:
        return jsonify({"error": "forbidden"}), 403
    reject_user(user_id)
    return redirect(url_for("auth.admin_users"))
