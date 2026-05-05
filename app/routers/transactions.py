# routers/transactions.py
import logging
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel
from sqlalchemy import func, select, and_
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from middleware.auth import get_current_client, get_current_user, require_admin
from models.client import Client
from models.transaction import Transaction, TransactionStatus, TransactionChannel
from models.user import User

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/transactions", tags=["Transactions"])


# --- Schemas ---

class TransactionSummary(BaseModel):
    reference: str
    status: str
    channel: str
    amount: float
    phone_number: str
    account_reference: str
    description: str | None
    mpesa_receipt_number: str | None
    fallback_triggered: bool
    is_overage: bool
    overage_fee_kes: float
    retry_count: int
    processing_duration_ms: int | None
    created_at: str
    completed_at: str | None


class PaginatedTransactions(BaseModel):
    total: int
    page: int
    page_size: int
    total_pages: int
    transactions: list[TransactionSummary]


class TransactionStats(BaseModel):
    total_transactions: int
    successful: int
    failed: int
    pending: int
    retrying: int
    success_rate: float
    total_volume_kes: float
    fallback_count: int
    fallback_rate: float
    average_duration_ms: float | None
    period_start: str
    period_end: str


# --- Helpers ---

def serialize_transaction(tx: Transaction) -> TransactionSummary:
    return TransactionSummary(
        reference=tx.reference,
        status=tx.status,
        channel=tx.channel,
        amount=float(tx.amount),
        phone_number=tx.phone_number,
        account_reference=tx.account_reference,
        description=tx.description,
        mpesa_receipt_number=tx.mpesa_receipt_number,
        fallback_triggered=tx.fallback_triggered,
        is_overage=tx.is_overage,
        overage_fee_kes=float(tx.overage_fee_kes),
        retry_count=tx.retry_count,
        processing_duration_ms=tx.processing_duration_ms,
        created_at=tx.created_at.isoformat(),
        completed_at=tx.completed_at.isoformat() if tx.completed_at else None,
    )


# --- Routes ---

@router.get("/", response_model=PaginatedTransactions)
async def list_transactions(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    status_filter: str | None = Query(default=None, alias="status"),
    channel_filter: str | None = Query(default=None, alias="channel"),
    from_date: datetime | None = Query(default=None),
    to_date: datetime | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    user_client: tuple[User, Client] = Depends(get_current_client),
) -> PaginatedTransactions:
    _, client = user_client

    filters = [Transaction.client_id == client.id]

    if status_filter:
        if status_filter not in [s.value for s in TransactionStatus]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid status filter. Valid values: {[s.value for s in TransactionStatus]}",
            )
        filters.append(Transaction.status == status_filter)

    if channel_filter:
        if channel_filter not in [c.value for c in TransactionChannel]:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Invalid channel filter. Valid values: {[c.value for c in TransactionChannel]}",
            )
        filters.append(Transaction.channel == channel_filter)

    if from_date:
        filters.append(Transaction.created_at >= from_date)

    if to_date:
        filters.append(Transaction.created_at <= to_date)

    count_stmt = select(func.count(Transaction.id)).where(and_(*filters))
    count_result = await db.execute(count_stmt)
    total = count_result.scalar_one()

    offset = (page - 1) * page_size
    stmt = (
        select(Transaction)
        .where(and_(*filters))
        .order_by(Transaction.created_at.desc())
        .offset(offset)
        .limit(page_size)
    )
    result = await db.execute(stmt)
    transactions = result.scalars().all()

    total_pages = max(1, -(-total // page_size))

    return PaginatedTransactions(
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
        transactions=[serialize_transaction(tx) for tx in transactions],
    )


@router.get("/stats", response_model=TransactionStats)
async def get_transaction_stats(
    period: Literal["today", "week", "month", "all"] = Query(default="month"),
    db: AsyncSession = Depends(get_db),
    user_client: tuple[User, Client] = Depends(get_current_client),
) -> TransactionStats:
    _, client = user_client

    now = datetime.utcnow()
    period_map = {
        "today": now - timedelta(days=1),
        "week": now - timedelta(weeks=1),
        "month": now - timedelta(days=30),
        "all": None,
    }
    period_start = period_map[period]

    filters = [Transaction.client_id == client.id]
    if period_start:
        filters.append(Transaction.created_at >= period_start)

    stmt = select(Transaction).where(and_(*filters))
    result = await db.execute(stmt)
    transactions = result.scalars().all()

    total = len(transactions)
    successful = sum(1 for tx in transactions if tx.status == TransactionStatus.SUCCESS)
    failed = sum(1 for tx in transactions if tx.status == TransactionStatus.FAILED)
    pending = sum(1 for tx in transactions if tx.status == TransactionStatus.PENDING)
    retrying = sum(1 for tx in transactions if tx.status == TransactionStatus.RETRYING)
    fallback_count = sum(1 for tx in transactions if tx.fallback_triggered)
    total_volume = sum(float(tx.amount) for tx in transactions if tx.status == TransactionStatus.SUCCESS)

    durations = [tx.processing_duration_ms for tx in transactions if tx.processing_duration_ms]
    avg_duration = sum(durations) / len(durations) if durations else None

    success_rate = round((successful / total * 100), 2) if total > 0 else 0.0
    fallback_rate = round((fallback_count / total * 100), 2) if total > 0 else 0.0

    return TransactionStats(
        total_transactions=total,
        successful=successful,
        failed=failed,
        pending=pending,
        retrying=retrying,
        success_rate=success_rate,
        total_volume_kes=total_volume,
        fallback_count=fallback_count,
        fallback_rate=fallback_rate,
        average_duration_ms=avg_duration,
        period_start=period_start.isoformat() if period_start else "all-time",
        period_end=now.isoformat(),
    )


@router.get("/{reference}", response_model=TransactionSummary)
async def get_transaction(
    reference: str,
    db: AsyncSession = Depends(get_db),
    user_client: tuple[User, Client] = Depends(get_current_client),
) -> TransactionSummary:
    _, client = user_client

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

    return serialize_transaction(transaction)


@router.get("/admin/all", response_model=PaginatedTransactions)
async def admin_list_all_transactions(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=50, ge=1, le=100),
    client_id: str | None = Query(default=None),
    status_filter: str | None = Query(default=None, alias="status"),
    from_date: datetime | None = Query(default=None),
    to_date: datetime | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> PaginatedTransactions:
    filters = []

    if client_id:
        filters.append(Transaction.client_id == client_id)

    if status_filter:
        filters.append(Transaction.status == status_filter)

    if from_date:
        filters.append(Transaction.created_at >= from_date)

    if to_date:
        filters.append(Transaction.created_at <= to_date)

    count_stmt = select(func.count(Transaction.id))
    if filters:
        count_stmt = count_stmt.where(and_(*filters))

    count_result = await db.execute(count_stmt)
    total = count_result.scalar_one()

    offset = (page - 1) * page_size
    stmt = select(Transaction).order_by(Transaction.created_at.desc()).offset(offset).limit(page_size)
    if filters:
        stmt = stmt.where(and_(*filters))

    result = await db.execute(stmt)
    transactions = result.scalars().all()

    total_pages = max(1, -(-total // page_size))

    return PaginatedTransactions(
        total=total,
        page=page,
        page_size=page_size,
        total_pages=total_pages,
        transactions=[serialize_transaction(tx) for tx in transactions],
    )