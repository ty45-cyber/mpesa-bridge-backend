# routers/dashboard.py
import logging
from datetime import datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import func, select, and_
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from middleware.auth import get_current_client, require_admin
from models.client import Client
from models.subscription import Subscription, TIER_LIMITS
from models.transaction import Transaction, TransactionStatus, TransactionChannel
from models.user import User
from services.billing import BillingService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/dashboard", tags=["Dashboard"])


# --- Schemas ---

class SubscriptionInfo(BaseModel):
    tier: str
    status: str
    transactions_used: int
    monthly_limit: int
    remaining_transactions: int
    overage_count: int
    price_kes: float
    sla_uptime: float
    billing_cycle_start: str
    billing_cycle_end: str
    next_billing_at: str | None
    trial_ends_at: str | None


class DailyVolume(BaseModel):
    date: str
    total: int
    successful: int
    failed: int
    volume_kes: float


class ChannelBreakdown(BaseModel):
    daraja: int
    gsm_fallback: int
    ss7: int
    daraja_pct: float
    gsm_fallback_pct: float
    ss7_pct: float


class ClientDashboard(BaseModel):
    business_name: str
    api_key: str
    client_status: str
    subscription: SubscriptionInfo
    last_30_days: dict
    daily_volume: list[DailyVolume]
    channel_breakdown: ChannelBreakdown
    recent_transactions: list[dict]


class AdminOverview(BaseModel):
    total_clients: int
    active_clients: int
    trial_clients: int
    suspended_clients: int
    total_transactions_today: int
    total_transactions_month: int
    successful_transactions_month: int
    total_volume_kes_month: float
    platform_success_rate: float
    fallback_rate: float
    revenue_kes_month: float


# --- Helpers ---

def compute_channel_breakdown(transactions: list[Transaction]) -> ChannelBreakdown:
    total = len(transactions)
    daraja = sum(1 for tx in transactions if tx.channel == TransactionChannel.DARAJA)
    gsm = sum(1 for tx in transactions if tx.channel == TransactionChannel.GSM_FALLBACK)
    ss7 = sum(1 for tx in transactions if tx.channel == TransactionChannel.SS7)

    def pct(n): return round((n / total * 100), 2) if total > 0 else 0.0

    return ChannelBreakdown(
        daraja=daraja,
        gsm_fallback=gsm,
        ss7=ss7,
        daraja_pct=pct(daraja),
        gsm_fallback_pct=pct(gsm),
        ss7_pct=pct(ss7),
    )


def compute_daily_volume(transactions: list[Transaction], days: int = 30) -> list[DailyVolume]:
    now = datetime.utcnow()
    daily_map: dict[str, DailyVolume] = {}

    for i in range(days):
        day = (now - timedelta(days=i)).strftime("%Y-%m-%d")
        daily_map[day] = DailyVolume(
            date=day, total=0, successful=0, failed=0, volume_kes=0.0
        )

    for tx in transactions:
        day = tx.created_at.strftime("%Y-%m-%d")
        if day not in daily_map:
            continue
        entry = daily_map[day]
        entry.total += 1
        if tx.status == TransactionStatus.SUCCESS:
            entry.successful += 1
            entry.volume_kes += float(tx.amount)
        elif tx.status == TransactionStatus.FAILED:
            entry.failed += 1

    return sorted(daily_map.values(), key=lambda x: x.date)


# --- Routes ---

@router.get("/", response_model=ClientDashboard)
async def get_client_dashboard(
    db: AsyncSession = Depends(get_db),
    user_client: tuple[User, Client] = Depends(get_current_client),
) -> ClientDashboard:
    _, client = user_client

    stmt = select(Subscription).where(Subscription.client_id == client.id)
    result = await db.execute(stmt)
    subscription = result.scalar_one_or_none()

    if not subscription:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Subscription not found",
        )

    now = datetime.utcnow()
    month_ago = now - timedelta(days=30)

    tx_stmt = select(Transaction).where(
        and_(
            Transaction.client_id == client.id,
            Transaction.created_at >= month_ago,
        )
    ).order_by(Transaction.created_at.desc())

    tx_result = await db.execute(tx_stmt)
    transactions = tx_result.scalars().all()

    total = len(transactions)
    successful = sum(1 for tx in transactions if tx.status == TransactionStatus.SUCCESS)
    failed = sum(1 for tx in transactions if tx.status == TransactionStatus.FAILED)
    volume_kes = sum(float(tx.amount) for tx in transactions if tx.status == TransactionStatus.SUCCESS)
    fallback_count = sum(1 for tx in transactions if tx.fallback_triggered)

    success_rate = round((successful / total * 100), 2) if total > 0 else 0.0
    fallback_rate = round((fallback_count / total * 100), 2) if total > 0 else 0.0

    tier_config = TIER_LIMITS.get(subscription.tier, {})

    subscription_info = SubscriptionInfo(
        tier=subscription.tier,
        status=subscription.status,
        transactions_used=subscription.transactions_used,
        monthly_limit=subscription.monthly_transaction_limit,
        remaining_transactions=subscription.remaining_transactions(),
        overage_count=subscription.overage_count(),
        price_kes=float(subscription.price_kes),
        sla_uptime=tier_config.get("sla_uptime", 99.0),
        billing_cycle_start=subscription.billing_cycle_start.isoformat(),
        billing_cycle_end=subscription.billing_cycle_end.isoformat(),
        next_billing_at=subscription.next_billing_at.isoformat() if subscription.next_billing_at else None,
        trial_ends_at=subscription.trial_ends_at.isoformat() if subscription.trial_ends_at else None,
    )

    recent = [
        {
            "reference": tx.reference,
            "amount": float(tx.amount),
            "status": tx.status,
            "channel": tx.channel,
            "phone_number": tx.phone_number,
            "fallback_triggered": tx.fallback_triggered,
            "created_at": tx.created_at.isoformat(),
        }
        for tx in transactions[:10]
    ]

    return ClientDashboard(
        business_name=client.business_name,
        api_key=client.api_key,
        client_status=client.status,
        subscription=subscription_info,
        last_30_days={
            "total_transactions": total,
            "successful": successful,
            "failed": failed,
            "success_rate": success_rate,
            "total_volume_kes": volume_kes,
            "fallback_count": fallback_count,
            "fallback_rate": fallback_rate,
        },
        daily_volume=compute_daily_volume(transactions),
        channel_breakdown=compute_channel_breakdown(transactions),
        recent_transactions=recent,
    )


@router.get("/admin/overview", response_model=AdminOverview)
async def get_admin_overview(
    db: AsyncSession = Depends(get_db),
    admin: User = Depends(require_admin),
) -> AdminOverview:
    now = datetime.utcnow()
    today_start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    month_ago = now - timedelta(days=30)

    from models.client import Client as ClientModel
    from models.subscription import SubscriptionStatus

    clients_result = await db.execute(select(ClientModel))
    all_clients = clients_result.scalars().all()

    total_clients = len(all_clients)
    active_clients = sum(1 for c in all_clients if c.status == "active")
    suspended_clients = sum(1 for c in all_clients if c.status == "suspended")

    subs_result = await db.execute(select(Subscription))
    all_subs = subs_result.scalars().all()
    trial_clients = sum(1 for s in all_subs if s.status == SubscriptionStatus.TRIAL)

    today_tx_result = await db.execute(
        select(func.count(Transaction.id)).where(Transaction.created_at >= today_start)
    )
    total_transactions_today = today_tx_result.scalar_one()

    month_tx_stmt = select(Transaction).where(Transaction.created_at >= month_ago)
    month_tx_result = await db.execute(month_tx_stmt)
    month_transactions = month_tx_result.scalars().all()

    total_month = len(month_transactions)
    successful_month = sum(1 for tx in month_transactions if tx.status == TransactionStatus.SUCCESS)
    failed_month = sum(1 for tx in month_transactions if tx.status == TransactionStatus.FAILED)
    volume_kes = sum(
        float(tx.amount) for tx in month_transactions if tx.status == TransactionStatus.SUCCESS
    )
    fallback_count = sum(1 for tx in month_transactions if tx.fallback_triggered)

    success_rate = round((successful_month / total_month * 100), 2) if total_month > 0 else 0.0
    fallback_rate = round((fallback_count / total_month * 100), 2) if total_month > 0 else 0.0

    active_subs = [s for s in all_subs if s.status == SubscriptionStatus.ACTIVE]
    revenue_kes = sum(float(s.price_kes) for s in active_subs)

    return AdminOverview(
        total_clients=total_clients,
        active_clients=active_clients,
        trial_clients=trial_clients,
        suspended_clients=suspended_clients,
        total_transactions_today=total_transactions_today,
        total_transactions_month=total_month,
        successful_transactions_month=successful_month,
        total_volume_kes_month=volume_kes,
        platform_success_rate=success_rate,
        fallback_rate=fallback_rate,
        revenue_kes_month=revenue_kes,
    )