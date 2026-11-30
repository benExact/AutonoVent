"""Store editable order-email templates and sender details.

Existing queued notifications stay in place. The Resend API key is not stored.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "20261130_0021"
down_revision: str | None = "20261127_0020"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

TEMPLATES = (
    (
        "payment_confirmed",
        "Order confirmed",
        "Your Omniprod order has been confirmed",
        "Thank you for your order, {{customer_name}}. We have received order {{order_number}} and are preparing it for processing.",
    ),
    (
        "processing",
        "Processing",
        "Your Omniprod order is being processed",
        "Good news, {{customer_name}}. We have started processing order {{order_number}} and will keep you updated as it progresses.",
    ),
    (
        "packed",
        "Packed",
        "Your Omniprod order has been packed",
        "Hello {{customer_name}}. Order {{order_number}} has been packed and is ready for shipment. We will notify you when it has been handed over for delivery.",
    ),
    (
        "shipped",
        "Shipped",
        "Your Omniprod order has been shipped",
        "Hello {{customer_name}}. Order {{order_number}} is on its way. Your parcel has been handed over for delivery.\nTracking number: {{tracking_number}}",
    ),
    (
        "delivered",
        "Delivered",
        "Your Omniprod order has been delivered",
        "Hello {{customer_name}}. Order {{order_number}} has been marked as delivered. We hope you enjoy your purchase. Thank you for shopping with Omniprod.",
    ),
    (
        "cancelled",
        "Cancelled",
        "Your Omniprod order has been cancelled",
        "Hello {{customer_name}}. Order {{order_number}} has been cancelled. Please contact us if you have any questions about your order or refund.\nSupport: {{support_email}}",
    ),
)


def _seed_email_permissions() -> None:
    """Add the new keys when this revision runs after the access migration was already applied.

    A brand-new database seeds these keys from the permission catalogue. This insert
    only fills databases that were migrated before the keys existed.
    """
    rows = (
        ("email_notifications.view", "View email notifications"),
        ("email_notifications.edit", "Edit email notifications"),
        ("email_notifications.test", "Preview and test email notifications"),
    )
    for key, label in rows:
        op.execute(
            "INSERT INTO permissions (key, group_name, label) "
            f"SELECT '{key}', 'Email notifications', '{label}' "
            f"WHERE NOT EXISTS (SELECT 1 FROM permissions WHERE key = '{key}')"
        )
        op.execute(
            "INSERT INTO role_permissions (role, permission_key) "
            f"SELECT 'primary_owner', '{key}' "
            "WHERE NOT EXISTS ("
            "SELECT 1 FROM role_permissions "
            f"WHERE role = 'primary_owner' AND permission_key = '{key}'"
            ")"
        )


def upgrade() -> None:
    _seed_email_permissions()
    op.create_table(
        "email_settings",
        sa.Column("id", sa.SmallInteger(), primary_key=True),
        sa.Column("from_name", sa.String(length=80), nullable=False, server_default="Omniprod"),
        sa.Column("from_email", sa.String(length=254), nullable=False, server_default=""),
        sa.Column("reply_to", sa.String(length=254), nullable=False, server_default=""),
        sa.Column("support_email", sa.String(length=254), nullable=False, server_default=""),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("id = 1", name="ck_email_settings_singleton"),
    )
    op.execute(
        "INSERT INTO email_settings (id, from_name, from_email, reply_to, support_email) VALUES (1, 'Omniprod', '', '', '')"
    )
    op.create_table(
        "email_templates",
        sa.Column("key", sa.String(length=40), primary_key=True),
        sa.Column("label", sa.String(length=80), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("subject", sa.String(length=200), nullable=False),
        sa.Column("body", sa.Text(), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint(
            "key IN ('payment_confirmed', 'processing', 'packed', 'shipped', 'delivered', 'cancelled')",
            name="ck_email_templates_key",
        ),
    )
    templates = sa.table(
        "email_templates",
        sa.column("key", sa.String),
        sa.column("label", sa.String),
        sa.column("enabled", sa.Boolean),
        sa.column("subject", sa.String),
        sa.column("body", sa.Text),
    )
    op.bulk_insert(
        templates,
        [
            {"key": key, "label": label, "enabled": True, "subject": subject, "body": body}
            for key, label, subject, body in TEMPLATES
        ],
    )
    op.add_column("email_notifications", sa.Column("template_key", sa.String(length=40), nullable=True))
    op.add_column("email_notifications", sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
    op.drop_constraint("ck_email_notifications_status", "email_notifications", type_="check")
    op.create_check_constraint(
        "ck_email_notifications_status",
        "email_notifications",
        "status IN ('queued', 'sending', 'accepted', 'failed')",
    )


def downgrade() -> None:
    op.execute("DELETE FROM role_permissions WHERE permission_key LIKE 'email_notifications.%'")
    op.execute("DELETE FROM permissions WHERE key LIKE 'email_notifications.%'")
    op.drop_constraint("ck_email_notifications_status", "email_notifications", type_="check")
    op.create_check_constraint(
        "ck_email_notifications_status",
        "email_notifications",
        "status IN ('queued', 'accepted', 'failed')",
    )
    op.execute("DELETE FROM email_notifications WHERE status = 'sending'")
    op.drop_column("email_notifications", "next_attempt_at")
    op.drop_column("email_notifications", "template_key")
    op.drop_table("email_templates")
    op.drop_table("email_settings")
