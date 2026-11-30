"""Owner-editable sender details and order notification templates.

The Resend API key stays in the server environment and is not stored here.
"""

from datetime import datetime

from sqlalchemy import Boolean, DateTime, SmallInteger, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base


class EmailSettings(Base):
    __tablename__ = "email_settings"

    id: Mapped[int] = mapped_column(SmallInteger, primary_key=True)
    from_name: Mapped[str] = mapped_column(String(80), nullable=False, default="Omniprod", server_default="Omniprod")
    from_email: Mapped[str] = mapped_column(String(254), nullable=False, default="", server_default="")
    reply_to: Mapped[str] = mapped_column(String(254), nullable=False, default="", server_default="")
    support_email: Mapped[str] = mapped_column(String(254), nullable=False, default="", server_default="")
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())


class EmailTemplate(Base):
    __tablename__ = "email_templates"

    key: Mapped[str] = mapped_column(String(40), primary_key=True)
    label: Mapped[str] = mapped_column(String(80), nullable=False)
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, default=True, server_default="true")
    subject: Mapped[str] = mapped_column(String(200), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
