# services/billing.py
import logging
from datetime import datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from models.client import Client
from models.subscription import Subscription, SubscriptionStatus, SubscriptionTier, TIER_LIMITS
from models.transaction import Transaction
from services.mpesa_daraja import build_platform_daraja_client

logger = logging.getLogger(__name__)
settings = get_settings()


class BillingError(Exception):
    pass


class SubscriptionExpiredError(Exception):
    pass


class TransactionLimitExceededError(Exception):
    def __init__(self, message: str, overage_fee: float = 0.0):
        super().__init__(message)
        self.overage_fee = overage_fee


class BillingService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def create_trial_subscription(self, client: Client) -> Subscription:
        now = datetime.utcnow()
        trial_days = 14

        subscription = Subscription(
            client_id=client.id,
            tier=SubscriptionTier.STARTER,
            status=SubscriptionStatus.TRIAL,
            monthly_transaction_limit=TIER_LIMITS[SubscriptionTier.STARTER]["monthly_transactions"],
            price_kes=TIER_LIMITS[SubscriptionTier.STARTER]["price_kes"],
            overage_rate=TIER_LIMITS[SubscriptionTier.STARTER]["overage_rate"],
            billing_cycle_start=now,
            billing_cycle_end=now + timedelta(days=trial_days),
            trial_ends_at=now + timedelta(days=trial_days),
            next_billing_at=now + timedelta(days=trial_days),
        )

        self.db.add(subscription)
        await self.db.flush()

        logger.info(
            f"Trial subscription created | client_id={client.id} "
            f"trial_ends={subscription.trial_ends_at.date()}"
        )
        return subscription

    async def upgrade_subscription(
        self,
        client: Client,
        new_tier: SubscriptionTier,
    ) -> Subscription:
        subscription = await self._fetch_subscription(client.id)
        if not subscription:
            raise BillingError(f"No subscription found for client {client.id}")

        tier_config = TIER_LIMITS[new_tier]
        now = datetime.utcnow()

        subscription.tier = new_tier
        subscription.status = SubscriptionStatus.ACTIVE
        subscription.monthly_transaction_limit = tier_config["monthly_transactions"]
        subscription.price_kes = tier_config["price_kes"]
        subscription.overage_rate = tier_config["overage_rate"]
        subscription.billing_cycle_start = now
        subscription.billing_cycle_end = now + timedelta(days=30)
        subscription.next_billing_at = now + timedelta(days=30)
        subscription.transactions_used = 0

        await self.db.flush()

        logger.info(
            f"Subscription upgraded | client_id={client.id} "
            f"tier={new_tier} price_kes={tier_config['price_kes']}"
        )
        return subscription

    async def validate_transaction_allowance(
        self,
        client: Client,
        subscription: Subscription,
    ) -> tuple[bool, float]:
        if subscription.status == SubscriptionStatus.EXPIRED:
            raise SubscriptionExpiredError(
                f"Subscription expired for client {client.id}. Please renew to continue."
            )

        if subscription.status == SubscriptionStatus.CANCELLED:
            raise BillingError(
                f"Subscription cancelled for client {client.id}."
            )

        if subscription.billing_cycle_end < datetime.utcnow():
            await self._expire_subscription(subscription)
            raise SubscriptionExpiredError(
                f"Billing cycle ended for client {client.id}. Please renew."
            )

        if subscription.is_within_limit():
            return True, 0.0

        if subscription.tier == SubscriptionTier.SCALE:
            return True, 0.0

        overage_fee = float(subscription.price_kes) * float(subscription.overage_rate)

        logger.info(
            f"Overage transaction | client_id={client.id} "
            f"used={subscription.transactions_used} "
            f"limit={subscription.monthly_transaction_limit} "
            f"fee_kes={overage_fee}"
        )
        return True, overage_fee

    async def record_transaction_usage(
        self,
        subscription: Subscription,
        transaction: Transaction,
        overage_fee: float,
    ) -> None:
        subscription.transactions_used += 1

        if overage_fee > 0:
            transaction.is_overage = True
            transaction.overage_fee_kes = overage_fee

        await self.db.flush()

        logger.info(
            f"Usage recorded | subscription_id={subscription.id} "
            f"used={subscription.transactions_used} "
            f"limit={subscription.monthly_transaction_limit} "
            f"is_overage={transaction.is_overage}"
        )

    async def initiate_subscription_payment(
        self,
        client: Client,
        subscription: Subscription,
        phone_number: str,
    ) -> dict:
        daraja = build_platform_daraja_client()
        tier_config = TIER_LIMITS[subscription.tier]
        amount = tier_config["price_kes"]

        try:
            result = await daraja.stk_push(
                phone_number=phone_number,
                amount=amount,
                account_reference=f"SUB-{client.id[:8].upper()}",
                transaction_desc=f"MpesaBridge {subscription.tier.title()} Plan",
            )

            subscription.mpesa_checkout_request_id = result.get("CheckoutRequestID")
            await self.db.flush()

            logger.info(
                f"Subscription payment initiated | client_id={client.id} "
                f"amount_kes={amount} checkout_id={result.get('CheckoutRequestID')}"
            )
            return result

        except Exception as e:
            logger.error(
                f"Subscription payment failed | client_id={client.id} error={e}"
            )
            raise BillingError(f"Payment initiation failed: {str(e)}")

    async def confirm_subscription_payment(
        self,
        checkout_request_id: str,
        result_code: str,
    ) -> Subscription | None:
        stmt = select(Subscription).where(
            Subscription.mpesa_checkout_request_id == checkout_request_id
        )
        result = await self.db.execute(stmt)
        subscription = result.scalar_one_or_none()

        if not subscription:
            logger.warning(
                f"No subscription found for checkout_id={checkout_request_id}"
            )
            return None

        if result_code == "0":
            now = datetime.utcnow()
            subscription.status = SubscriptionStatus.ACTIVE
            subscription.last_billed_at = now
            subscription.billing_cycle_start = now
            subscription.billing_cycle_end = now + timedelta(days=30)
            subscription.next_billing_at = now + timedelta(days=30)
            subscription.transactions_used = 0
            await self.db.flush()

            logger.info(
                f"Subscription payment confirmed | subscription_id={subscription.id} "
                f"next_billing={subscription.next_billing_at.date()}"
            )
        else:
            logger.warning(
                f"Subscription payment failed | subscription_id={subscription.id} "
                f"result_code={result_code}"
            )

        return subscription

    async def reset_billing_cycle(self, subscription: Subscription) -> None:
        now = datetime.utcnow()
        subscription.transactions_used = 0
        subscription.billing_cycle_start = now
        subscription.billing_cycle_end = now + timedelta(days=30)
        subscription.next_billing_at = now + timedelta(days=30)
        await self.db.flush()

        logger.info(
            f"Billing cycle reset | subscription_id={subscription.id} "
            f"next_cycle_end={subscription.billing_cycle_end.date()}"
        )

    async def get_usage_summary(self, client: Client) -> dict:
        subscription = await self._fetch_subscription(client.id)
        if not subscription:
            raise BillingError(f"No subscription found for client {client.id}")

        remaining = subscription.remaining_transactions()
        overage = subscription.overage_count()
        tier_config = TIER_LIMITS[subscription.tier]

        return {
            "client_id": client.id,
            "business_name": client.business_name,
            "tier": subscription.tier,
            "status": subscription.status,
            "transactions_used": subscription.transactions_used,
            "monthly_limit": subscription.monthly_transaction_limit,
            "remaining_transactions": remaining,
            "overage_count": overage,
            "overage_fee_kes": overage * float(subscription.overage_rate) * float(subscription.price_kes),
            "billing_cycle_start": subscription.billing_cycle_start.isoformat(),
            "billing_cycle_end": subscription.billing_cycle_end.isoformat(),
            "next_billing_at": subscription.next_billing_at.isoformat() if subscription.next_billing_at else None,
            "price_kes": float(subscription.price_kes),
            "sla_uptime": tier_config["sla_uptime"],
        }

    async def _fetch_subscription(self, client_id: str) -> Subscription | None:
        stmt = select(Subscription).where(Subscription.client_id == client_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()

    async def _expire_subscription(self, subscription: Subscription) -> None:
        subscription.status = SubscriptionStatus.EXPIRED
        await self.db.flush()
        logger.warning(
            f"Subscription expired | subscription_id={subscription.id} "
            f"client_id={subscription.client_id}"
        )