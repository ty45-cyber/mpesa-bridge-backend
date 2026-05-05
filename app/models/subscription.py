# models/subscription.py
import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import DateTime, ForeignKey, Integer, Numeric, String, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base


class SubscriptionTier(str, Enum):
    STARTER = "starter"
    GROWTH = "growth"
    SCALE = "scale"


class SubscriptionStatus(str, Enum):
    ACTIVE = "active"
    EXPIRED = "expired"
    CANCELLED = "cancelled"
    TRIAL = "trial"


TIER_LIMITS = {
    SubscriptionTier.STARTER: {
        "monthly_transactions": 500,
        "price_kes": 8000,
        "sla_uptime": 99.0,
        "overage_rate": 0.005,
    },
    SubscriptionTier.GROWTH: {
        "monthly_transactions": 5000,
        "price_kes": 25000,
        "sla_uptime": 99.5,
        "overage_rate": 0.005,
    },
    SubscriptionTier.SCALE: {
        "monthly_transactions": -1,  # unlimited
        "price_kes": 70000,
        "sla_uptime": 99.9,
        "overage_rate": 0.005,
    },
}


class Subscription(Base):
    __tablename__ = "subscriptions"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, unique=True
    )
    tier: Mapped[str] = mapped_column(
        String(20), default=SubscriptionTier.STARTER, nullable=False
    )
    status: Mapped[str] = mapped_column(
        String(20), default=SubscriptionStatus.TRIAL, nullable=False
    )
    monthly_transaction_limit: Mapped[int] = mapped_column(Integer, default=500, nullable=False)
    transactions_used: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    price_kes: Mapped[float] = mapped_column(Numeric(10, 2), nullable=False, default=8000.00)
    overage_rate: Mapped[float] = mapped_column(Numeric(6, 4), nullable=False, default=0.0050)
    billing_cycle_start: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    billing_cycle_end: Mapped[datetime] = mapped_column(DateTime, nullable=False)
    trial_ends_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    cancelled_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    last_billed_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    next_billing_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    mpesa_checkout_request_id: Mapped[str] = mapped_column(String(255), nullable=True)

    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )

    # Relationships
    client: Mapped["Client"] = relationship("Client", back_populates="subscription")

    def is_within_limit(self) -> bool:
        if self.monthly_transaction_limit == -1:
            return True
        return self.transactions_used < self.monthly_transaction_limit

    def remaining_transactions(self) -> int:
        if self.monthly_transaction_limit == -1:
            return -1
        return max(0, self.monthly_transaction_limit - self.transactions_used)

    def overage_count(self) -> int:
        if self.monthly_transaction_limit == -1:
            return 0
        return max(0, self.transactions_used - self.monthly_transaction_limit)

    def __repr__(self) -> str:
        return f"<Subscription id={self.id} tier={self.tier} status={self.status}>"