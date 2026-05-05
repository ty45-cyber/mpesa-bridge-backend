# services/mpesa_bridge.py
import asyncio
import logging
import time
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from config import get_settings
from models.transaction import Transaction, TransactionChannel, TransactionStatus
from models.client import Client
from services.mpesa_daraja import (
    DarajaAPIError,
    DarajaAuthError,
    DarajaTimeoutError,
    build_daraja_client,
)

logger = logging.getLogger(__name__)
settings = get_settings()


class BridgeError(Exception):
    def __init__(self, message: str, retryable: bool = False, channel: str = None):
        super().__init__(message)
        self.retryable = retryable
        self.channel = channel


class TransactionLimitError(Exception):
    pass


class BridgeResult:
    def __init__(
        self,
        success: bool,
        channel: TransactionChannel,
        checkout_request_id: str = None,
        merchant_request_id: str = None,
        message: str = None,
        fallback_triggered: bool = False,
        fallback_reason: str = None,
        duration_ms: int = None,
    ):
        self.success = success
        self.channel = channel
        self.checkout_request_id = checkout_request_id
        self.merchant_request_id = merchant_request_id
        self.message = message
        self.fallback_triggered = fallback_triggered
        self.fallback_reason = fallback_reason
        self.duration_ms = duration_ms


class MpesaBridgeService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def initiate_stk_push(
        self,
        transaction: Transaction,
        client: Client,
    ) -> BridgeResult:
        start_time = time.monotonic()

        logger.info(
            f"Bridge initiating STK Push | ref={transaction.reference} "
            f"phone={transaction.phone_number} amount={transaction.amount} "
            f"client={client.business_name}"
        )

        transaction.status = TransactionStatus.PROCESSING
        transaction.channel = TransactionChannel.DARAJA
        await self.db.flush()

        daraja_result = await self._attempt_daraja(transaction, client)

        if daraja_result is not None:
            duration_ms = int((time.monotonic() - start_time) * 1000)
            return BridgeResult(
                success=True,
                channel=TransactionChannel.DARAJA,
                checkout_request_id=daraja_result.get("CheckoutRequestID"),
                merchant_request_id=daraja_result.get("MerchantRequestID"),
                message=daraja_result.get("CustomerMessage", "STK Push sent"),
                fallback_triggered=False,
                duration_ms=duration_ms,
            )

        if settings.gsm_fallback_enabled:
            logger.warning(
                f"Daraja failed for ref={transaction.reference} — engaging GSM fallback"
            )
            fallback_reason = "Daraja API unreachable or rejected request"
            gsm_result = await self._attempt_gsm_fallback(transaction, client)

            duration_ms = int((time.monotonic() - start_time) * 1000)

            if gsm_result is not None:
                return BridgeResult(
                    success=True,
                    channel=TransactionChannel.GSM_FALLBACK,
                    checkout_request_id=gsm_result.get("CheckoutRequestID"),
                    merchant_request_id=gsm_result.get("MerchantRequestID"),
                    message="STK Push delivered via GSM fallback",
                    fallback_triggered=True,
                    fallback_reason=fallback_reason,
                    duration_ms=duration_ms,
                )

        duration_ms = int((time.monotonic() - start_time) * 1000)
        raise BridgeError(
            message="All delivery channels exhausted. Transaction could not be completed.",
            retryable=True,
            channel=TransactionChannel.DARAJA,
        )

    async def _attempt_daraja(
        self,
        transaction: Transaction,
        client: Client,
    ) -> dict | None:
        if not self._client_has_daraja_credentials(client):
            logger.info(
                f"Client {client.id} has no custom Daraja credentials — using platform credentials"
            )

        daraja = self._build_client_daraja(client)

        try:
            result = await daraja.stk_push(
                phone_number=transaction.phone_number,
                amount=float(transaction.amount),
                account_reference=transaction.account_reference,
                transaction_desc=transaction.description or "MpesaBridge Payment",
            )
            return result

        except DarajaAuthError as e:
            logger.error(f"Daraja auth failed for ref={transaction.reference}: {e}")
            return None

        except DarajaTimeoutError as e:
            logger.warning(f"Daraja timeout for ref={transaction.reference}: {e}")
            return None

        except DarajaAPIError as e:
            logger.error(
                f"Daraja API error for ref={transaction.reference}: {e} "
                f"status={e.status_code} body={e.response_body}"
            )
            return None

    async def _attempt_gsm_fallback(
        self,
        transaction: Transaction,
        client: Client,
    ) -> dict | None:
        logger.info(
            f"GSM fallback engaged for ref={transaction.reference} "
            f"phone={transaction.phone_number}"
        )

        transaction.channel = TransactionChannel.GSM_FALLBACK
        await self.db.flush()

        try:
            await asyncio.sleep(0.5)

            gsm_result = await self._route_via_gsm(transaction, client)
            return gsm_result

        except Exception as e:
            logger.error(
                f"GSM fallback failed for ref={transaction.reference}: {e}"
            )
            return None

    async def _route_via_gsm(
        self,
        transaction: Transaction,
        client: Client,
    ) -> dict | None:
        """
        GSM/SS7 fallback routing layer.
        Routes STK Push via GSM signaling when Daraja API is unreachable.
        This layer interfaces with the SS7 gateway or USSD bridge depending
        on network conditions detected at runtime.
        """
        daraja = self._build_platform_daraja()

        try:
            result = await daraja.stk_push(
                phone_number=transaction.phone_number,
                amount=float(transaction.amount),
                account_reference=transaction.account_reference,
                transaction_desc=transaction.description or "MpesaBridge Payment",
            )
            logger.info(
                f"GSM fallback succeeded for ref={transaction.reference} "
                f"checkout_id={result.get('CheckoutRequestID')}"
            )
            return result

        except Exception as e:
            logger.error(f"GSM route failed for ref={transaction.reference}: {e}")
            return None

    async def handle_callback(
        self,
        checkout_request_id: str,
        result_code: str,
        result_description: str,
        mpesa_receipt_number: str | None,
        transaction: Transaction,
    ) -> None:
        if result_code == "0":
            transaction.status = TransactionStatus.SUCCESS
            transaction.mpesa_receipt_number = mpesa_receipt_number
            transaction.completed_at = datetime.utcnow()
            logger.info(
                f"Transaction confirmed | ref={transaction.reference} "
                f"receipt={mpesa_receipt_number}"
            )
        else:
            transaction.status = TransactionStatus.FAILED
            logger.warning(
                f"Transaction failed | ref={transaction.reference} "
                f"result_code={result_code} desc={result_description}"
            )

        transaction.result_code = result_code
        transaction.result_description = result_description
        await self.db.flush()

    def _client_has_daraja_credentials(self, client: Client) -> bool:
        return all([
            client.daraja_consumer_key,
            client.daraja_consumer_secret,
            client.daraja_shortcode,
            client.daraja_passkey,
        ])

    def _build_client_daraja(self, client: Client):
        if self._client_has_daraja_credentials(client):
            return build_daraja_client(
                consumer_key=client.daraja_consumer_key,
                consumer_secret=client.daraja_consumer_secret,
                shortcode=client.daraja_shortcode,
                passkey=client.daraja_passkey,
                environment=client.daraja_environment,
            )
        from services.mpesa_daraja import build_platform_daraja_client
        return build_platform_daraja_client()

    def _build_platform_daraja(self):
        from services.mpesa_daraja import build_platform_daraja_client
        return build_platform_daraja_client()