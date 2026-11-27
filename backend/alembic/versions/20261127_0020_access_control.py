"""Add owner roles, permission grants, invitations, and access audit.

Existing owner accounts stay able to sign in. The oldest active account becomes
the primary owner. No password is changed and no session row is deleted.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "20261127_0020"
down_revision: str | None = "20261109_0019"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.drop_constraint("ck_admin_users_role", "admin_users", type_="check")
    op.add_column("admin_users", sa.Column("first_name", sa.String(length=80), nullable=False, server_default=""))
    op.add_column("admin_users", sa.Column("last_name", sa.String(length=80), nullable=False, server_default=""))
    op.add_column(
        "admin_users",
        sa.Column("uses_custom_permissions", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column("admin_users", sa.Column("last_login_at", sa.DateTime(timezone=True), nullable=True))
    op.alter_column("admin_users", "password_hash", existing_type=sa.String(length=512), nullable=True)
    op.create_check_constraint(
        "ck_admin_users_role",
        "admin_users",
        "role IN ('primary_owner', 'owner', 'worker')",
    )
    op.execute("UPDATE admin_users SET first_name = 'Owner' WHERE first_name = ''")
    op.execute(
        """
        UPDATE admin_users
        SET role = 'primary_owner'
        WHERE id = (
            SELECT id
            FROM admin_users
            WHERE disabled_at IS NULL
            ORDER BY created_at, id
            LIMIT 1
        )
        """
    )
    op.create_index(
        "uq_admin_users_single_primary",
        "admin_users",
        ["role"],
        unique=True,
        postgresql_where=sa.text("role = 'primary_owner'"),
    )

    op.create_table(
        "permissions",
        sa.Column("key", sa.String(length=80), primary_key=True),
        sa.Column("group_name", sa.String(length=80), nullable=False),
        sa.Column("label", sa.String(length=120), nullable=False),
    )
    op.create_table(
        "role_permissions",
        sa.Column("role", sa.String(length=32), nullable=False),
        sa.Column("permission_key", sa.String(length=80), sa.ForeignKey("permissions.key", ondelete="CASCADE"), nullable=False),
        sa.PrimaryKeyConstraint("role", "permission_key", name="pk_role_permissions"),
    )
    op.create_table(
        "user_permissions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("admin_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("permission_key", sa.String(length=80), sa.ForeignKey("permissions.key", ondelete="CASCADE"), nullable=False),
        sa.UniqueConstraint("admin_user_id", "permission_key", name="uq_user_permissions_grant"),
    )
    op.create_index("ix_user_permissions_admin_user_id", "user_permissions", ["admin_user_id"])
    op.create_table(
        "account_invitations",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("admin_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("admin_users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("purpose", sa.String(length=32), nullable=False),
        sa.Column("token_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("email_status", sa.String(length=16), nullable=False, server_default="pending"),
        sa.Column("email_error", sa.String(length=300), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("purpose IN ('invitation', 'password_reset')", name="ck_account_invitations_purpose"),
        sa.CheckConstraint("email_status IN ('pending', 'sent', 'failed')", name="ck_account_invitations_email"),
        sa.UniqueConstraint("token_hash", name="uq_account_invitations_token_hash"),
    )
    op.create_index("ix_account_invitations_admin_user_id", "account_invitations", ["admin_user_id"])
    op.create_table(
        "access_audit_events",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("actor_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("actor_email", sa.String(length=254), nullable=False),
        sa.Column("subject_user_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("admin_users.id", ondelete="SET NULL"), nullable=True),
        sa.Column("subject_email", sa.String(length=254), nullable=False),
        sa.Column("action", sa.String(length=64), nullable=False),
        sa.Column("previous", postgresql.JSONB(), nullable=True),
        sa.Column("new_value", postgresql.JSONB(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_access_audit_events_actor_user_id", "access_audit_events", ["actor_user_id"])
    op.create_index("ix_access_audit_events_subject_user_id", "access_audit_events", ["subject_user_id"])
    op.create_index("ix_access_audit_events_created_at", "access_audit_events", ["created_at"])
    op.create_table(
        "order_notes",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("order_id", postgresql.UUID(as_uuid=True), sa.ForeignKey("orders.id", ondelete="CASCADE"), nullable=False),
        sa.Column("author", sa.String(length=254), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_order_notes_order_id", "order_notes", ["order_id"])
    _seed_permissions()


def _seed_permissions() -> None:
    from app.auth.permissions import GROUPS, ROLE_DEFAULTS

    permissions = sa.table(
        "permissions",
        sa.column("key", sa.String),
        sa.column("group_name", sa.String),
        sa.column("label", sa.String),
    )
    role_permissions = sa.table(
        "role_permissions",
        sa.column("role", sa.String),
        sa.column("permission_key", sa.String),
    )
    permission_rows = [
        {"key": key, "group_name": group, "label": label}
        for group, items in GROUPS
        for key, label, _kind in items
    ]
    op.bulk_insert(permissions, permission_rows)
    grant_rows = [
        {"role": role, "permission_key": key}
        for role, keys in ROLE_DEFAULTS.items()
        for key in sorted(keys)
    ]
    op.bulk_insert(role_permissions, grant_rows)


def downgrade() -> None:
    op.drop_index("ix_order_notes_order_id", table_name="order_notes")
    op.drop_table("order_notes")
    op.drop_index("ix_access_audit_events_created_at", table_name="access_audit_events")
    op.drop_index("ix_access_audit_events_subject_user_id", table_name="access_audit_events")
    op.drop_index("ix_access_audit_events_actor_user_id", table_name="access_audit_events")
    op.drop_table("access_audit_events")
    op.drop_index("ix_account_invitations_admin_user_id", table_name="account_invitations")
    op.drop_table("account_invitations")
    op.drop_index("ix_user_permissions_admin_user_id", table_name="user_permissions")
    op.drop_table("user_permissions")
    op.drop_table("role_permissions")
    op.drop_table("permissions")
    op.drop_index("uq_admin_users_single_primary", table_name="admin_users")
    op.execute("DELETE FROM admin_users WHERE password_hash IS NULL")
    op.execute("UPDATE admin_users SET role = 'owner' WHERE role <> 'owner'")
    op.drop_constraint("ck_admin_users_role", "admin_users", type_="check")
    op.create_check_constraint("ck_admin_users_role", "admin_users", "role IN ('owner')")
    op.alter_column("admin_users", "password_hash", existing_type=sa.String(length=512), nullable=False)
    op.drop_column("admin_users", "last_login_at")
    op.drop_column("admin_users", "uses_custom_permissions")
    op.drop_column("admin_users", "last_name")
    op.drop_column("admin_users", "first_name")
