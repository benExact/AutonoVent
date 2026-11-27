"""User invitations, permission changes, and access audit events."""

from __future__ import annotations

import logging
import uuid
from datetime import datetime, timedelta, timezone

from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.auth.passwords import hash_password
from app.auth.permissions import (
    ACTIVE_ROLES,
    ALL_KEYS,
    ASSIGNABLE_ROLES,
    ROLE_DEFAULTS,
    effective_permissions,
    expand,
)
from app.auth.tokens import new_token, token_hash
from app.core.config import Settings
from app.models.access import AccessAuditEvent, AccountInvitation, UserPermission
from app.models.admin import AdminUser
from app.models.auth import AdminSession
from app.notifications.messages import account_invitation, password_reset_message
from app.notifications.transport import EmailDeliveryError, OutgoingEmail, build_transport

logger = logging.getLogger("autonovent.access")

INVALID_INVITATION = "This invitation is no longer valid."
INVALID_RESET = "This password reset link is no longer valid."


class AccessError(Exception):
    def __init__(self, message: str, status: int = 403) -> None:
        self.message = message
        self.status = status
        super().__init__(message)


def account_status(user: AdminUser) -> str:
    if user.disabled_at is not None:
        return "disabled"
    if not user.password_hash:
        return "pending"
    return "active"


def record_event(
    session: Session,
    *,
    actor: AdminUser | None,
    subject: AdminUser,
    action: str,
    previous: dict | None = None,
    new_value: dict | None = None,
) -> None:
    session.add(
        AccessAuditEvent(
            actor_user_id=None if actor is None else actor.id,
            actor_email="system" if actor is None else actor.email,
            subject_user_id=subject.id,
            subject_email=subject.email,
            action=action,
            previous=previous,
            new_value=new_value,
        )
    )


def create_account(
    session: Session,
    settings: Settings,
    actor: AdminUser,
    *,
    first_name: str,
    last_name: str,
    email: str,
    role: str,
    permissions: set[str],
) -> tuple[AdminUser, bool]:
    _require_actor(session, actor, "users.view")
    if not first_name.strip() or not last_name.strip():
        raise AccessError("Enter a first and last name.", 422)
    if role not in ASSIGNABLE_ROLES:
        raise AccessError("Choose an owner or a worker.", 422)
    needed = "users.create_owner" if role == "owner" else "users.create_worker"
    _require_actor(session, actor, needed)
    granted = _validated_grant(session, actor, permissions)
    normalized = _email(email)
    now = datetime.now(timezone.utc)
    raw_token = new_token()
    try:
        with session.begin():
            if session.scalar(select(AdminUser.id).where(AdminUser.email == normalized)) is not None:
                raise AccessError("An account with that email already exists.", 409)
            user = AdminUser(
                email=normalized,
                password_hash=None,
                first_name=first_name,
                last_name=last_name,
                role=role,
                uses_custom_permissions=True,
            )
            session.add(user)
            session.flush()
            _replace_grants(session, user, granted)
            invitation = AccountInvitation(
                admin_user_id=user.id,
                purpose="invitation",
                token_hash=token_hash(raw_token),
                expires_at=now + timedelta(seconds=settings.invitation_ttl_seconds),
                email_status="pending",
                created_at=now,
            )
            session.add(invitation)
            session.flush()
            record_event(
                session,
                actor=actor,
                subject=user,
                action="user_created",
                new_value={"role": role, "permissions": sorted(granted), "status": "pending"},
            )
            record_event(session, actor=actor, subject=user, action="user_invited", new_value={"email_status": "pending"})
            user_id = user.id
            invitation_id = invitation.id
    except IntegrityError:
        raise AccessError("An account with that email already exists.", 409) from None
    stored = session.get(AdminUser, user_id)
    if stored is None:
        raise AccessError("The account could not be saved.", 503)
    sent = _deliver(session, settings, stored, invitation_id, raw_token, "invitation")
    return stored, sent


def replace_permissions(session: Session, actor: AdminUser, user_id: uuid.UUID, permissions: set[str]) -> AdminUser:
    _require_actor(session, actor, "users.assign_permissions")
    granted = _validated_grant(session, actor, permissions)
    with session.begin():
        user = _locked_subject(session, actor, user_id)
        previous = sorted(effective_permissions(session, user))
        user.uses_custom_permissions = True
        _replace_grants(session, user, granted)
        record_event(
            session,
            actor=actor,
            subject=user,
            action="permissions_changed",
            previous={"permissions": previous},
            new_value={"permissions": sorted(granted)},
        )
        stored_id = user.id
    stored = session.get(AdminUser, stored_id)
    if stored is None:
        raise AccessError("The account could not be read.", 503)
    return stored


def update_account(
    session: Session,
    actor: AdminUser,
    user_id: uuid.UUID,
    *,
    first_name: str,
    last_name: str,
    email: str,
    role: str,
) -> AdminUser:
    _require_actor(session, actor, "users.edit")
    if role not in ASSIGNABLE_ROLES and role != "primary_owner":
        raise AccessError("Choose an owner or a worker.", 422)
    normalized = _email(email)
    with session.begin():
        user = _locked_subject(session, actor, user_id)
        if role == "primary_owner" or (user.role != role and role == "owner" and "users.create_owner" not in effective_permissions(session, actor)):
            if user.role != role:
                raise AccessError("You cannot assign that role.")
        if user.role != role and role == "worker" and user.role == "owner":
            if "users.create_owner" not in effective_permissions(session, actor) and actor.role != "primary_owner":
                raise AccessError("You cannot change an owner account.")
        previous_role = user.role
        previous_email = user.email
        if normalized != user.email and session.scalar(select(AdminUser.id).where(AdminUser.email == normalized)) is not None:
            raise AccessError("An account with that email already exists.", 409)
        user.first_name = first_name
        user.last_name = last_name
        user.email = normalized
        if user.role != role:
            user.role = role
            record_event(
                session,
                actor=actor,
                subject=user,
                action="role_changed",
                previous={"role": previous_role},
                new_value={"role": role},
            )
        if previous_email != normalized or previous_role == user.role:
            record_event(
                session,
                actor=actor,
                subject=user,
                action="user_updated",
                previous={"email": previous_email, "role": previous_role},
                new_value={"email": normalized, "role": user.role},
            )
        stored_id = user.id
    stored = session.get(AdminUser, stored_id)
    if stored is None:
        raise AccessError("The account could not be read.", 503)
    return stored


def set_disabled(session: Session, actor: AdminUser, user_id: uuid.UUID, *, disabled: bool) -> AdminUser:
    _require_actor(session, actor, "users.disable")
    now = datetime.now(timezone.utc)
    with session.begin():
        user = _locked_subject(session, actor, user_id)
        if disabled and user.disabled_at is None:
            user.disabled_at = now
            session.execute(
                update(AdminSession)
                .where(AdminSession.admin_user_id == user.id, AdminSession.revoked_at.is_(None))
                .values(revoked_at=now)
            )
            record_event(session, actor=actor, subject=user, action="user_disabled")
        elif not disabled and user.disabled_at is not None:
            user.disabled_at = None
            record_event(session, actor=actor, subject=user, action="user_reactivated")
        stored_id = user.id
    stored = session.get(AdminUser, stored_id)
    if stored is None:
        raise AccessError("The account could not be read.", 503)
    return stored


def resend_invitation(session: Session, settings: Settings, actor: AdminUser, user_id: uuid.UUID) -> bool:
    _require_actor(session, actor, "users.reset_access")
    now = datetime.now(timezone.utc)
    raw_token = new_token()
    with session.begin():
        user = _locked_subject(session, actor, user_id)
        if user.password_hash:
            raise AccessError("This account has already chosen a password.", 409)
        _revoke_open_tokens(session, user.id, "invitation", now)
        invitation = AccountInvitation(
            admin_user_id=user.id,
            purpose="invitation",
            token_hash=token_hash(raw_token),
            expires_at=now + timedelta(seconds=settings.invitation_ttl_seconds),
            email_status="pending",
            created_at=now,
        )
        session.add(invitation)
        session.flush()
        record_event(session, actor=actor, subject=user, action="user_invited", new_value={"resent": True})
        invitation_id = invitation.id
        stored_id = user.id
    stored = session.get(AdminUser, stored_id)
    if stored is None:
        raise AccessError("The account could not be read.", 503)
    return _deliver(session, settings, stored, invitation_id, raw_token, "invitation")


def revoke_invitation(session: Session, actor: AdminUser, user_id: uuid.UUID) -> None:
    _require_actor(session, actor, "users.reset_access")
    now = datetime.now(timezone.utc)
    with session.begin():
        user = _locked_subject(session, actor, user_id)
        _revoke_open_tokens(session, user.id, "invitation", now)
        record_event(session, actor=actor, subject=user, action="invitation_revoked")


def start_password_reset(session: Session, settings: Settings, actor: AdminUser, user_id: uuid.UUID) -> bool:
    _require_actor(session, actor, "users.reset_access")
    now = datetime.now(timezone.utc)
    raw_token = new_token()
    with session.begin():
        user = _locked_subject(session, actor, user_id)
        if not user.password_hash:
            raise AccessError("Send the invitation again. This account has not chosen a password yet.", 409)
        _revoke_open_tokens(session, user.id, "password_reset", now)
        invitation = AccountInvitation(
            admin_user_id=user.id,
            purpose="password_reset",
            token_hash=token_hash(raw_token),
            expires_at=now + timedelta(seconds=settings.invitation_ttl_seconds),
            email_status="pending",
            created_at=now,
        )
        session.add(invitation)
        session.flush()
        record_event(session, actor=actor, subject=user, action="password_reset_initiated")
        invitation_id = invitation.id
        stored_id = user.id
    stored = session.get(AdminUser, stored_id)
    if stored is None:
        raise AccessError("The account could not be read.", 503)
    return _deliver(session, settings, stored, invitation_id, raw_token, "password_reset")


def accept_invitation(session: Session, token: str, password: str) -> None:
    _password(password)
    _consume_token(session, token, "invitation", password, INVALID_INVITATION, "invitation_accepted")


def complete_password_reset(session: Session, token: str, password: str) -> None:
    _password(password)
    _consume_token(session, token, "password_reset", password, INVALID_RESET, "password_reset_completed")


def list_users(session: Session) -> list[AdminUser]:
    return list(session.scalars(select(AdminUser).order_by(AdminUser.created_at, AdminUser.email)))


def get_user(session: Session, user_id: uuid.UUID) -> AdminUser | None:
    return session.get(AdminUser, user_id)


def _consume_token(session: Session, token: str, purpose: str, password: str, invalid: str, action: str) -> None:
    now = datetime.now(timezone.utc)
    digest = token_hash(token.strip())
    with session.begin():
        invitation = session.scalar(select(AccountInvitation).where(AccountInvitation.token_hash == digest))
        if (
            invitation is None
            or invitation.purpose != purpose
            or invitation.used_at is not None
            or invitation.revoked_at is not None
            or invitation.expires_at <= now
        ):
            raise AccessError(invalid, 400)
        user = session.get(AdminUser, invitation.admin_user_id)
        if user is None or user.disabled_at is not None or user.role not in ACTIVE_ROLES:
            raise AccessError(invalid, 400)
        user.password_hash = hash_password(password)
        invitation.used_at = now
        session.execute(
            update(AdminSession)
            .where(AdminSession.admin_user_id == user.id, AdminSession.revoked_at.is_(None))
            .values(revoked_at=now)
        )
        record_event(session, actor=user, subject=user, action=action)


def _deliver(session: Session, settings: Settings, user: AdminUser, invitation_id: uuid.UUID, raw_token: str, purpose: str) -> bool:
    hours = max(1, settings.invitation_ttl_seconds // 3600)
    page = "invite.html" if purpose == "invitation" else "reset.html"
    link = f"{settings.public_site_url}/owner/{page}#{raw_token}"
    name = " ".join(part for part in (user.first_name, user.last_name) if part).strip()
    if purpose == "invitation":
        subject, text, html_body = account_invitation(name=name, link=link, hours=hours)
    else:
        subject, text, html_body = password_reset_message(name=name, link=link, hours=hours)
    try:
        build_transport(settings).send(
            OutgoingEmail(recipient=user.email, subject=subject, text_body=text, html_body=html_body)
        )
    except EmailDeliveryError as exc:
        status = "failed"
        error = str(exc)[:300]
        sent = False
        logger.warning("Account email was not accepted for user %s.", user.id)
    else:
        status = "sent"
        error = None
        sent = True
    with session.begin():
        invitation = session.get(AccountInvitation, invitation_id)
        if invitation is not None:
            invitation.email_status = status
            invitation.email_error = error
    return sent


def _validated_grant(session: Session, actor: AdminUser, permissions: set[str]) -> set[str]:
    unknown = permissions - set(ALL_KEYS)
    if unknown:
        raise AccessError("One or more permissions are not recognised.", 422)
    granted = expand(permissions)
    if actor.role != "primary_owner":
        held = effective_permissions(session, actor)
        if not granted <= held:
            raise AccessError("You cannot grant a permission you do not have.")
    return granted


def _require_actor(session: Session, actor: AdminUser, key: str) -> None:
    if actor.role != "primary_owner" and key not in effective_permissions(session, actor):
        raise AccessError("You do not have permission to do that.")


def _locked_subject(session: Session, actor: AdminUser, user_id: uuid.UUID) -> AdminUser:
    user = session.get(AdminUser, user_id)
    if user is None:
        raise AccessError("The account does not exist.", 404)
    if user.id == actor.id:
        raise AccessError("You cannot change your own access.")
    if user.role == "primary_owner":
        raise AccessError("The primary owner account cannot be changed here.")
    if actor.role != "primary_owner" and user.role == "owner" and "users.create_owner" not in effective_permissions(session, actor):
        if user.role == "owner":
            raise AccessError("You cannot change another owner.")
    return user


def _replace_grants(session: Session, user: AdminUser, granted: set[str]) -> None:
    session.execute(delete(UserPermission).where(UserPermission.admin_user_id == user.id))
    for key in sorted(granted):
        session.add(UserPermission(admin_user_id=user.id, permission_key=key))


def _revoke_open_tokens(session: Session, user_id: uuid.UUID, purpose: str, now: datetime) -> None:
    session.execute(
        update(AccountInvitation)
        .where(
            AccountInvitation.admin_user_id == user_id,
            AccountInvitation.purpose == purpose,
            AccountInvitation.used_at.is_(None),
            AccountInvitation.revoked_at.is_(None),
        )
        .values(revoked_at=now)
    )


def _email(value: str) -> str:
    normalized = value.strip().lower()
    if len(normalized) < 3 or len(normalized) > 254 or normalized.count("@") != 1:
        raise AccessError("A valid email address is required.", 422)
    local, domain = normalized.split("@")
    if not local or not domain or "." not in domain:
        raise AccessError("A valid email address is required.", 422)
    return normalized


def _password(password: str) -> None:
    if len(password) < 12 or len(password) > 200:
        raise AccessError("The password must be 12 to 200 characters.", 422)


def role_default_keys(role: str) -> list[str]:
    return sorted(ROLE_DEFAULTS.get(role, frozenset()))
