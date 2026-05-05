# routers/bridge.py
import logging
import time
from datetime import datetime

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, field_validator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from middleware.auth import get_client_by_api_key
from models.client import Client
from models.subscription import Subscription
from models.transaction import Transaction, TransactionStatus, TransactionType
from services.billing import (
    BillingService,
    SubscriptionExpiredError,
    TransactionLimitExceededError,
    BillingError,
)
from services.mpesa_bridge import BridgeError, MpesaBridgeService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/bridge", tags=["Bridge"])


# --- Schemas ---

class STKPushRequest(BaseModel):
    phone_number: str
    amount: float
    account_reference: str
    description: str | None = "MpesaBridge Payment"

    @field_validator("phone_number")
    @classmethod
    def validate_phone(cls, v: str) -> str:
        cleaned = v.strip().replace(" ", "").replace("-", "")
        if not any([
            cleaned.startswith("0"),
            cleaned.startswith("254"),
            cleaned.startswith("+254"),
        ]):
            raise ValueError("Phone must be a valid Kenyan Safaricom number")
        return cleaned

    @field_validator("amount")
    @classmethod
    def validate_amount(cls, v: float) -> float:
        if v < 1:
            raise ValueError("Amount must be at least KES 1")
        if v > 150000:
            raise ValueError("Amount cannot exceed KES 150,000 per transaction")
        return v

    @field_validator("account_reference")
    @classmethod
    def validate_reference(cls, v: str) -> str:
        if len(v.strip()) == 0:
            raise ValueError("Account reference cannot be empty")
        return v.strip()[:12]


class STKPushResponse(BaseModel):
    success: bool
    reference: str
    checkout_request_id: str | None
    merchant_request_id: str | None
    channel: str
    fallback_triggered: bool
    message: str
    amount: float
    phone_number: str
    created_at: str


class TransactionStatusResponse(BaseModel):
    reference: str
    status: str
    channel: str
    amount: float
    phone_number: str
    account_reference: str
    mpesa_receipt_number: str | None
    fallback_triggered: bool
    retry_count: int
    processing_duration_ms: int | None
    created_at: str
    completed_at: str | None


# --- Dependency ---

async def resolve_client(
    x_api_key: str = Header(..., alias="X-API-Key"),
    db: AsyncSession = Depends(get_db),
) -> tuple[Client, Subscription]:
    client = await get_client_by_api_key(x_api_key, db)

    stmt = select(Subscription).where(Subscription.client_id == client.id)
    result = await db.execute(stmt)
    subscription = result.scalar_one_or_none()

    if not subscription:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="No active subscription found. Please subscribe to continue.",
        )

    return client, subscription


# --- Routes ---

@router.post("/stk-push", response_model=STKPushResponse)
async def initiate_stk_push(
    payload: STKPushRequest,
    db: AsyncSession = Depends(get_db),
    client_subscription: tuple[Client, Subscription] = Depends(resolve_client),
) -> STKPushResponse:
    client, subscription = client_subscription

    billing = BillingService(db)

    try:
        is_allowed, overage_fee = await billing.validate_transaction_allowance(
            client, subscription
        )
    except SubscriptionExpiredError as e:
        raise HTTPException(
            status_code=status.HTTP_402_PAYMENT_REQUIRED,
            detail=str(e),
        )
    except BillingError as e:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=str(e),
        )

    transaction = Transaction(
        client_id=client.id,
        transaction_type=TransactionType.STK_PUSH,
        phone_number=payload.phone_number,
        amount=payload.amount,
        account_reference=payload.account_reference,
        description=payload.description,
        status=TransactionStatus.PENDING,
        is_overage=overage_fee > 0,
        overage_fee_kes=overage_fee,
    )
    db.add(transaction)
    await db.flush()

    bridge = MpesaBridgeService(db)

    try:
        result = await bridge.initiate_stk_push(transaction, client)

        transaction.checkout_request_id = result.checkout_request_id
        transaction.merchant_request_id = result.merchant_request_id
        transaction.fallback_triggered = result.fallback_triggered
        transaction.fallback_reason = result.fallback_reason
        transaction.processing_duration_ms = result.duration_ms
        transaction.channel = result.channel

        await billing.record_transaction_usage(subscription, transaction, overage_fee)
        await db.commit()

        logger.info(
            f"STK Push accepted | ref={transaction.reference} "
            f"client={client.business_name} channel={result.channel} "
            f"fallback={result.fallback_triggered}"
        )

        return STKPushResponse(
            success=True,
            reference=transaction.reference,
            checkout_request_id=result.checkout_request_id,
            merchant_request_id=result.merchant_request_id,
            channel=result.channel,
            fallback_triggered=result.fallback_triggered,
            message=result.message,
            amount=payload.amount,
            phone_number=payload.phone_number,
            created_at=transaction.created_at.isoformat(),
        )

    except BridgeError as e:
        transaction.status = TransactionStatus.FAILED
        transaction.result_description = str(e)
        await db.commit()

        logger.error(
            f"STK Push failed | ref={transaction.reference} "
            f"client={client.business_name} error={e}"
        )

        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail={
                "message": str(e),
                "reference": transaction.reference,
                "retryable": e.retryable,
            },
        )

    except Exception as e:
        transaction.status = TransactionStatus.FAILED
        transaction.result_description = f"Internal error: {str(e)}"
        await db.commit()

        logger.exception(
            f"Unexpected error during STK Push | ref={transaction.reference} error={e}"
        )

        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="An unexpected error occurred. Our team has been notified.",
        )


@router.get("/status/{reference}", response_model=TransactionStatusResponse)
async def get_transaction_status(
    reference: str,
    db: AsyncSession = Depends(get_db),
    client_subscription: tuple[Client, Subscription] = Depends(resolve_client),
) -> TransactionStatusResponse:
    client, _ = client_subscription

    stmt = select(Transaction).where(
        Transaction.reference == reference,
        Transaction.client_id == client.id,
    )
    result = await db.execute(stmt)
    transaction = result.scalar_one_or_none()

    if not transaction:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Transaction {reference} not found",
        )

    return TransactionStatusResponse(
        reference=transaction.reference,
        status=transaction.status,
        channel=transaction.channel,
        amount=float(transaction.amount),
        phone_number=transaction.phone_number,
        account_reference=transaction.account_reference,
        mpesa_receipt_number=transaction.mpesa_receipt_number,
        fallback_triggered=transaction.fallback_triggered,
        retry_count=transaction.retry_count,
        processing_duration_ms=transaction.processing_duration_ms,
        created_at=transaction.created_at.isoformat(),
        completed_at=transaction.completed_at.isoformat() if transaction.completed_at else None,
    )


@router.post("/retry/{reference}", status_code=status.HTTP_202_ACCEPTED)
async def retry_transaction(
    reference: str,
    db: AsyncSession = Depends(get_db),
    client_subscription: tuple[Client, Subscription] = Depends(resolve_client),
) -> dict:
    client, _ = client_subscription

    stmt = select(Transaction).where(
        Transaction.reference == reference,
        Transaction.client_id == client.id,
    )
    result = await db.execute(stmt)
    transaction = result.scalar_one_or_none()

    if not transaction:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Transaction {reference} not found",
        )

    if not transaction.is_retryable():
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Transaction {reference} is not eligible for retry. "
                   f"Status: {transaction.status}, Attempts: {transaction.retry_count}/{transaction.max_retries}",
        )

    from services.retry_engine import RetryEngine, RetryExhaustedError
    retry_engine = RetryEngine(db)

    try:
        success = await retry_engine.retry_transaction(transaction)
        await db.commit()

        return {
            "message": "Retry initiated successfully" if success else "Retry attempted but failed",
            "reference": reference,
            "retry_count": transaction.retry_count,
            "status": transaction.status,
        }

    except RetryExhaustedError:
        await db.commit()
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Maximum retry attempts reached for transaction {reference}",
        )