"""CardGozar (کارت‌گذر) P2P Payment Gateway Client.

Implements official REST API v1 for CardGozar (https://cardgozar.ir/docs/)
including payment creation, verification, public live polling, and HMAC-SHA256
webhook signature validation.
"""

import hashlib
import hmac
import ipaddress
import json
import logging
import ssl
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

_unverified_ssl_ctx = ssl.create_default_context()
_unverified_ssl_ctx.check_hostname = False
_unverified_ssl_ctx.verify_mode = ssl.CERT_NONE

try:
    import aiohttp
except ImportError:
    aiohttp = None

logger = logging.getLogger(__name__)


class CardGozarError(Exception):
    """Base exception for CardGozar API errors."""
    def __init__(self, message: str, status_code: int | None = None, response_data: dict | None = None):
        super().__init__(message)
        self.status_code = status_code
        self.response_data = response_data or {}


def is_cardgozar_paid(data: Any) -> bool:
    """Strictly evaluates whether CardGozar API response data indicates a paid invoice.

    Prevents false-positives where the HTTP envelope contains 'status': 'success'
    or 'status': 'ok' while 'is_paid' is False or not yet confirmed.
    """
    if not isinstance(data, dict):
        return False
    if data.get("is_paid") is True:
        return True
    if data.get("is_paid") is False:
        return False
    raw_status = str(data.get("status", "")).strip().lower()
    return raw_status in ("paid", "completed", "settled")


_LOCAL_HOSTNAMES = frozenset({
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
})

_BLOCKED_HOST_SUFFIXES = (
    ".local",
    ".localhost",
    ".internal",
    ".lan",
    ".home",
    ".localdomain",
    ".arpa",
    ".test",
    ".invalid",
    ".example",
)

_SSRF_CALLBACK_MARKERS = (
    "callback_url",
    "ssrf",
    "دامنه‌های محلی",
    "دامنههای محلی",
    "شبکه داخلی",
    "آی‌پی‌های خصوصی",
    "آیپیهای خصوصی",
)


def _is_public_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Returns True only if the IP address is globally routable (not private/local/reserved)."""
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        if not _is_public_ip(ip_obj.ipv4_mapped):
            return False
    return bool(
        ip_obj.is_global
        and not ip_obj.is_private
        and not ip_obj.is_loopback
        and not ip_obj.is_link_local
        and not ip_obj.is_multicast
        and not ip_obj.is_reserved
        and not ip_obj.is_unspecified
    )


def sanitize_callback_url(callback_url: str | None) -> str | None:
    """Validates and normalizes a CardGozar callback_url against anti-SSRF rules.

    Rejects non-http(s) schemes, localhost/internal hostnames, single-label
    hostnames, and private/loopback/link-local/reserved IP literals. Strips
    redundant default ports (:80 / :443) and ensures a trailing slash on the
    BananaBot CardGozar callback path to avoid 301 redirects (which CardGozar
    anti-SSRF webhook delivery does not follow).
    """
    if not callback_url:
        return None
    cb = str(callback_url).strip()
    if not cb:
        return None

    try:
        parsed = urllib.parse.urlparse(cb)
    except Exception:
        return None

    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.hostname:
        return None

    try:
        port = parsed.port
    except ValueError:
        return None

    host = parsed.hostname.strip().lower().rstrip(".")
    if not host or host in _LOCAL_HOSTNAMES or any(host.endswith(sfx) for sfx in _BLOCKED_HOST_SUFFIXES):
        return None

    try:
        ip_obj = ipaddress.ip_address(host)
    except ValueError:
        # Must be a multi-label domain name (rejects single-label internal hosts like "web" or "panel")
        if "." not in host:
            return None
        formatted_host = host
    else:
        if not _is_public_ip(ip_obj):
            return None
        formatted_host = f"[{ip_obj.compressed}]" if ip_obj.version == 6 else ip_obj.compressed

    # Omit redundant default ports so the final URL matches standard canonical endpoints
    if (scheme == "http" and port == 80) or (scheme == "https" and port == 443):
        port = None

    netloc = f"{formatted_host}:{port}" if port is not None else formatted_host
    if parsed.username:
        auth = urllib.parse.quote(parsed.username, safe="")
        if parsed.password:
            auth = f"{auth}:{urllib.parse.quote(parsed.password, safe='')}"
        netloc = f"{auth}@{netloc}"

    path = parsed.path or ""
    if path.rstrip("/").endswith("/api/payments/cardgozar/callback") and not path.endswith("/"):
        path = f"{path}/"

    return urllib.parse.urlunparse((scheme, netloc, path, parsed.params, parsed.query, ""))


def _is_callback_url_rejection(status: int, data: dict[str, Any], err_msg: str) -> bool:
    """Detects whether a 400 error from CardGozar was caused by callback_url validation/SSRF checks."""
    if status != 400:
        return False
    if isinstance(data, dict) and "callback_url" in data:
        return True

    parts = [err_msg]
    if isinstance(data, dict):
        for key in ("error", "detail", "message", "callback_url"):
            val = data.get(key)
            if val:
                parts.append(val if isinstance(val, str) else json.dumps(val, ensure_ascii=False))
    combined = " ".join(parts).lower()
    return any(marker in combined for marker in _SSRF_CALLBACK_MARKERS)



class CardGozarClient:
    DEFAULT_BASE_URL = "https://cardgozar.ir"

    def __init__(self, api_key: str, secret_key: str = "", base_url: str = DEFAULT_BASE_URL):
        self.api_key = (api_key or "").strip()
        self.secret_key = (secret_key or "").strip()
        self.base_url = (base_url or self.DEFAULT_BASE_URL).rstrip("/")

    def _create_session(self, timeout_secs: float = 15) -> "aiohttp.ClientSession":
        connector = aiohttp.TCPConnector(ssl=False)
        return aiohttp.ClientSession(
            connector=connector,
            trust_env=False,
            timeout=aiohttp.ClientTimeout(total=timeout_secs),
        )

    def _headers(self, with_auth: bool = True) -> dict[str, str]:
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "BananaBot-CardGozar/1.0",
        }
        if with_auth and self.api_key:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    async def create_payment(
        self,
        amount_rials: int | None = None,
        callback_url: str | None = None,
        order_id: str = "",
        description: str = "",
        timeout: int = 15,
        *,
        amount_toman: int | None = None,
    ) -> dict[str, Any]:
        """Creates a payment invoice on CardGozar.

        Args:
            amount_rials: Base amount in Rials (max 500,000,000 Rials).
            callback_url: Buyer return URL & webhook destination (optional).
            order_id: Merchant internal order/payment ID.
            description: Payment description displayed to the buyer.
            timeout: Request timeout in seconds.
            amount_toman: Base amount in Tomans (converted to Rials as amount_toman * 10).

        Returns:
            Dict containing order_token, tracking_code, payment_url, final_amount, etc.
        """
        if amount_rials is None:
            if amount_toman is not None:
                amount_rials = amount_toman * 10
            else:
                raise CardGozarError("مبلغ پرداخت مشخص نشده است.")

        if not self.api_key:
            raise CardGozarError("کلید API کارت‌گذر تنظیم نشده است.")

        amount_rials = int(amount_rials)
        if amount_rials <= 0:
            raise CardGozarError("مبلغ پرداخت باید بزرگ‌تر از صفر باشد.")
        if amount_rials < 10_000:
            raise CardGozarError("حداقل مبلغ قابل پرداخت در درگاه کارت‌گذر ۱,۰۰۰ تومان (۱۰,۰۰۰ ریال) است.")
        if amount_rials > 500_000_000:
            raise CardGozarError("حداکثر سقف مجاز پرداخت کارت‌به‌کارت ۵۰,۰۰۰,۰۰۰ تومان (۵۰۰,۰۰۰,۰۰۰ ریال) است.")

        url = f"{self.base_url}/api/v1/payments/create/"
        payload: dict[str, Any] = {
            "amount": amount_rials,
        }
        clean_cb = sanitize_callback_url(callback_url)
        if clean_cb:
            payload["callback_url"] = clean_cb
        elif callback_url and str(callback_url).strip():
            logger.warning(
                "Omitting local/private/invalid CardGozar callback_url (%s); using background polling instead.",
                str(callback_url).strip(),
            )
        if order_id:
            payload["order_id"] = str(order_id)[:100]
        if description:
            payload["description"] = description[:500]

        async def _post_create(
            session: "aiohttp.ClientSession", req_payload: dict[str, Any]
        ) -> tuple[int, dict[str, Any], str]:
            async with session.post(
                url,
                json=req_payload,
                headers=self._headers(with_auth=True),
            ) as resp:
                status = resp.status
                try:
                    data = await resp.json()
                    if not isinstance(data, dict):
                        data = {"error": str(data)}
                except Exception:
                    text = await resp.text()
                    if "<html" in text.lower() or "<!doctype" in text.lower():
                        logger.warning("CardGozar create returned HTML response (HTTP %s): %s", status, text[:300])
                        clean_err = f"پاسخ سرور درگاه نامعتبر بود (کد وضعیت: {status})"
                    else:
                        clean_err = text[:200]
                    data = {"error": clean_err}

                raw_err = data.get("error") or data.get("detail") or data.get("message") or ""
                if isinstance(raw_err, list):
                    err_msg = " ".join(str(item) for item in raw_err)
                elif isinstance(raw_err, dict):
                    err_msg = json.dumps(raw_err, ensure_ascii=False)
                else:
                    err_msg = str(raw_err)
                if "<html" in err_msg.lower() or "<!doctype" in err_msg.lower():
                    err_msg = f"پاسخ سرور درگاه نامعتبر بود (کد وضعیت: {status})"
                return status, data, err_msg

        async with self._create_session(timeout_secs=timeout) as session:
            try:
                status, data, err_msg = await _post_create(session, payload)
                if not (status in (200, 201) and (data.get("payment_url") or data.get("order_token"))):
                    if "callback_url" in payload and _is_callback_url_rejection(status, data, err_msg):
                        logger.warning(
                            "CardGozar rejected callback_url (%s); retrying order creation without callback_url "
                            "(polling & manual verification remain active): %s",
                            clean_cb,
                            err_msg or data,
                        )
                        retry_payload = {k: v for k, v in payload.items() if k != "callback_url"}
                        status, data, err_msg = await _post_create(session, retry_payload)

                order_tok = data.get("order_token")
                if status in (200, 201) and (data.get("payment_url") or order_tok):
                    if not data.get("payment_url") and order_tok:
                        data["payment_url"] = f"https://payments.cardgozar.ir/pay/{order_tok}"
                    logger.info(
                        "CardGozar order created: token=%s, final_amount=%s Rials",
                        data.get("order_token"),
                        data.get("final_amount"),
                    )
                    return data

                if status == 401:
                    err_msg = "کلید API کارت‌گذر نامعتبر است یا غیرفعال شده است."
                elif status == 403:
                    err_msg = err_msg or "درگاه کارت‌گذر به دلیل سقف بدهی معلق است. لطفاً کیف‌پول کارت‌گذر را شارژ کنید."
                elif status == 429:
                    err_msg = err_msg or "تعداد درخواست‌ها به درگاه کارت‌گذر بیش از حد مجاز است. لطفاً چند لحظه بعد دوباره تلاش کنید."
                elif not err_msg:
                    err_msg = f"خطا در ایجاد سفارش درگاه کارت‌گذر (کد وضعیت: {status})"

                raise CardGozarError(err_msg, status_code=status, response_data=data)

            except aiohttp.ClientError as exc:
                logger.error("Connection error to CardGozar create endpoint: %s", exc)
                raise CardGozarError(f"خطای ارتباط با سرور کارت‌گذر: {exc}") from exc

    async def verify_payment(self, order_token: str, timeout: int = 15) -> dict[str, Any]:
        """Queries and verifies payment completion with CardGozar API.

        Args:
            order_token: The order_token returned by create_payment.

        Returns:
            Dict containing is_paid (bool), ref_id, payer_card, amount, status, etc.
        """
        if not self.api_key:
            raise CardGozarError("کلید API کارت‌گذر تنظیم نشده است.")

        if not order_token:
            raise CardGozarError("شناسه سفارش (order_token) ارائه نشده است.")

        if not aiohttp:
            return self.verify_payment_sync(order_token, timeout)

        url = f"{self.base_url}/api/v1/payments/verify/{order_token}/"
        async with self._create_session(timeout_secs=timeout) as session:
            try:
                async with session.get(
                    url,
                    headers=self._headers(with_auth=True),
                ) as resp:
                    status = resp.status
                    try:
                        data = await resp.json()
                    except Exception:
                        text = await resp.text()
                        if "<html" in text.lower() or "<!doctype" in text.lower():
                            logger.warning("CardGozar verify returned HTML response (HTTP %s): %s", status, text[:300])
                            clean_err = f"پاسخ سرور درگاه نامعتبر بود (کد وضعیت: {status})"
                        else:
                            clean_err = text[:200]
                        data = {"error": clean_err}

                    if status == 200:
                        return data

                    err_msg = data.get("error") or data.get("detail") or f"خطا در استعلام تایید پرداخت ({status})"
                    if isinstance(err_msg, str) and ("<html" in err_msg.lower() or "<!doctype" in err_msg.lower()):
                        err_msg = f"خطا در استعلام تایید پرداخت ({status})"
                    raise CardGozarError(err_msg, status_code=status, response_data=data)

            except aiohttp.ClientError as exc:
                logger.error("Connection error to CardGozar verify endpoint: %s", exc)
                raise CardGozarError(f"خطای ارتباط در استعلام پرداخت: {exc}") from exc

    async def get_payment_status(self, order_token: str, timeout: int = 10) -> dict[str, Any]:
        """Queries live public status of an order without requiring API key.

        Returns:
            Dict containing is_paid, remaining_seconds, ref_id, etc.
        """
        if not order_token:
            raise CardGozarError("شناسه سفارش (order_token) ارائه نشده است.")

        if not aiohttp:
            return self.get_payment_status_sync(order_token, timeout)

        url = f"{self.base_url}/api/v1/payments/status/{order_token}/"
        async with self._create_session(timeout_secs=timeout) as session:
            try:
                async with session.get(
                    url,
                    headers=self._headers(with_auth=False),
                ) as resp:
                    if resp.status == 200:
                        return await resp.json()
                    return {"is_paid": False, "status": "UNKNOWN"}
            except Exception as exc:
                logger.debug("Live status check error for %s: %s", order_token, exc)
                return {"is_paid": False, "error": str(exc)}

    def verify_payment_sync(self, order_token: str, timeout: float = 10) -> dict[str, Any]:
        """Queries and verifies payment completion with CardGozar API synchronously.
        Uses Python's standard library (urllib.request) without requiring aiohttp.
        """
        if not self.api_key:
            raise CardGozarError("کلید API کارت‌گذر تنظیم نشده است.")

        if not order_token:
            raise CardGozarError("شناسه سفارش (order_token) ارائه نشده است.")

        url = f"{self.base_url}/api/v1/payments/verify/{order_token}/"
        headers = self._headers(with_auth=True)
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_unverified_ssl_ctx) as resp:
                status = resp.status
                try:
                    data = json.loads(resp.read().decode("utf-8"))
                except Exception:
                    data = {}

                if status == 200:
                    return data

                err_msg = data.get("error") or data.get("detail") or f"خطا در استعلام تایید پرداخت ({status})"
                if isinstance(err_msg, str) and ("<html" in err_msg.lower() or "<!doctype" in err_msg.lower()):
                    err_msg = f"خطا در استعلام تایید پرداخت ({status})"
                raise CardGozarError(err_msg, status_code=status, response_data=data)
        except urllib.error.HTTPError as exc:
            try:
                err_text = exc.read().decode("utf-8")
                err_data = json.loads(err_text)
            except Exception:
                err_data = {}
            err_msg = err_data.get("error") or err_data.get("detail") or f"خطا در استعلام ({exc.code})"
            if isinstance(err_msg, str) and ("<html" in err_msg.lower() or "<!doctype" in err_msg.lower()):
                err_msg = f"خطا در استعلام ({exc.code})"
            raise CardGozarError(err_msg, status_code=exc.code, response_data=err_data)
        except CardGozarError:
            raise
        except Exception as exc:
            logger.error("Sync connection error to CardGozar verify endpoint: %s", exc)
            raise CardGozarError(f"خطای ارتباط در استعلام پرداخت: {exc}") from exc

    def get_payment_status_sync(self, order_token: str, timeout: float = 10) -> dict[str, Any]:
        """Queries live public status of an order synchronously with urllib.request."""
        if not order_token:
            raise CardGozarError("شناسه سفارش (order_token) ارائه نشده است.")

        url = f"{self.base_url}/api/v1/payments/status/{order_token}/"
        headers = self._headers(with_auth=False)
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=timeout, context=_unverified_ssl_ctx) as resp:
                if resp.status == 200:
                    return json.loads(resp.read().decode("utf-8"))
                return {"is_paid": False, "status": "UNKNOWN"}
        except Exception as exc:
            logger.debug("Live sync status check error for %s: %s", order_token, exc)
            return {"is_paid": False, "error": str(exc)}

    def verify_webhook_signature(self, raw_body: bytes, signature_header: str) -> bool:
        """Verifies the HMAC-SHA256 signature sent with CardGozar webhook.

        Per CardGozar API v1 docs, X-CardGozar-Signature is computed using HMAC-SHA256
        with the merchant's active API key (secret_key is also checked as legacy fallback).

        Args:
            raw_body: Exact raw bytes of incoming POST request body.
            signature_header: Value of X-CardGozar-Signature header.

        Returns:
            True if valid, False otherwise.
        """
        candidate_keys = list(dict.fromkeys(k for k in (self.api_key, self.secret_key) if k))
        if not candidate_keys:
            logger.warning("CardGozar api_key/secret_key not configured; cannot verify signature.")
            return False

        sig_clean = (signature_header or "").strip()
        if not sig_clean:
            return False
        if sig_clean.lower().startswith("sha256="):
            sig_clean = sig_clean[7:].strip()

        for key in candidate_keys:
            computed = hmac.new(
                key.encode("utf-8"),
                raw_body,
                hashlib.sha256,
            ).hexdigest()
            if hmac.compare_digest(computed.lower(), sig_clean.lower()):
                return True

        return False

    async def test_connection(self) -> tuple[bool, str]:
        """Tests whether the API key is recognized and connection works."""
        if not self.api_key:
            return False, "کلید API وارد نشده است."

        # Call verify with a dummy token to test authentication
        url = f"{self.base_url}/api/v1/payments/verify/test_connection_ping/"
        async with self._create_session(timeout_secs=10) as session:
            try:
                async with session.get(
                    url,
                    headers=self._headers(with_auth=True),
                ) as resp:
                    if resp.status == 401:
                        return False, "کلید API نامعتبر است (کد ۴۰۱ Unauthorized)."
                    if resp.status in (200, 400, 404):
                        # 404 or 400 means authentication passed and server recognized the merchant key!
                        return True, "ارتباط با موفقیت برقرار شد و کلید API معتبر است."
                    if resp.status == 403:
                        return False, "درگاه به دلیل سقف بدهی معلق است (کد ۴۰۳ Forbidden)."
                    if resp.status == 429:
                        return False, "تعداد درخواست‌ها به سرور کارت‌گذر بیش از حد مجاز است (کد ۴۲۹)."
                    return False, f"پاسخ غیرمنتظره از سرور: کد {resp.status}"
            except Exception as exc:
                return False, f"خطا در برقراری ارتباط با سرور: {exc}"
