# services/retry_engine.py
import asyncio
import logging
from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from models.client import Client
from models.transaction import Transaction, TransactionStatus
from services.mpesa_bridge import BridgeError, MpesaBridgeService

logger = logging.getLogger(__name__)
settings = get_settings()


class RetryExhaustedError(Exception):
    pass


class RetryEngine:
    def __init__(self, db: AsyncSession):
        self.db = db
        self.bridge = MpesaBridgeService(db)

    async def retry_transaction(self, transaction: Transaction) -> bool:
        if not transaction.is_retryable():
            logger.warning(
                f"Transaction not retryable | ref={transaction.reference} "
                f"status={transaction.status} retries={transaction.retry_count}"
            )
            return False

        client = await self._fetch_client(transaction.client_id)
        if not client:
            logger.error(
                f"Client not found for retry | ref={transaction.reference} "
                f"client_id={transaction.client_id}"
            )
            return False

        transaction.retry_count += 1
        transaction.status = TransactionStatus.RETRYING
        await self.db.flush()

        logger.info(
            f"Retrying transaction | ref={transaction.reference} "
            f"attempt={transaction.retry_count}/{transaction.max_retries}"
        )

        delay = self._compute_backoff(transaction.retry_count)
        await asyncio.sleep(delay)

        try:
            result = await self.bridge.initiate_stk_push(transaction, client)

            if result.success:
                transaction.checkout_request_id = result.checkout_request_id
                transaction.merchant_request_id = result.merchant_request_id
                transaction.fallback_triggered = result.fallback_triggered
                transaction.fallback_reason = result.fallback_reason
                transaction.processing_duration_ms = result.duration_ms
                transaction.channel = result.channel
                await self.db.flush()

                logger.info(
                    f"Retry succeeded | ref={transaction.reference} "
                    f"attempt={transaction.retry_count} channel={result.channel}"
                )
                return True

        except BridgeError as e:
            logger.warning(
                f"Retry attempt failed | ref={transaction.reference} "
                f"attempt={transaction.retry_count} error={e}"
            )

        if transaction.retry_count >= transaction.max_retries:
            transaction.status = TransactionStatus.FAILED
            await self.db.flush()
            logger.error(
                f"Retry exhausted | ref={transaction.reference} "
                f"total_attempts={transaction.retry_count}"
            )
            raise RetryExhaustedError(
                f"Transaction {transaction.reference} failed after "
                f"{transaction.retry_count} attempts"
            )

        transaction.status = TransactionStatus.FAILED
        await self.db.flush()
        return False

    async def retry_pending_transactions(self) -> dict:
        retried = 0
        succeeded = 0
        failed = 0

        stmt = select(Transaction).where(
            Transaction.status.in_([
                TransactionStatus.FAILED,
                TransactionStatus.TIMEOUT,
                TransactionStatus.RETRYING,
            ])
        ).where(
            Transaction.retry_count < Transaction.max_retries
        )

        result = await self.db.execute(stmt)
        transactions = result.scalars().all()

        logger.info(f"Retry sweep found {len(transactions)} eligible transactions")

        for transaction in transactions:
            retried += 1
            try:
                success = await self.retry_transaction(transaction)
                if success:
                    succeeded += 1
                else:
                    failed += 1
            except RetryExhaustedError:
                failed += 1
            except Exception as e:
                failed += 1
                logger.error(
                    f"Unexpected error during retry sweep | "
                    f"ref={transaction.reference} error={e}"
                )

        summary = {
            "retried": retried,
            "succeeded": succeeded,
            "failed": failed,
            "swept_at": datetime.utcnow().isoformat(),
        }

        logger.info(f"Retry sweep complete | {summary}")
        return summary

    async def schedule_retry(
        self,
        transaction: Transaction,
        delay_seconds: int = None,
    ) -> None:
        delay = delay_seconds or settings.retry_delay_seconds
        backoff = self._compute_backoff(transaction.retry_count + 1)
        total_delay = delay + backoff

        logger.info(
            f"Scheduling retry | ref={transaction.reference} "
            f"in={total_delay}s attempt={transaction.retry_count + 1}"
        )

        await asyncio.sleep(total_delay)
        await self.retry_transaction(transaction)

    def _compute_backoff(self, attempt: int) -> float:
        base = settings.retry_delay_seconds
        backoff = min(base * (2 ** (attempt - 1)), 60.0)
        logger.debug(f"Backoff computed | attempt={attempt} delay={backoff}s")
        return backoff

    async def _fetch_client(self, client_id: str) -> Client | None:
        stmt = select(Client).where(Client.id == client_id)
        result = await self.db.execute(stmt)
        return result.scalar_one_or_none()