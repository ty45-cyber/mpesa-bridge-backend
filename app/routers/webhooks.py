# routers/webhooks.py
import hashlib
import hmac
import json
import logging

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from database import get_db
from models.client import Client
from models.transaction import Transaction, TransactionStatus
from services.mpesa_bridge import MpesaBridgeService
from services.billing import BillingService

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/webhooks", tags=["Webhooks"])


# --- Helpers ---

def verify_mpesa_origin(request: Request) -> bool:
    allowed_ips = {
        "196.201.214.200",
        "196.201.214.206",
        "196.201.213.114",
        "196.201.214.207",
        "196.201.214.208",
        "196.201.213.44",
        "196.201.212.127",
        "196.201.212.138",
        "196.201.212.129",
        "196.201.212.136",
        "196.201.212.74",
        "196.201.212.69",
    }
    client_ip = request.client.host
    if client_ip not in allowed_ips:
        logger.warning(f"M-Pesa callback from unauthorized IP: {client_ip}")
        return False
    return True


def sign_webhook_payload(payload: dict, secret: str) -> str:
    body = json.dumps(payload, separators=(",", ":"), sort_keys=True)
    return hmac.new(secret.encode(), body.encode(), hashlib.sha256).hexdigest()


async def deliver_client_webhook(
    client: Client,
    transaction: Transaction,
    event: str,
) -> None:
    if not client.webhook_url:
        return

    payload = {
        "event": event,
        "reference": transaction.reference,
        "status": transaction.status,
        "amount": float(transaction.amount),
        "currency": transaction.currency,
        "phone_number": transaction.phone_number,
        "account_reference": transaction.account_reference,
        "mpesa_receipt_number": transaction.mpesa_receipt_number,
        "channel": transaction.channel,
        "fallback_triggered": transaction.fallback_triggered,
        "result_code": transaction.result_code,
        "result_description": transaction.result_description,
        "completed_at": transaction.completed_at.isoformat() if transaction.completed_at else None,
    }

    headers = {"Content-Type": "application/json"}

    if client.webhook_secret:
        headers["X-MpesaBridge-Signature"] = sign_webhook_payload(payload, client.webhook_secret)

    try:
        async with httpx.AsyncClient(timeout=10.0) as http_client:
            response = await http_client.post(
                client.webhook_url,
                json=payload,
                headers=headers,
            )

        transaction.webhook_delivered = response.status_code < 300
        transaction.webhook_attempts += 1
        transaction.webhook_response_code = response.status_code

        from datetime import datetime
        transaction.webhook_last_attempt = datetime.utcnow()

        logger.info(
            f"Webhook delivered | ref={transaction.reference} "
            f"url={client.webhook_url} status={response.status_code}"
        )

    except httpx.TimeoutException:
        transaction.webhook_attempts += 1
        logger.warning(
            f"Webhook delivery timed out | ref={transaction.reference} "
            f"url={client.webhook_url}"
        )

    except httpx.RequestError as e:
        transaction.webhook_attempts += 1
        logger.error(
            f"Webhook delivery failed | ref={transaction.reference} "
            f"url={client.webhook_url} error={e}"
        )


# --- Routes ---

@router.post("/mpesa/stk-callback")
async def mpesa_stk_callback(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    if not verify_mpesa_origin(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Unauthorized callback origin",
        )

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload",
        )

    logger.info(f"M-Pesa STK callback received: {json.dumps(body)}")

    stk_callback = body.get("Body", {}).get("stkCallback", {})
    checkout_request_id = stk_callback.get("CheckoutRequestID")
    result_code = str(stk_callback.get("ResultCode", ""))
    result_description = stk_callback.get("ResultDesc", "")

    if not checkout_request_id:
        logger.warning("STK callback missing CheckoutRequestID")
        return {"ResultCode": 0, "ResultDesc": "Accepted"}

    stmt = select(Transaction).where(
        Transaction.checkout_request_id == checkout_request_id
    )
    result = await db.execute(stmt)
    transaction = result.scalar_one_or_none()

    if not transaction:
        logger.warning(
            f"No transaction found for checkout_id={checkout_request_id}"
        )
        return {"ResultCode": 0, "ResultDesc": "Accepted"}

    mpesa_receipt_number = None
    if result_code == "0":
        callback_metadata = stk_callback.get("CallbackMetadata", {}).get("Item", [])
        for item in callback_metadata:
            if item.get("Name") == "MpesaReceiptNumber":
                mpesa_receipt_number = item.get("Value")
                break

    bridge = MpesaBridgeService(db)
    await bridge.handle_callback(
        checkout_request_id=checkout_request_id,
        result_code=result_code,
        result_description=result_description,
        mpesa_receipt_number=mpesa_receipt_number,
        transaction=transaction,
    )

    client_stmt = select(Client).where(Client.id == transaction.client_id)
    client_result = await db.execute(client_stmt)
    client = client_result.scalar_one_or_none()

    if client:
        event = "transaction.success" if result_code == "0" else "transaction.failed"
        await deliver_client_webhook(client, transaction, event)

    await db.commit()

    logger.info(
        f"STK callback processed | ref={transaction.reference} "
        f"result_code={result_code} receipt={mpesa_receipt_number}"
    )

    return {"ResultCode": 0, "ResultDesc": "Accepted"}


@router.post("/mpesa/billing-callback")
async def mpesa_billing_callback(
    request: Request,
    db: AsyncSession = Depends(get_db),
) -> dict:
    if not verify_mpesa_origin(request):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Unauthorized callback origin",
        )

    try:
        body = await request.json()
    except Exception:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Invalid JSON payload",
        )

    logger.info(f"Billing callback received: {json.dumps(body)}")

    stk_callback = body.get("Body", {}).get("stkCallback", {})
    checkout_request_id = stk_callback.get("CheckoutRequestID")
    result_code = str(stk_callback.get("ResultCode", ""))

    if not checkout_request_id:
        return {"ResultCode": 0, "ResultDesc": "Accepted"}

    billing = BillingService(db)
    subscription = await billing.confirm_subscription_payment(
        checkout_request_id=checkout_request_id,
        result_code=result_code,
    )

    await db.commit()

    if subscription:
        logger.info(
            f"Billing confirmed | subscription_id={subscription.id} "
            f"result_code={result_code}"
        )

    return {"ResultCode": 0, "ResultDesc": "Accepted"}


@router.post("/client/test")
async def test_client_webhook(
    request: Request,
    x_api_key: str = Header(..., alias="X-API-Key"),
    db: AsyncSession = Depends(get_db),
) -> dict:
    from middleware.auth import get_client_by_api_key
    client = await get_client_by_api_key(x_api_key, db)

    if not client.webhook_url:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="No webhook URL configured for this client",
        )

    test_payload = {
        "event": "webhook.test",
        "reference": "MPB-TEST-000000000000",
        "status": "success",
        "amount": 1.0,
        "currency": "KES",
        "phone_number": "254700000000",
        "account_reference": "TEST-REF",
        "mpesa_receipt_number": "TEST123456",
        "channel": "daraja",
        "fallback_triggered": False,
        "result_code": "0",
        "result_description": "The service request is processed successfully.",
        "completed_at": None,
    }

    headers = {"Content-Type": "application/json"}
    if client.webhook_secret:
        headers["X-MpesaBridge-Signature"] = sign_webhook_payload(
            test_payload, client.webhook_secret
        )

    try:
        async with httpx.AsyncClient(timeout=10.0) as http_client:
            response = await http_client.post(
                client.webhook_url,
                json=test_payload,
                headers=headers,
            )

        logger.info(
            f"Test webhook sent | client_id={client.id} "
            f"url={client.webhook_url} status={response.status_code}"
        )

        return {
            "delivered": response.status_code < 300,
            "webhook_url": client.webhook_url,
            "response_status": response.status_code,
            "message": "Test webhook delivered successfully" if response.status_code < 300 else "Webhook endpoint returned an error",
        }

    except httpx.TimeoutException:
        raise HTTPException(
            status_code=status.HTTP_504_GATEWAY_TIMEOUT,
            detail=f"Webhook endpoint timed out: {client.webhook_url}",
        )

    except httpx.RequestError as e:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Could not reach webhook endpoint: {str(e)}",
        )


