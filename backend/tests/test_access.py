"""Role and permission checks. Fixture passwords are not real accounts."""

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, select, text
from sqlalchemy.orm import Session

from app.auth.service import create_initial_owner
from app.auth.tokens import token_hash
from app.core.config import get_settings
from app.db.session import reset_engine
from app.main import app
from app.models.access import AccessAuditEvent, AccountInvitation
from app.models.admin import AdminUser
from app.models.auth import AdminSession
from app.notifications.transport import CAPTURED, clear_captured

client = TestClient(app)
EMAIL = "fixture-owner@example.com"
PASSWORD = "fixture-password-1"
WORKER_EMAIL = "fixture-worker@example.com"
OWNER_EMAIL = "fixture-second-owner@example.com"
WORKER_PASSWORD = "worker-password-1"


def _use_database(monkeypatch, database_url: str) -> None:
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("EMAIL_TRANSPORT", "capture")
    monkeypatch.setenv("PUBLIC_SITE_URL", "http://127.0.0.1:8765")
    get_settings.cache_clear()
    reset_engine()
    clear_captured()
    engine = create_engine(database_url)
    with engine.begin() as connection:
        connection.execute(text("DELETE FROM auth_login_attempts"))
        connection.execute(text("DELETE FROM admin_sessions"))
        connection.execute(text("DELETE FROM account_invitations"))
        connection.execute(text("DELETE FROM user_permissions"))
        connection.execute(text("DELETE FROM access_audit_events"))
        connection.execute(text("DELETE FROM admin_users"))
    engine.dispose()
    client.cookies.clear()


def _owner(database_url: str) -> None:
    engine = create_engine(database_url)
    with Session(engine, expire_on_commit=False) as session:
        create_initial_owner(session, EMAIL, PASSWORD)
    engine.dispose()


def _cookie(name: str) -> str:
    matches = [cookie.value for cookie in client.cookies.jar if cookie.name == name]
    return matches[-1] if matches else ""


def _replace_cookie(name: str, value: str) -> None:
    jar = client.cookies.jar
    for cookie in list(jar):
        if cookie.name == name:
            jar.clear(cookie.domain, cookie.path, cookie.name)
    if value:
        client.cookies.set(name, value)


def _set_cookie(response, name: str) -> str:
    matches = [value for value in response.headers.get_list("set-cookie") if value.startswith(name + "=")]
    assert matches
    return matches[0].split("=", 1)[1].split(";", 1)[0]


def _csrf() -> str:
    response = client.get("/api/v1/auth/csrf")
    assert response.status_code == 200
    token = response.json()["csrf_token"] or _cookie("autonovent_csrf")
    assert token
    _replace_cookie("autonovent_csrf", token)
    return token


def _login(email: str = EMAIL, password: str = PASSWORD):
    response = client.post(
        "/api/v1/auth/login",
        json={"email": email, "password": password},
        headers={"X-CSRF-Token": _csrf()},
    )
    if response.status_code == 200:
        _replace_cookie("autonovent_session", _set_cookie(response, "autonovent_session"))
        _replace_cookie("autonovent_csrf", _set_cookie(response, "autonovent_csrf"))
    return response


def _invite_token(email: str) -> str:
    for message in reversed(CAPTURED):
        if message.recipient != email:
            continue
        for line in message.text_body.splitlines():
            if "#" in line and line.startswith("http"):
                return line.split("#", 1)[1].strip()
    raise AssertionError("invitation email did not include a link")


def _accept(token: str, password: str = WORKER_PASSWORD) -> None:
    response = client.post(
        "/api/v1/auth/invitations/accept",
        json={"token": token, "password": password},
        headers={"X-CSRF-Token": _csrf()},
    )
    assert response.status_code == 204


def _create_user(role: str, email: str, permissions: list[str]) -> dict:
    response = client.post(
        "/api/v1/admin/users",
        json={
            "first_name": "Fixture",
            "last_name": role.title(),
            "email": email,
            "role": role,
            "permissions": permissions,
        },
        headers={"X-CSRF-Token": _csrf()},
    )
    assert response.status_code == 201, response.text
    assert "http" not in response.text
    return response.json()


def test_primary_owner_keeps_full_access_and_manages_accounts(monkeypatch, isolated_database_url: str) -> None:
    _use_database(monkeypatch, isolated_database_url)
    _owner(isolated_database_url)
    assert _login().status_code == 200
    profile = client.get("/api/v1/auth/me").json()
    assert profile["role"] == "primary_owner"
    assert "products.delete" in profile["permissions"]
    assert "users.create_owner" in profile["permissions"]
    assert "users.assign_permissions" in profile["permissions"]
    assert client.get("/api/v1/admin/products").status_code == 200
    assert client.get("/api/v1/orders").status_code == 200

    worker = _create_user("worker", WORKER_EMAIL, ["orders.view", "orders.update_status"])
    owner = _create_user("owner", OWNER_EMAIL, ["products.view", "orders.view"])
    assert worker["status"] == "pending"
    assert owner["role"] == "owner"
    assert worker["invitation_email_sent"] is True

    primary_id = next(row["id"] for row in client.get("/api/v1/admin/users").json() if row["role"] == "primary_owner")
    denied = client.post(f"/api/v1/admin/users/{primary_id}/disable", headers={"X-CSRF-Token": _csrf()})
    assert denied.status_code == 403
    role_change = client.patch(
        f"/api/v1/admin/users/{primary_id}",
        json={"first_name": "Owner", "last_name": "Account", "email": EMAIL, "role": "worker"},
        headers={"X-CSRF-Token": _csrf()},
    )
    assert role_change.status_code == 403

    token = _invite_token(WORKER_EMAIL)
    client.cookies.clear()
    _accept(token)
    reused = client.post(
        "/api/v1/auth/invitations/accept",
        json={"token": token, "password": WORKER_PASSWORD},
        headers={"X-CSRF-Token": _csrf()},
    )
    assert reused.status_code == 400

    logged_in = _login(WORKER_EMAIL, WORKER_PASSWORD)
    assert logged_in.status_code == 200
    assert client.get("/api/v1/orders").status_code == 200
    assert client.get("/api/v1/admin/products").status_code == 403
    assert client.patch(
        "/api/v1/admin/products/00000000-0000-0000-0000-000000000001",
        json={"price_rands": "10.00"},
        headers={"X-CSRF-Token": _csrf()},
    ).status_code == 403
    assert client.get("/api/v1/admin/users").status_code == 403
    assert "settings.view" not in client.get("/api/v1/auth/me").json()["permissions"]
    own_id = client.get("/api/v1/auth/me").json()["email"]
    assert own_id == WORKER_EMAIL
    worker_id = worker["id"]
    assert client.put(
        f"/api/v1/admin/users/{worker_id}/permissions",
        json={"permissions": ["products.view", "products.edit"]},
        headers={"X-CSRF-Token": _csrf()},
    ).status_code == 403

    client.cookies.clear()
    assert _login().status_code == 200
    changed = client.put(
        f"/api/v1/admin/users/{worker_id}/permissions",
        json={"permissions": ["orders.view"]},
        headers={"X-CSRF-Token": _csrf()},
    )
    assert changed.status_code == 200
    assert "orders.update_status" not in changed.json()["permissions"]
    client.cookies.clear()
    assert _login(WORKER_EMAIL, WORKER_PASSWORD).status_code == 200
    assert client.patch(
        "/api/v1/orders/00000000-0000-0000-0000-000000000001/fulfilment",
        json={"status": "processing"},
        headers={"X-CSRF-Token": _csrf()},
    ).status_code == 403

    client.cookies.clear()
    assert _login().status_code == 200
    assert client.post(f"/api/v1/admin/users/{worker_id}/disable", headers={"X-CSRF-Token": _csrf()}).status_code == 200
    client.cookies.clear()
    assert _login(WORKER_EMAIL, WORKER_PASSWORD).status_code == 401
    client.cookies.clear()
    assert _login().status_code == 200
    assert client.post(f"/api/v1/admin/users/{worker_id}/reactivate", headers={"X-CSRF-Token": _csrf()}).status_code == 200

    engine = create_engine(isolated_database_url)
    with Session(engine) as session:
        actions = set(session.scalars(select(AccessAuditEvent.action)))
        assert {"user_created", "user_invited", "invitation_accepted", "permissions_changed", "user_disabled", "user_reactivated", "login"} <= actions
    engine.dispose()
    expired_user = _create_user("worker", "fixture-expired@example.com", ["orders.view"])
    expired_token = _invite_token("fixture-expired@example.com")
    engine = create_engine(isolated_database_url)
    with Session(engine) as session:
        invitation = session.scalar(select(AccountInvitation).where(AccountInvitation.token_hash == token_hash(expired_token)))
        assert invitation is not None
        invitation.expires_at = datetime.now(timezone.utc) - timedelta(minutes=1)
        session.commit()
    engine.dispose()
    client.cookies.clear()
    expired = client.post(
        "/api/v1/auth/invitations/accept",
        json={"token": expired_token, "password": WORKER_PASSWORD},
        headers={"X-CSRF-Token": _csrf()},
    )
    assert expired.status_code == 400
    assert expired_user["status"] == "pending"
    assert client.get("/api/v1/admin/users").status_code == 401


def test_disabled_session_is_revoked(monkeypatch, isolated_database_url: str) -> None:
    _use_database(monkeypatch, isolated_database_url)
    _owner(isolated_database_url)
    assert _login().status_code == 200
    worker = _create_user("worker", WORKER_EMAIL, ["orders.view"])
    token = _invite_token(WORKER_EMAIL)
    client.cookies.clear()
    _accept(token)
    assert _login(WORKER_EMAIL, WORKER_PASSWORD).status_code == 200
    session_cookie = _cookie("autonovent_session")
    client.cookies.clear()
    assert _login().status_code == 200
    assert client.post(f"/api/v1/admin/users/{worker['id']}/disable", headers={"X-CSRF-Token": _csrf()}).status_code == 200
    client.cookies.clear()
    _replace_cookie("autonovent_session", session_cookie)
    assert client.get("/api/v1/orders").status_code == 401
    engine = create_engine(isolated_database_url)
    with Session(engine) as session:
        rows = session.scalars(select(AdminSession).join(AdminUser, AdminSession.admin_user_id == AdminUser.id).where(AdminUser.email == WORKER_EMAIL)).all()
        assert rows
        assert all(row.revoked_at is not None for row in rows)
    engine.dispose()


def test_existing_owner_login_still_works(monkeypatch, isolated_database_url: str) -> None:
    _use_database(monkeypatch, isolated_database_url)
    _owner(isolated_database_url)
    response = _login()
    assert response.status_code == 200
    assert response.json()["email"] == EMAIL
    assert client.get("/api/v1/admin/products").status_code == 200
