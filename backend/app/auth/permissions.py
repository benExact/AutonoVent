"""Central owner-portal permission catalogue.

Role defaults live here. A user with custom permissions stores an explicit set.
The primary owner always receives the full catalogue.
"""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.models.admin import AdminUser

FORBIDDEN = "You do not have permission to do that."

GROUPS: tuple[tuple[str, tuple[tuple[str, str, str], ...]], ...] = (
    (
        "Dashboard",
        (("dashboard.view", "View dashboard", "view"),),
    ),
    (
        "Orders",
        (
            ("orders.view", "View orders", "view"),
            ("orders.view_customer_details", "View customer details", "view"),
            ("orders.update_status", "Update order status", "change"),
            ("orders.add_notes", "Add order notes", "change"),
            ("orders.cancel", "Cancel orders", "change"),
            ("orders.export", "Export orders", "view"),
        ),
    ),
    (
        "Products",
        (
            ("products.view", "View products", "view"),
            ("products.create", "Create products", "change"),
            ("products.edit", "Edit products", "change"),
            ("products.change_price", "Change prices", "change"),
            ("products.manage_images", "Manage images", "change"),
            ("products.manage_specifications", "Manage specifications", "change"),
            ("products.manage_specification_sheets", "Manage specification sheets", "change"),
            ("products.delete", "Delete products", "change"),
        ),
    ),
    (
        "Customers",
        (
            ("customers.view", "View customers", "view"),
            ("customers.edit", "Edit customers", "change"),
            ("customers.export", "Export customers", "view"),
        ),
    ),
    (
        "Carousel",
        (
            ("carousel.view", "View carousel", "view"),
            ("carousel.create", "Create slides", "change"),
            ("carousel.edit", "Edit slides", "change"),
            ("carousel.delete", "Delete slides", "change"),
        ),
    ),
    (
        "History",
        (
            ("history.view", "View history", "view"),
            ("history.filter", "Filter history", "view"),
            ("history.export", "Export history", "view"),
        ),
    ),
    (
        "User management",
        (
            ("users.view", "View users", "view"),
            ("users.create_worker", "Add workers", "change"),
            ("users.create_owner", "Add owners", "change"),
            ("users.edit", "Edit users", "change"),
            ("users.disable", "Disable and reactivate accounts", "change"),
            ("users.assign_permissions", "Assign permissions", "change"),
            ("users.reset_access", "Reset access and invitations", "change"),
        ),
    ),
    (
        "Email notifications",
        (
            ("email_notifications.view", "View email notifications", "view"),
            ("email_notifications.edit", "Edit email notifications", "change"),
            ("email_notifications.test", "Preview and test email notifications", "change"),
        ),
    ),
    (
        "Settings",
        (
            ("settings.view", "View settings", "view"),
            ("settings.edit", "Edit settings", "change"),
        ),
    ),
)

DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "orders.view_customer_details": ("orders.view",),
    "orders.update_status": ("orders.view",),
    "orders.add_notes": ("orders.view",),
    "orders.cancel": ("orders.view", "orders.update_status"),
    "orders.export": ("orders.view",),
    "products.create": ("products.view",),
    "products.edit": ("products.view",),
    "products.change_price": ("products.view",),
    "products.manage_images": ("products.view",),
    "products.manage_specifications": ("products.view",),
    "products.manage_specification_sheets": ("products.view",),
    "products.delete": ("products.view",),
    "customers.edit": ("customers.view",),
    "customers.export": ("customers.view",),
    "carousel.create": ("carousel.view",),
    "carousel.edit": ("carousel.view",),
    "carousel.delete": ("carousel.view",),
    "history.filter": ("history.view",),
    "history.export": ("history.view",),
    "users.create_worker": ("users.view",),
    "users.create_owner": ("users.view",),
    "users.edit": ("users.view",),
    "users.disable": ("users.view",),
    "users.assign_permissions": ("users.view",),
    "users.reset_access": ("users.view",),
    "settings.edit": ("settings.view",),
    "email_notifications.edit": ("email_notifications.view",),
    "email_notifications.test": ("email_notifications.view",),
}

ALL_KEYS: tuple[str, ...] = tuple(key for _group, items in GROUPS for key, _label, _kind in items)
LABELS: dict[str, str] = {key: label for _group, items in GROUPS for key, label, _kind in items}
KINDS: dict[str, str] = {key: kind for _group, items in GROUPS for key, _label, kind in items}

_OPERATIONAL = tuple(
    key for key in ALL_KEYS if not key.startswith("users.") and not key.startswith("email_notifications.")
)
OWNER_DEFAULTS: frozenset[str] = frozenset(
    _OPERATIONAL + ("users.view", "users.create_worker", "users.edit", "users.disable", "users.reset_access")
)
WORKER_DEFAULTS: frozenset[str] = frozenset()
ROLE_DEFAULTS: dict[str, frozenset[str]] = {
    "primary_owner": frozenset(ALL_KEYS),
    "owner": OWNER_DEFAULTS,
    "worker": WORKER_DEFAULTS,
}
ACTIVE_ROLES = frozenset({"primary_owner", "owner", "worker"})
ASSIGNABLE_ROLES = frozenset({"owner", "worker"})


def expand(keys: set[str]) -> set[str]:
    """Add the view permissions required by each selected action."""
    pending = set(keys)
    closed: set[str] = set()
    while pending:
        key = pending.pop()
        if key in closed:
            continue
        closed.add(key)
        pending.update(DEPENDENCIES.get(key, ()))
    return closed


def catalogue() -> list[dict[str, object]]:
    groups = []
    for name, items in GROUPS:
        groups.append(
            {
                "name": name,
                "permissions": [
                    {"key": key, "label": label, "kind": kind, "requires": list(DEPENDENCIES.get(key, ()))}
                    for key, label, kind in items
                ],
            }
        )
    return groups


def effective_permissions(session: Session, user: AdminUser) -> set[str]:
    if user.role == "primary_owner":
        return set(ALL_KEYS)
    if user.uses_custom_permissions:
        from app.models.access import UserPermission

        rows = session.scalars(select(UserPermission.permission_key).where(UserPermission.admin_user_id == user.id))
        return {key for key in rows if key in ALL_KEYS}
    return set(ROLE_DEFAULTS.get(user.role, frozenset()))


def has_all(session: Session, user: AdminUser, keys: tuple[str, ...] | list[str]) -> bool:
    granted = effective_permissions(session, user)
    return all(key in granted for key in keys)
