"""Owner and worker account management."""

import uuid
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from app.api.v1.auth import demand, require_csrf, require_owner
from app.auth.access import (
    AccessError,
    account_status,
    create_account,
    get_user,
    list_users,
    replace_permissions,
    resend_invitation,
    revoke_invitation,
    set_disabled,
    start_password_reset,
    update_account,
)
from app.auth.permissions import catalogue, effective_permissions
from app.core.config import get_settings
from app.db.session import get_session
from app.models.access import AccessAuditEvent
from app.models.admin import AdminUser
from app.models.auth import AdminSession

router = APIRouter()


class UserWrite(BaseModel):
    first_name: str = Field(min_length=1, max_length=80)
    last_name: str = Field(min_length=1, max_length=80)
    email: str = Field(min_length=3, max_length=254)
    role: str = Field(min_length=1, max_length=32)
    permissions: list[str] = Field(default_factory=list)


class UserUpdate(BaseModel):
    first_name: str = Field(min_length=1, max_length=80)
    last_name: str = Field(min_length=1, max_length=80)
    email: str = Field(min_length=3, max_length=254)
    role: str = Field(min_length=1, max_length=32)


class PermissionUpdate(BaseModel):
    permissions: list[str] = Field(default_factory=list)


class UserView(BaseModel):
    id: uuid.UUID
    first_name: str
    last_name: str
    email: str
    role: str
    status: str
    last_login_at: datetime | None
    created_at: datetime
    permissions: list[str]
    locked: bool
    invitation_email_sent: bool | None = None


class AccessAuditView(BaseModel):
    created_at: datetime
    actor_email: str
    subject_email: str
    action: str
    previous: dict | None
    new_value: dict | None


def _view(session: Session, user: AdminUser) -> UserView:
    return UserView(
        id=user.id,
        first_name=user.first_name,
        last_name=user.last_name,
        email=user.email,
        role=user.role,
        status=account_status(user),
        last_login_at=user.last_login_at,
        created_at=user.created_at,
        permissions=sorted(effective_permissions(session, user)),
        locked=user.role == "primary_owner",
    )


def _call(action):
    try:
        return action()
    except AccessError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from None
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="User management is temporarily unavailable.") from None


@router.get("/permission-catalogue")
def permission_catalogue(
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> dict:
    owner, _row = principal
    demand(session, owner, "users.view")
    return {"groups": catalogue()}


@router.get("/users", response_model=list[UserView])
def users(
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> list[UserView]:
    owner, _row = principal
    demand(session, owner, "users.view")
    try:
        rows = list_users(session)
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="User management is temporarily unavailable.") from None
    return [_view(session, row) for row in rows]


@router.get("/users/{user_id}", response_model=UserView)
def user_detail(
    user_id: uuid.UUID,
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> UserView:
    owner, _row = principal
    demand(session, owner, "users.view")
    try:
        row = get_user(session, user_id)
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="User management is temporarily unavailable.") from None
    if row is None:
        raise HTTPException(status_code=404, detail="The account does not exist.")
    return _view(session, row)


@router.post("/users", response_model=UserView, status_code=201)
def add_user(
    body: UserWrite,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> UserView:
    owner, _row = principal
    user, sent = _call(
        lambda: create_account(
            session,
            get_settings(),
            owner,
            first_name=body.first_name.strip(),
            last_name=body.last_name.strip(),
            email=body.email,
            role=body.role,
            permissions=set(body.permissions),
        )
    )
    view = _view(session, user)
    view.invitation_email_sent = sent
    return view


@router.patch("/users/{user_id}", response_model=UserView)
def edit_user(
    user_id: uuid.UUID,
    body: UserUpdate,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> UserView:
    owner, _row = principal
    user = _call(
        lambda: update_account(
            session,
            owner,
            user_id,
            first_name=body.first_name.strip(),
            last_name=body.last_name.strip(),
            email=body.email,
            role=body.role,
        )
    )
    return _view(session, user)


@router.put("/users/{user_id}/permissions", response_model=UserView)
def edit_permissions(
    user_id: uuid.UUID,
    body: PermissionUpdate,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> UserView:
    owner, _row = principal
    user = _call(lambda: replace_permissions(session, owner, user_id, set(body.permissions)))
    return _view(session, user)


@router.post("/users/{user_id}/disable", response_model=UserView)
def disable_user(
    user_id: uuid.UUID,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> UserView:
    owner, _row = principal
    user = _call(lambda: set_disabled(session, owner, user_id, disabled=True))
    return _view(session, user)


@router.post("/users/{user_id}/reactivate", response_model=UserView)
def reactivate_user(
    user_id: uuid.UUID,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> UserView:
    owner, _row = principal
    user = _call(lambda: set_disabled(session, owner, user_id, disabled=False))
    return _view(session, user)


@router.post("/users/{user_id}/invitation")
def invitation_resend(
    user_id: uuid.UUID,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    owner, _row = principal
    sent = _call(lambda: resend_invitation(session, get_settings(), owner, user_id))
    return {"email_sent": sent}


@router.post("/users/{user_id}/invitation/revoke", status_code=204)
def invitation_revoke(
    user_id: uuid.UUID,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> None:
    owner, _row = principal
    _call(lambda: revoke_invitation(session, owner, user_id))


@router.post("/users/{user_id}/password-reset")
def password_reset(
    user_id: uuid.UUID,
    principal: tuple[AdminUser, AdminSession] = Depends(require_csrf),
    session: Session = Depends(get_session),
) -> dict[str, bool]:
    owner, _row = principal
    sent = _call(lambda: start_password_reset(session, get_settings(), owner, user_id))
    return {"email_sent": sent}


@router.get("/access-audit", response_model=list[AccessAuditView])
def access_audit(
    principal: tuple[AdminUser, AdminSession] = Depends(require_owner),
    session: Session = Depends(get_session),
) -> list[AccessAuditView]:
    owner, _row = principal
    demand(session, owner, "history.view")
    try:
        rows = session.scalars(select(AccessAuditEvent).order_by(AccessAuditEvent.created_at.desc()).limit(100)).all()
    except SQLAlchemyError:
        raise HTTPException(status_code=503, detail="History is temporarily unavailable.") from None
    return [
        AccessAuditView(
            created_at=row.created_at,
            actor_email=row.actor_email,
            subject_email=row.subject_email,
            action=row.action,
            previous=row.previous,
            new_value=row.new_value,
        )
        for row in rows
    ]
