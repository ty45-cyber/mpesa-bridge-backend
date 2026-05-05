# models/transaction.py
import uuid
from datetime import datetime
from enum import Enum

from sqlalchemy import DateTime, ForeignKey, Integer, Numeric, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column, relationship

from database import Base


class TransactionStatus(str, Enum):
    PENDING = "pending"
    PROCESSING = "processing"
    SUCCESS = "success"
    FAILED = "failed"
    RETRYING = "retrying"
    TIMEOUT = "timeout"


class TransactionChannel(str, Enum):
    DARAJA = "daraja"
    GSM_FALLBACK = "gsm_fallback"
    SS7 = "ss7"


class TransactionType(str, Enum):
    STK_PUSH = "stk_push"
    B2C = "b2c"
    C2B = "c2b"


class Transaction(Base):
    __tablename__ = "transactions"

    id: Mapped[str] = mapped_column(
        String(36), primary_key=True, default=lambda: str(uuid.uuid4())
    )
    client_id: Mapped[str] = mapped_column(
        String(36), ForeignKey("clients.id", ondelete="CASCADE"), nullable=False, index=True
    )
    reference: Mapped[str] = mapped_column(
        String(100), unique=True, nullable=False, index=True,
        default=lambda: f"MPB-{str(uuid.uuid4()).upper()[:12]}"
    )

    # Transaction details
    transaction_type: Mapped[str] = mapped_column(
        String(20), default=TransactionType.STK_PUSH, nullable=False
    )
    phone_number: Mapped[str] = mapped_column(String(20), nullable=False)
    amount: Mapped[float] = mapped_column(Numeric(12, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(5), default="KES", nullable=False)
    account_reference: Mapped[str] = mapped_column(String(100), nullable=False)
    description: Mapped[str] = mapped_column(String(255), nullable=True)

    # Status tracking
    status: Mapped[str] = mapped_column(
        String(20), default=TransactionStatus.PENDING, nullable=False, index=True
    )
    channel: Mapped[str] = mapped_column(
        String(20), default=TransactionChannel.DARAJA, nullable=False
    )
    retry_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    max_retries: Mapped[int] = mapped_column(Integer, default=3, nullable=False)

    # Daraja response fields
    merchant_request_id: Mapped[str] = mapped_column(String(255), nullable=True)
    checkout_request_id: Mapped[str] = mapped_column(String(255), nullable=True, index=True)
    mpesa_receipt_number: Mapped[str] = mapped_column(String(100), nullable=True)
    result_code: Mapped[str] = mapped_column(String(10), nullable=True)
    result_description: Mapped[str] = mapped_column(Text, nullable=True)

    # Bridge metadata
    fallback_triggered: Mapped[bool] = mapped_column(default=False, nullable=False)
    fallback_reason: Mapped[str] = mapped_column(Text, nullable=True)
    processing_duration_ms: Mapped[int] = mapped_column(Integer, nullable=True)

    # Webhook delivery
    webhook_delivered: Mapped[bool] = mapped_column(default=False, nullable=False)
    webhook_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    webhook_last_attempt: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    webhook_response_code: Mapped[int] = mapped_column(Integer, nullable=True)

    # Billing
    is_overage: Mapped[bool] = mapped_column(default=False, nullable=False)
    overage_fee_kes: Mapped[float] = mapped_column(Numeric(10, 2), default=0.00, nullable=False)

    completed_at: Mapped[datetime] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), nullable=False, index=True
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime, server_default=func.now(), onupdate=func.now(), nullable=False
    )

    # Relationships
    client: Mapped["Client"] = relationship("Client", back_populates="transactions")

    def is_retryable(self) -> bool:
        return (
            self.status in (TransactionStatus.FAILED, TransactionStatus.TIMEOUT)
            and self.retry_count < self.max_retries
        )

    def duration_seconds(self) -> float | None:
        if self.processing_duration_ms is None:
            return None
        return self.processing_duration_ms / 1000

    def __repr__(self) -> str:
        return (
            f"<Transaction ref={self.reference} "
            f"amount={self.amount} status={self.status} "
            f"channel={self.channel}>"
        )