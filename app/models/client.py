# models/client.py
import uuid
from datetime import datetime

from sqlalchemy import DateTime, ForeignKey, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base


class ClientStatus(str):
    ACTIVE = "active"
    SUSPENDED = "suspended"
    TRIAL = "trial"


class Client(Base):
    __tablename__ = "clients"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    user_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("users.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    business_name: Mapped[str] = mapped_column(String(255), nullable=False)
    business_email: Mapped[str] = mapped_column(String(255), nullable=False)
    business_phone: Mapped[str] = mapped_column(String(20), nullable=False)
    business_address: Mapped[str] = mapped_column(Text, nullable=True)
    kra_pin: Mapped[str] = mapped_column(String(50), nullable=True)
    industry: Mapped[str] = mapped_column(String(100), nullable=True)
    website: Mapped[str] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(20), default=ClientStatus.TRIAL, nullable=False)

    # API credentials
    api_key: Mapped[str] = mapped_column(
        String(64), unique=True, nullable=False, index=True,
        default=lambda: str(uuid.uuid4()).replace("-", "") + str(uuid.uuid4()).replace("-", "")
    )
    api_secret: Mapped[str] = mapped_column(String(128), nullable=False)
    webhook_url: Mapped[str] = mapped_column(String(500), nullable=True)
    webhook_secret: Mapped[str] = mapped_column(String(128), nullable=True)

    # Daraja passthrough credentials (encrypted at rest)
    daraja_consumer_key: Mapped[str] = mapped_column(String(500), nullable=True)
    daraja_consumer_secret: Mapped[str] = mapped_column(String(500), nullable=True)
    daraja_shortcode: Mapped[str] = mapped_column(String(20), nullable=True)
    daraja_passkey: Mapped[str] = mapped_column(String(500), nullable=True)
    daraja_environment: Mapped[str] = mapped_column(String(20), default="sandbox", nullable=False)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )

    # Relationships
    user: Mapped["User"] = relationship("User", back_populates="client")
    subscription: Mapped["Subscription"] = relationship(
        "Subscription", back_populates="client", uselist=False, lazy="select"
    )
    transactions: Mapped[list["Transaction"]] = relationship(
        "Transaction", back_populates="client", lazy="select"
    )

    def __repr__(self) -> str:
        return f"<Client id={self.id} business={self.business_name} status={self.status}>"