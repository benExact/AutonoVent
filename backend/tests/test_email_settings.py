"""Email configuration stays behind the existing owner permissions. The API key is never returned."""

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app.auth.service import create_initial_owner
from app.core.config import get_settings
from app.db.session import reset_engine
from app.main import app
from app.notifications.transport import CAPTURED, clear_captured

client = TestClient(app)
EMAIL = "fixture-owner@example.com"
PASSWORD = "fixture-password-1"
WORKER_EMAIL = "fixture-worker@example.com"


def _use_database(monkeypatch, database_url: str) -> None:
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("APP_ENV", "development")
    monkeypatch.setenv("EMAIL_TRANSPORT", "capture")
    monkeypatch.setenv("RESEND_API_KEY", "re_fixture_secret_value")
    monkeypatch.setenv("EMAIL_FROM", "Omniprod <orders@example.com>")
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


def _csrf() -> str:
    response = client.get("/api/v1/auth/csrf")
    token = response.json()["csrf_token"]
    assert token
    return token


def _login() -> str:
    token = _csrf()
    response = client.post(
        "/api/v1/auth/login",
        json={"email": EMAIL, "password": PASSWORD},
        headers={"X-CSRF-Token": token},
    )
    assert response.status_code == 200
    return client.cookies.get("autonovent_csrf") or token


def test_primary_owner_can_save_settings_without_seeing_the_api_key(monkeypatch, isolated_database_url: str) -> None:
    _use_database(monkeypatch, isolated_database_url)
    _owner(isolated_database_url)
    token = _login()
    hidden = client.get("/api/v1/admin/email/provider")
    assert hidden.status_code == 200
    encoded = hidden.text
    assert "re_fixture_secret_value" not in encoded
    assert hidden.json()["api_key_configured"] is True
    assert hidden.json()["api_key_hint"].endswith("alue")
    saved = client.put(
        "/api/v1/admin/email/settings",
        json={"from_name": "Omniprod", "from_email": "desk@example.com", "reply_to": "", "support_email": "help@example.com"},
        headers={"X-CSRF-Token": token},
    )
    assert saved.status_code == 200
    assert saved.json()["from_email"] == "desk@example.com"
    assert "re_fixture_secret_value" not in saved.text
    rejected = client.put(
        "/api/v1/admin/email/settings",
        json={"from_name": "Omniprod", "from_email": "not-an-email", "reply_to": "", "support_email": ""},
        headers={"X-CSRF-Token": token},
    )
    assert rejected.status_code == 422


def test_resend_rejects_a_sender_on_a_different_domain(monkeypatch, isolated_database_url: str) -> None:
    _use_database(monkeypatch, isolated_database_url)
    monkeypatch.setenv("EMAIL_TRANSPORT", "resend")
    get_settings.cache_clear()
    _owner(isolated_database_url)
    token = _login()
    rejected = client.put(
        "/api/v1/admin/email/settings",
        json={"from_name": "Omniprod", "from_email": "orders@other.test", "reply_to": "", "support_email": ""},
        headers={"X-CSRF-Token": token},
    )
    assert rejected.status_code == 422
    assert "domain" in rejected.json()["detail"].lower()


def _invite_token(email: str) -> str:
    for message in reversed(CAPTURED):
        if message.recipient != email:
            continue
        for line in message.text_body.splitlines():
            if "#" in line and line.startswith("http"):
                return line.split("#", 1)[1].strip()
    raise AssertionError("invitation email did not include a link")


def test_worker_cannot_view_or_test_email_settings(monkeypatch, isolated_database_url: str) -> None:
    _use_database(monkeypatch, isolated_database_url)
    _owner(isolated_database_url)
    token = _login()
    created = client.post(
        "/api/v1/admin/users",
        json={
            "first_name": "Fixture",
            "last_name": "Worker",
            "email": WORKER_EMAIL,
            "role": "worker",
            "permissions": ["orders.view"],
        },
        headers={"X-CSRF-Token": token},
    )
    assert created.status_code == 201
    assert "email_notifications.view" not in created.json()["permissions"]
    assert "settings.view" not in created.json()["permissions"]
    invite = _invite_token(WORKER_EMAIL)
    client.cookies.clear()
    accepted = client.post(
        "/api/v1/auth/invitations/accept",
        json={"token": invite, "password": "worker-password-1"},
        headers={"X-CSRF-Token": _csrf()},
    )
    assert accepted.status_code == 204
    logged = client.post(
        "/api/v1/auth/login",
        json={"email": WORKER_EMAIL, "password": "worker-password-1"},
        headers={"X-CSRF-Token": _csrf()},
    )
    assert logged.status_code == 200
    denied = client.get("/api/v1/admin/email/templates")
    assert denied.status_code == 403
    blocked = client.post("/api/v1/admin/email/templates/packed/preview")
    assert blocked.status_code == 403


def test_preview_does_not_send_and_a_test_email_does_not_change_an_order(monkeypatch, isolated_database_url: str) -> None:
    _use_database(monkeypatch, isolated_database_url)
    _owner(isolated_database_url)
    token = _login()
    before = len(CAPTURED)
    preview = client.post("/api/v1/admin/email/templates/packed/preview")
    assert preview.status_code == 200
    assert "packed" in preview.json()["subject"].lower()
    assert len(CAPTURED) == before
    sent = client.post(
        "/api/v1/admin/email/templates/packed/test",
        json={"recipient": "preview@example.com"},
        headers={"X-CSRF-Token": token},
    )
    assert sent.status_code == 200
    assert CAPTURED[-1].recipient == "preview@example.com"
    engine = create_engine(isolated_database_url)
    with engine.connect() as connection:
        count = connection.execute(text("SELECT count(*) FROM email_notifications")).scalar()
    engine.dispose()
    assert count == 0


def test_template_edit_is_forbidden_without_permission(monkeypatch, isolated_database_url: str) -> None:
    _use_database(monkeypatch, isolated_database_url)
    _owner(isolated_database_url)
    token = _login()
    created = client.post(
        "/api/v1/admin/users",
        json={
            "first_name": "View",
            "last_name": "Only",
            "email": "fixture-view@example.com",
            "role": "worker",
            "permissions": ["email_notifications.view"],
        },
        headers={"X-CSRF-Token": token},
    )
    assert created.status_code == 201
    assert created.json()["permissions"] == ["email_notifications.view"]
    invite = _invite_token("fixture-view@example.com")
    client.cookies.clear()
    assert client.post(
        "/api/v1/auth/invitations/accept",
        json={"token": invite, "password": "worker-password-1"},
        headers={"X-CSRF-Token": _csrf()},
    ).status_code == 204
    assert client.post(
        "/api/v1/auth/login",
        json={"email": "fixture-view@example.com", "password": "worker-password-1"},
        headers={"X-CSRF-Token": _csrf()},
    ).status_code == 200
    assert client.get("/api/v1/admin/email/templates").status_code == 200
    forbidden = client.put(
        "/api/v1/admin/email/templates/packed",
        json={"enabled": False, "subject": "Changed", "body": "Changed"},
        headers={"X-CSRF-Token": client.cookies.get("autonovent_csrf") or ""},
    )
    assert forbidden.status_code == 403
