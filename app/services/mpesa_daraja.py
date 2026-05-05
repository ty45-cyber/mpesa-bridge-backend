# services/mpesa_daraja.py
import base64
import logging
from datetime import datetime

import httpx

from config import get_settings

logger = logging.getLogger(__name__)
settings = get_settings()

DARAJA_BASE_URLS = {
    "sandbox": "https://sandbox.safaricom.co.ke",
    "production": "https://api.safaricom.co.ke",
}


class DarajaAuthError(Exception):
    pass


class DarajaAPIError(Exception):
    def __init__(self, message: str, status_code: int = None, response_body: dict = None):
        super().__init__(message)
        self.status_code = status_code
        self.response_body = response_body or {}


class DarajaTimeoutError(Exception):
    pass


class DarajaClient:
    def __init__(
        self,
        consumer_key: str,
        consumer_secret: str,
        shortcode: str,
        passkey: str,
        environment: str = "sandbox",
        callback_url: str = None,
    ):
        self.consumer_key = consumer_key
        self.consumer_secret = consumer_secret
        self.shortcode = shortcode
        self.passkey = passkey
        self.environment = environment
        self.callback_url = callback_url or settings.daraja_callback_url
        self.base_url = DARAJA_BASE_URLS.get(environment, DARAJA_BASE_URLS["sandbox"])
        self._access_token: str | None = None
        self._token_expires_at: datetime | None = None

    def _is_token_valid(self) -> bool:
        if not self._access_token or not self._token_expires_at:
            return False
        return datetime.utcnow() < self._token_expires_at

    async def _fetch_access_token(self) -> str:
        credentials = base64.b64encode(
            f"{self.consumer_key}:{self.consumer_secret}".encode()
        ).decode()

        try:
            async with httpx.AsyncClient(timeout=10.0) as client:
                response = await client.get(
                    f"{self.base_url}/oauth/v1/generate?grant_type=client_credentials",
                    headers={"Authorization": f"Basic {credentials}"},
                )

            if response.status_code != 200:
                raise DarajaAuthError(
                    f"Token fetch failed with status {response.status_code}: {response.text}"
                )

            data = response.json()
            self._access_token = data["access_token"]
            expires_in = int(data.get("expires_in", 3600))

            from datetime import timedelta
            self._token_expires_at = datetime.utcnow() + timedelta(seconds=expires_in - 60)

            logger.info("Daraja access token refreshed successfully")
            return self._access_token

        except httpx.TimeoutException:
            raise DarajaAuthError("Daraja token request timed out")
        except httpx.RequestError as e:
            raise DarajaAuthError(f"Daraja token request failed: {str(e)}")

    async def get_access_token(self) -> str:
        if self._is_token_valid():
            return self._access_token
        return await self._fetch_access_token()

    def _generate_password(self, timestamp: str) -> str:
        raw = f"{self.shortcode}{self.passkey}{timestamp}"
        return base64.b64encode(raw.encode()).decode()

    def _current_timestamp(self) -> str:
        return datetime.now().strftime("%Y%m%d%H%M%S")

    async def stk_push(
        self,
        phone_number: str,
        amount: float,
        account_reference: str,
        transaction_desc: str,
    ) -> dict:
        token = await self.get_access_token()
        timestamp = self._current_timestamp()
        password = self._generate_password(timestamp)

        normalized_phone = self._normalize_phone(phone_number)

        payload = {
            "BusinessShortCode": self.shortcode,
            "Password": password,
            "Timestamp": timestamp,
            "TransactionType": "CustomerPayBillOnline",
            "Amount": int(amount),
            "PartyA": normalized_phone,
            "PartyB": self.shortcode,
            "PhoneNumber": normalized_phone,
            "CallBackURL": self.callback_url,
            "AccountReference": account_reference[:12],
            "TransactionDesc": transaction_desc[:13],
        }

        try:
            async with httpx.AsyncClient(timeout=settings.transaction_timeout_seconds) as client:
                response = await client.post(
                    f"{self.base_url}/mpesa/stkpush/v1/processrequest",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                )

            data = response.json()

            if response.status_code != 200:
                raise DarajaAPIError(
                    f"STK Push failed: {data.get('errorMessage', 'Unknown error')}",
                    status_code=response.status_code,
                    response_body=data,
                )

            if data.get("ResponseCode") != "0":
                raise DarajaAPIError(
                    f"STK Push rejected: {data.get('ResponseDescription', 'Unknown')}",
                    status_code=response.status_code,
                    response_body=data,
                )

            logger.info(
                f"STK Push initiated | checkout_request_id={data.get('CheckoutRequestID')} "
                f"phone={normalized_phone} amount={amount}"
            )
            return data

        except httpx.TimeoutException:
            raise DarajaTimeoutError(
                f"STK Push timed out after {settings.transaction_timeout_seconds}s"
            )
        except httpx.RequestError as e:
            raise DarajaAPIError(f"STK Push request error: {str(e)}")

    async def stk_query(self, checkout_request_id: str) -> dict:
        token = await self.get_access_token()
        timestamp = self._current_timestamp()
        password = self._generate_password(timestamp)

        payload = {
            "BusinessShortCode": self.shortcode,
            "Password": password,
            "Timestamp": timestamp,
            "CheckoutRequestID": checkout_request_id,
        }

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                response = await client.post(
                    f"{self.base_url}/mpesa/stkpushquery/v1/query",
                    json=payload,
                    headers={
                        "Authorization": f"Bearer {token}",
                        "Content-Type": "application/json",
                    },
                )

            data = response.json()

            if response.status_code != 200:
                raise DarajaAPIError(
                    f"STK Query failed: {data.get('errorMessage', 'Unknown')}",
                    status_code=response.status_code,
                    response_body=data,
                )

            return data

        except httpx.TimeoutException:
            raise DarajaTimeoutError("STK Query timed out")
        except httpx.RequestError as e:
            raise DarajaAPIError(f"STK Query request error: {str(e)}")

    def _normalize_phone(self, phone: str) -> str:
        phone = phone.strip().replace(" ", "").replace("-", "")
        if phone.startswith("+"):
            phone = phone[1:]
        if phone.startswith("0"):
            phone = f"254{phone[1:]}"
        if not phone.startswith("254"):
            phone = f"254{phone}"
        return phone


def build_daraja_client(
    consumer_key: str,
    consumer_secret: str,
    shortcode: str,
    passkey: str,
    environment: str,
) -> DarajaClient:
    return DarajaClient(
        consumer_key=consumer_key,
        consumer_secret=consumer_secret,
        shortcode=shortcode,
        passkey=passkey,
        environment=environment,
    )


def build_platform_daraja_client() -> DarajaClient:
    return DarajaClient(
        consumer_key=settings.daraja_consumer_key,
        consumer_secret=settings.daraja_consumer_secret,
        shortcode=settings.daraja_shortcode,
        passkey=settings.daraja_passkey,
        environment=settings.daraja_environment,
        callback_url=settings.daraja_callback_url,
    )