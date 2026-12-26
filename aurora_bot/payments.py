"""Documented payment adapters. Never use button clicks as proof of payment."""
from __future__ import annotations

import base64
import asyncio
from collections.abc import Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import logging
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile
from typing import Any, Literal, Protocol
from urllib.parse import parse_qsl, quote, urlsplit
from weakref import WeakKeyDictionary, WeakValueDictionary

import aiohttp

from .config import Config
from .db import in_seconds, now
from .service import EXTERNAL_INVOICE_TTL_SECONDS, Shop, ShopError

log = logging.getLogger(__name__)


class GatewayError(Exception):
    pass


class GatewayUnavailable(GatewayError):
    """The provider may have received the request even though its reply failed."""

    def __init__(self, message: str = '', *, retry_after: int | None = None):
        super().__init__(message)
        self.retry_after = retry_after


class BankWebhookUnauthorized(GatewayError):
    """The configured provider's webhook authentication failed."""


@dataclass(frozen=True)
class BankInvoice:
    order_id: str
    external_id: str
    amount_minor: int
    currency: str
    status: Literal['pending', 'paid', 'expired', 'refunded']
    payment_url: str | None = None
    expires_at: str | None = None
    paid_at: datetime | None = None


@dataclass(frozen=True)
class BankWebhook:
    order_id: str | None
    external_id: str
    status: Literal['pending', 'paid', 'expired', 'refunded']


class BankCheckoutAdapter(Protocol):
    """Normalize a chosen provider's RUB invoices and authenticate its callbacks."""

    provider: str
    checkout_enabled: bool
    retries_creation: bool

    async def create_invoice(self, order: dict) -> BankInvoice:
        """Create a checkout; use the local order ID as the idempotency key when retryable."""
        ...

    async def lookup_invoice(self, order: dict, *, webhook_invoice_id: str | None = None) -> BankInvoice | None:
        """Fetch provider state by stored invoice ID, webhook ID, or local order reference."""
        ...

    def authenticate_webhook(self, body: bytes, headers: Mapping[str, str]) -> BankWebhook | None:
        """Verify provider credentials before parsing. Raise on failure; None for ignored events."""
        ...


_HTTP_SESSIONS: WeakKeyDictionary[asyncio.AbstractEventLoop, aiohttp.ClientSession] = WeakKeyDictionary()


@asynccontextmanager
async def _http_session(timeout: aiohttp.ClientTimeout):
    if not getattr(aiohttp.ClientSession, '__module__', '').startswith('aiohttp'):
        async with aiohttp.ClientSession(timeout=timeout) as mocked_session:
            yield mocked_session
        return
    loop = asyncio.get_running_loop()
    session = _HTTP_SESSIONS.get(loop)
    if session is None or session.closed:
        session = aiohttp.ClientSession(timeout=timeout)
        _HTTP_SESSIONS[loop] = session
    yield session


async def close_http_sessions() -> None:
    for loop, session in list(_HTTP_SESSIONS.items()):
        _HTTP_SESSIONS.pop(loop, None)
        if not session.closed and not loop.is_closed():
            await session.close()


async def _json_post(url: str, payload: dict, *, headers: dict | None = None,
                     raw: bytes | None = None) -> dict:
    timeout = aiohttp.ClientTimeout(total=20)
    async with _http_session(timeout) as session:
        async with session.post(url, data=raw if raw is not None else None if payload is None else json.dumps(payload, ensure_ascii=False),
                                headers={'Content-Type':'application/json', **(headers or {})},
                                allow_redirects=False) as response:
            if response.status != 200:
                log.warning('Payment API error HTTP %s', response.status)
                error = GatewayUnavailable if response.status in (408, 429) or response.status >= 500 else GatewayError
                raise error(f'Платёжный сервис вернул HTTP {response.status}')
            try:
                data = await response.json(content_type=None)
            except (ValueError, UnicodeError) as exc:
                raise GatewayUnavailable('Платёжный сервис вернул некорректный JSON') from exc
            if not isinstance(data, dict):
                raise GatewayUnavailable('Неправильный формат ответа платёжного сервиса')
            return data


def rub_match(amount: Any, rub: int) -> bool:
    try:
        return Decimal(str(amount)) == Decimal(rub)
    except (InvalidOperation, ValueError, TypeError):
        return False


def invoice_identifier(external_id: Any) -> str:
    if isinstance(external_id, bool) or not isinstance(external_id, (str, int)) or not str(external_id).strip():
        raise GatewayError('Платёжный сервис не вернул номер счёта')
    return str(external_id)


def invoice_destination(external_id: Any, url: Any) -> tuple[str, str]:
    """Reject missing identifiers and unusable checkout URLs before saving an invoice."""
    identifier = invoice_identifier(external_id)
    try:
        parsed = urlsplit(url) if isinstance(url, str) else None
        valid = (parsed and parsed.scheme == 'https' and parsed.hostname
                 and parsed.username is None and parsed.password is None
                 and (parsed.port is None or parsed.port > 0)
                 and not any(c.isspace() for c in url))
    except ValueError:
        valid = False
    if not valid:
        raise GatewayError('Платёжный сервис не вернул безопасную ссылку на счёт')
    return identifier, url


def _parse_provider_expiry(value: Any) -> str | None:
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if value <= 0:
            return None
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc).isoformat(timespec='seconds')
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    if raw.endswith(('Z', 'z')):
        raw = raw[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(raw)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).isoformat(timespec='seconds')
    except (OverflowError, ValueError):
        return None


def _extract_provider_invoice_expiry(entry: dict, *, fallback_ttl: int = EXTERNAL_INVOICE_TTL_SECONDS) -> str | None:
    if not isinstance(entry, dict):
        return None
    direct = _parse_provider_expiry(
        entry.get('expiration_date') or entry.get('expired_at') or entry.get('expires_at')
    )
    if direct:
        return direct
    created = _parse_provider_expiry(entry.get('created_at'))
    if not created:
        return None
    try:
        return (datetime.fromisoformat(created) + timedelta(seconds=fallback_ttl)).isoformat(timespec='seconds')
    except (OverflowError, ValueError):
        return None


_GATEWAY_TERMINAL_UNPAID = frozenset({'expired', 'cancel', 'canceled', 'cancelled', 'failed', 'rejected', 'error'})


def _record_created_expiry(cache: dict[str, str], order_id: str, raw_expiry: Any) -> None:
    if len(cache) > 512:
        cache.clear()
    cache[order_id] = _parse_provider_expiry(raw_expiry) or in_seconds(EXTERNAL_INVOICE_TTL_SECONDS)


class CryptoPay:
    def __init__(self, config: Config):
        self.token = config.cryptopay_token
        self.testnet = config.cryptopay_testnet
        self.endpoint = 'https://testnet-pay.crypt.bot/api' if self.testnet else 'https://pay.crypt.bot/api'
        self._created_expires_at: dict[str, str] = {}

    async def check_connection(self):
        if not isinstance(await asyncio.wait_for(self.api('getMe', {}), timeout=8), dict):
            raise GatewayError('Некорректный ответ Crypto Pay')

    async def api(self, method: str, data: dict) -> dict:
        if not self.token:
            raise GatewayError('Crypto Pay не настроен')
        response = await _json_post(f'{self.endpoint}/{method}', data,
                                    headers={'Crypto-Pay-API-Token': self.token})
        if response.get('ok') is not True or not isinstance(response.get('result'), (dict, list)):
            raise GatewayError('Crypto Pay отклонил запрос')
        return response['result']

    async def create(self, order: dict) -> tuple[str, str]:
        data = await self.api('createInvoice', {
            'currency_type': 'fiat', 'fiat': 'RUB', 'amount': str(order['amount_rub']),
            'payload': order['id'], 'description': order['title'][:100],
            'expires_in': EXTERNAL_INVOICE_TTL_SECONDS,
        })
        if not isinstance(data, dict) or not self.matches(order, data):
            raise GatewayUnavailable('Crypto Pay вернул данные другого счёта или суммы')
        try:
            external_id, url = self.destination(data)
        except GatewayError as exc:
            raise GatewayUnavailable(str(exc)) from exc
        expiry = now() if data.get('status') == 'expired' else data.get('expiration_date')
        _record_created_expiry(self._created_expires_at, order['id'], expiry)
        return external_id, url

    @staticmethod
    def checkout_url(data: dict) -> str | None:
        return data.get('bot_invoice_url') or data.get('mini_app_invoice_url') or data.get('web_app_invoice_url')

    @staticmethod
    def destination(data: dict) -> tuple[str, str]:
        return invoice_destination(data.get('invoice_id'), CryptoPay.checkout_url(data))

    def verify_webhook(self, body: bytes, signature: str) -> bool:
        if not self.token or not re.fullmatch(r'[0-9a-fA-F]{64}', signature):
            return False
        key = hashlib.sha256(self.token.encode('utf8')).digest()
        expected = hmac.new(key, body, hashlib.sha256).hexdigest()
        return hmac.compare_digest(signature.lower(), expected)

    @staticmethod
    def matches(order: dict, entry: dict) -> bool:
        return (entry.get('payload') == order['id'] and entry.get('currency_type') == 'fiat'
                and entry.get('fiat') == 'RUB' and rub_match(entry.get('amount'), order['amount_rub']))

    async def status(self, order: dict) -> bool:
        return bool(await self.paid_invoice(order))

    async def fetch_invoice(self, order: dict) -> dict | None:
        """Return matching provider invoice regardless of status (active, paid, expired)."""
        items = await self.invoices({'invoice_ids': order['external_id']})
        for entry in items:
            if (isinstance(entry, dict) and str(entry.get('invoice_id')) == order['external_id']
                    and self.matches(order, entry)):
                return entry
        return None

    async def paid_invoice(self, order: dict) -> dict | None:
        """Return verified payment evidence, including the provider's payment date."""
        entry = await self.fetch_invoice(order)
        return entry if (entry and entry.get('status') == 'paid') else None

    async def invoices(self, filters: dict) -> list:
        result = await self.api('getInvoices', filters)
        items = result.get('items', []) if isinstance(result, dict) else result
        if not isinstance(items, list):
            raise GatewayError('Crypto Pay вернул некорректный список счетов')
        return items


class Gateway2328:
    URL = 'https://api.2328.io/api'

    def __init__(self, config: Config):
        self.project = config.project_2328
        self.secret = config.key_2328
        self.callback = config.public_base_url + '/webhooks/2328'
        self.custom_url = config.gateway_2328_url.rstrip('/')
        self._created_expires_at: dict[str, str] = {}

    @staticmethod
    def signature(payload: dict, secret: str) -> str:
        packed = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf8')
        encoded = base64.b64encode(packed)
        return hmac.new(secret.encode('utf8'), encoded, hashlib.sha256).hexdigest()

    def verify_webhook(self, payload: dict) -> bool:
        supplied = payload.get('sign')
        if not isinstance(supplied, str) or not re.fullmatch(r'[0-9a-fA-F]{64}', supplied) or not self.secret:
            return False
        body = {k:v for k,v in payload.items() if k != 'sign'}
        expected = self.signature(body, self.secret)
        return hmac.compare_digest(supplied.lower(), expected)

    async def api(self, method: str, payload: dict) -> dict:
        if not self.project or not self.secret:
            raise GatewayError('2328 не настроен')
        packed = json.dumps(payload, ensure_ascii=False, separators=(',', ':')).encode('utf8')
        base_url = self.custom_url or self.URL.rstrip('/')
        data = await _json_post(f'{base_url}/{method}', payload, raw=packed, headers={
            'project': self.project,
            'sign': self.signature(payload, self.secret),
            'User-Agent': 'AuroraAccessBot/1.0',
        })
        if type(data.get('state')) is not int or data['state'] != 0 or not isinstance(data.get('result'), dict):
            raise GatewayError('2328 отклонил запрос')
        return data['result']

    async def create(self, order: dict) -> tuple[str, str]:
        data = await self.api('v1/payment', {
            'amount': f"{order['amount_rub']}.00", 'currency': 'RUB',
            'order_id': order['id'], 'description': order['title'][:100],
            'url_callback': self.callback, 'ttl_seconds': EXTERNAL_INVOICE_TTL_SECONDS,
        })
        if data.get('order_id') != order['id'] or not rub_match(data.get('amount'), order['amount_rub']) or data.get('currency') != 'RUB':
            raise GatewayError('Несоответствие данных выставленного счёта')
        external_id, url = invoice_destination(data.get('uuid'), data.get('url'))
        raw_expiry = (now() if data.get('payment_status') in _GATEWAY_TERMINAL_UNPAID else
                      data.get('expiration_date') or data.get('expired_at') or data.get('expires_at'))
        _record_created_expiry(self._created_expires_at, order['id'], raw_expiry)
        return external_id, url

    async def info(self, order: dict):
        data = await self.api('v1/payment/info', {'order_id':order['id']})
        if (data.get('order_id') != order['id'] or
            not rub_match(data.get('amount'), order['amount_rub']) or
            data.get('currency') != 'RUB'):
            raise GatewayError('Ответ другого заказа, валюты или суммы')
        if order['external_id'] and str(data.get('uuid')) != order['external_id']:
            raise GatewayError('Неверный внешний ID')
        return data

    def valid_payment_webhook(self, order: dict, data: dict) -> bool:
        try:
            identifier = invoice_identifier(data.get('uuid'))
        except GatewayError:
            return False
        return (self.verify_webhook(data) and order.get('provider') == '2328' and
                order.get('external_id') in ('', identifier) and
                data.get('order_id') == order.get('id') and
                data.get('currency') == 'RUB' and
                rub_match(data.get('amount'), order.get('amount_rub', -1)) and
                data.get('payment_status') in ('paid', 'overpaid', 'refund_process', 'refund_fail', 'refund_paid'))


_CACTUSPAY_EXPIRED = frozenset({'CANCEL', 'CANCELED', 'CANCELLED', 'EXPIRED', 'FAIL', 'FAILED', 'REJECT', 'REJECTED', 'ERROR'})
_CACTUSPAY_REFUNDED = frozenset({'REFUND', 'REFUNDED'})
_UUID_RE = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$')
_NUMERIC_ID_RE = re.compile(r'^[1-9][0-9]*$')


def _minor_rub(amount: Any) -> int:
    if isinstance(amount, bool) or amount is None:
        raise GatewayError('Платёжный сервис не вернул сумму платежа')
    raw = str(amount).strip()
    if not raw:
        raise GatewayError('Платёжный сервис не вернул сумму платежа')
    try:
        minor = Decimal(raw) * Decimal('100')
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise GatewayError('Платёжный сервис вернул некорректную сумму') from exc
    if not minor.is_finite() or minor <= 0 or minor != int(minor):
        raise GatewayError('Платёжный сервис вернул некорректную сумму')
    return int(minor)


def _cactuspay_status(raw_status: Any) -> Literal['pending', 'paid', 'expired', 'refunded']:
    normalized = str(raw_status or '').strip().upper()
    if normalized == 'ACCEPT':
        return 'paid'
    if normalized == 'WAIT':
        return 'pending'
    if normalized in _CACTUSPAY_EXPIRED:
        return 'expired'
    if normalized in _CACTUSPAY_REFUNDED:
        return 'refunded'
    raise GatewayUnavailable('Неизвестный статус платежа CactusPay')


class CactusPayAdapter:
    """Hosted checkout and Callback-to-Verify adapter for CactusPay (`lk.cactuspay.pro`)."""

    URL = 'https://lk.cactuspay.pro/api'
    provider = 'cactuspay'
    retries_creation = True
    min_amount_rub = 100

    def __init__(self, config: Config):
        self.config = config
        self.token = config.cactuspay_token
        self.base_url = (config.cactuspay_url or self.URL).rstrip('/')

    @property
    def checkout_enabled(self) -> bool:
        return self.config.cactuspay_enabled

    async def api(self, method: str, payload: dict, *, allow_not_found: bool = False) -> dict | None:
        if not self.token:
            raise GatewayError('CactusPay не настроен')
        data = await _json_post(
            f'{self.base_url}/?method={method}',
            {'token': self.token, **payload},
            headers={'User-Agent': 'AuroraAccessBot/1.0'},
        )
        status = data.get('status')
        if status == 'success' and isinstance(data.get('response'), dict):
            return data['response']
        if status == 'error':
            message = data.get('response')
            if allow_not_found and isinstance(message, str) and 'не существует' in message.lower():
                return None
            log.warning('CactusPay API rejected %s: %s', method, str(message)[:120])
            if allow_not_found:
                raise GatewayUnavailable('CactusPay вернул ошибку при проверке счёта')
            raise GatewayError('CactusPay отклонил запрос')
        raise GatewayUnavailable('Некорректный формат ответа CactusPay')

    async def create_invoice(self, order: dict) -> BankInvoice:
        amount_rub = int(order['amount_rub'])
        if amount_rub < self.min_amount_rub:
            raise GatewayError(f'Минимальная сумма оплаты через CactusPay — {self.min_amount_rub} ₽.')
        description = str(order.get('title') or '').strip()[:100] or f"Заказ {order['id'][:8]}"
        resp = await self.api('create', {
            'amount': amount_rub,
            'currency': 'RUB',
            'order_id': order['id'],
            'description': description,
        })
        external_id, url = invoice_destination(resp.get('id'), resp.get('url'))
        return BankInvoice(
            order_id=order['id'],
            external_id=external_id,
            amount_minor=amount_rub * 100,
            currency='RUB',
            status='pending',
            payment_url=url,
        )

    async def lookup_invoice(self, order: dict, *, webhook_invoice_id: str | None = None) -> BankInvoice | None:
        resp = await self.api('get', {'order_id': order['id']}, allow_not_found=True)
        if resp is None:
            return None
        if resp.get('order_id') != order['id']:
            raise GatewayError('Ответ CactusPay относится к другому заказу')
        raw_id = resp.get('id')
        stored_id = str(order.get('external_id') or '')
        is_numeric_id = (
            (isinstance(raw_id, int) and not isinstance(raw_id, bool) and raw_id > 0)
            or (isinstance(raw_id, str) and bool(_NUMERIC_ID_RE.fullmatch(raw_id.strip())))
        )
        if is_numeric_id and _UUID_RE.fullmatch(stored_id) and webhook_invoice_id in (None, stored_id):
            log.debug('CactusPay get returned numeric id for UUID order %s; keeping stored UUID', order['id'])
            external_id = stored_id
        else:
            external_id = invoice_identifier(raw_id)
        amount_minor = _minor_rub(resp.get('amount'))
        status = _cactuspay_status(resp.get('status'))
        payment_url = order.get('payment_url') or None
        return BankInvoice(
            order_id=order['id'],
            external_id=external_id,
            amount_minor=amount_minor,
            currency='RUB',
            status=status,
            payment_url=payment_url,
        )

    def authenticate_webhook(self, body: bytes, headers: Mapping[str, str]) -> BankWebhook | None:
        if not self.token:
            raise BankWebhookUnauthorized()
        text = body.decode('utf-8')
        content_type = next((v for k, v in headers.items() if k.lower() == 'content-type'), '').lower()
        if 'application/json' in content_type or text.lstrip().startswith('{'):
            raw_payload = json.loads(text)
            if not isinstance(raw_payload, dict):
                raise ValueError('Некорректный формат webhook')
            payload: Mapping[str, Any] = raw_payload
        else:
            payload = dict(parse_qsl(text, keep_blank_values=True, strict_parsing=False))

        raw_order_id = payload.get('order_id')
        if not isinstance(raw_order_id, str) or not raw_order_id.strip():
            raise ValueError('Отсутствует order_id в webhook')
        order_id = raw_order_id.strip()

        try:
            external_id = invoice_identifier(payload.get('id'))
        except GatewayError as exc:
            raise ValueError(str(exc)) from exc

        if 'status' not in payload:
            # Minimal webhooks (id + order_id + amount) still verify actual status via method=get.
            try:
                _minor_rub(payload.get('amount'))
            except GatewayError as exc:
                raise ValueError(str(exc)) from exc
            return BankWebhook(order_id=order_id, external_id=external_id, status='paid')

        raw_status = payload.get('status')
        if not isinstance(raw_status, str) or not raw_status.strip():
            raise ValueError('Отсутствует status в webhook')
        upper_status = raw_status.strip().upper()

        if upper_status == 'ACCEPT' or upper_status in _CACTUSPAY_REFUNDED:
            try:
                _minor_rub(payload.get('amount'))
            except GatewayError as exc:
                raise ValueError(str(exc)) from exc

        if upper_status == 'ACCEPT':
            return BankWebhook(order_id=order_id, external_id=external_id, status='paid')
        if upper_status in _CACTUSPAY_REFUNDED:
            return BankWebhook(order_id=order_id, external_id=external_id, status='refunded')
        return None


_MERCHANT001_STATUSES = {
    'CREATED': 'pending', 'PENDING': 'pending', 'PAID': 'pending', 'IN_PROGRESS': 'pending',
    'CONFIRMED': 'paid', 'FAILED': 'expired', 'EXPIRED': 'expired', 'CANCELED': 'expired',
}


class Merchant001Adapter:
    """Merchant001 hosted payment page with authenticated status reconciliation."""

    URL = 'https://api.merchant001.io'
    TRANSACTIONS = '/v1/transaction/merchant'
    provider = 'merchant001'
    retries_creation = True  # The API rejects repeated invoiceId values.
    supports_refunds = False

    def __init__(self, config: Config):
        self.config = config
        self.token = config.merchant001_token
        self.min_amount_rub = config.merchant001_min_rub
        self.max_amount_rub = config.merchant001_max_rub

    @property
    def checkout_enabled(self) -> bool:
        return self.config.merchant001_enabled

    async def api(self, method: str, path: str, *, payload: dict | None = None) -> dict | None:
        if not self.token:
            raise GatewayError('Merchant001 не настроен')
        headers = {'Authorization': f'Bearer {self.token}', 'Accept': 'application/json'}
        max_attempts = 2 if method == 'GET' else 1
        for attempt in range(max_attempts):
            retry_delay: float | None = None
            async with _http_session(aiohttp.ClientTimeout(total=20)) as session:
                async with session.request(method, f'{self.URL}{path}', headers=headers, json=payload,
                                           allow_redirects=False) as response:
                    if method == 'GET' and response.status == 404:
                        return None
                    if response.status in (408, 429) or response.status >= 500:
                        raw_retry = (response.headers.get('Retry-After') or '').strip() if response.headers else ''
                        retry_after = int(raw_retry) if raw_retry.isascii() and raw_retry.isdigit() and int(raw_retry) > 0 else None
                        if attempt + 1 < max_attempts and response.status in (502, 503, 504):
                            retry_delay = 0.8
                        else:
                            raise GatewayUnavailable(
                                f'Merchant001 временно недоступен (HTTP {response.status})',
                                retry_after=retry_after,
                            )
                    else:
                        try:
                            data = await response.json(content_type=None)
                        except (ValueError, UnicodeError):
                            data = None
                        if response.status in (200, 201):
                            if not isinstance(data, dict):
                                content_type = response.headers.get('Content-Type', '') if response.headers else ''
                                log.warning(
                                    'Merchant001 %s %s returned invalid payload (HTTP %s, content_type=%s)',
                                    method, path, response.status, content_type[:80],
                                )
                                if attempt + 1 < max_attempts:
                                    retry_delay = 0.8
                                else:
                                    raise GatewayUnavailable('Merchant001 вернул некорректный ответ')
                            else:
                                return data
                        elif (method == 'POST' and response.status in (400, 409) and isinstance(data, dict)
                              and data.get('code') == 'INVOICE_ID_DUPLICATED'):
                            return None
                        else:
                            raise GatewayError(f'Merchant001 отклонил запрос (HTTP {response.status})')
            if retry_delay is not None:
                await asyncio.sleep(retry_delay)
        raise GatewayUnavailable('Merchant001 временно недоступен')

    @staticmethod
    def _invoice(order: dict, data: dict) -> BankInvoice:
        transaction = data.get('transaction', data)
        if not isinstance(transaction, dict):
            raise GatewayUnavailable('Merchant001 не вернул данные транзакции')
        external_id = transaction.get('id')
        if not isinstance(external_id, str) or not _UUID_RE.fullmatch(external_id):
            raise GatewayUnavailable('Merchant001 не вернул UUID транзакции')
        if transaction.get('invoiceId') not in (None, order['id']):
            raise GatewayError('Ответ Merchant001 относится к другому заказу')
        pricing = transaction.get('pricing')
        local = pricing.get('local') if isinstance(pricing, dict) else None
        if not isinstance(local, dict):
            raise GatewayUnavailable('Merchant001 не вернул сумму транзакции')
        state = transaction.get('status', data.get('status'))
        if not isinstance(state, str) or state not in _MERCHANT001_STATUSES:
            raise GatewayUnavailable('Неизвестный статус платежа Merchant001')
        payment_url = order.get('payment_url') or transaction.get('paymentUrl')
        if payment_url:
            _, payment_url = invoice_destination(external_id, payment_url)
        return BankInvoice(
            order_id=order['id'], external_id=external_id, amount_minor=_minor_rub(local.get('amount')),
            currency=local.get('currency'), status=_MERCHANT001_STATUSES[state], payment_url=payment_url,
            expires_at=(_parse_provider_expiry(transaction.get('expiresAt'))
                        or _parse_provider_expiry(transaction.get('expiredAt'))),
        )

    async def create_invoice(self, order: dict) -> BankInvoice:
        amount = order['amount_rub']
        if not self.min_amount_rub <= amount <= self.max_amount_rub:
            raise GatewayError(f'Лимит оплаты через Merchant001 — {self.min_amount_rub}–{self.max_amount_rub} ₽.')
        invoice = await self.lookup_invoice(order) if order.get('invoice_sending_at') else None
        if invoice is None:
            client_id = hmac.new(self.config.token.encode(), f'merchant001:{order["user_id"]}'.encode(),
                                 hashlib.sha256).hexdigest()
            data = await self.api('POST', self.TRANSACTIONS, payload={
                'pricing': {'local': {'amount': amount, 'currency': 'RUB'}},
                'selectedProvider': {'method': 'ALL'},
                'clientId': client_id,
                'invoiceId': order['id'],
                'callbackUrl': f'{self.config.public_base_url}/webhooks/payments/{self.provider}',
            })
            invoice = self._invoice(order, data) if data is not None else await self.lookup_invoice(order)
        if invoice is None or (invoice.status == 'pending' and not invoice.payment_url):
            raise GatewayUnavailable('Merchant001 пока не вернул ссылку на оплату')
        return invoice

    async def lookup_invoice(self, order: dict, *, webhook_invoice_id: str | None = None) -> BankInvoice | None:
        if stored_id := order.get('external_id'):
            path = f'{self.TRANSACTIONS}/{quote(stored_id, safe="")}'
        else:
            path = f'{self.TRANSACTIONS}/invoiceid/{quote(order["id"], safe="")}'
        data = await self.api('GET', path)
        return self._invoice(order, data) if data is not None else None

    def authenticate_webhook(self, body: bytes, headers: Mapping[str, str]) -> BankWebhook | None:
        payload = json.loads(body)
        transaction = payload.get('transaction') if isinstance(payload, dict) else None
        if not isinstance(transaction, dict) or not isinstance(transaction.get('id'), str):
            raise ValueError('Некорректная транзакция в вебхуке Merchant001')
        external_id = transaction['id']
        signature = next((v for k, v in headers.items() if k.lower() == 'x-signature'), payload.get('signature'))
        if not self.token or not isinstance(signature, str) or not re.fullmatch(r'[a-fA-F0-9]{64}', signature):
            raise BankWebhookUnauthorized()
        expected = hashlib.sha256((external_id + self.token).encode()).hexdigest()
        if not hmac.compare_digest(signature.lower(), expected):
            raise BankWebhookUnauthorized()
        if external_id == 'test':
            return None
        if not _UUID_RE.fullmatch(external_id):
            raise ValueError('Некорректный UUID в вебхуке Merchant001')
        order_id = transaction.get('invoiceId') or payload.get('invoiceId')
        if not isinstance(order_id, str) or not re.fullmatch(r'[a-f0-9]{32}', order_id):
            order_id = None  # A linked order can still be found by the provider's UUID.
        state = transaction.get('status', payload.get('status'))
        status = _MERCHANT001_STATUSES.get(state) if isinstance(state, str) else None
        if status in ('paid', 'expired'):
            return BankWebhook(order_id, external_id, status)
        return None


class Payments:
    def __init__(self, config: Config, shop: Shop, *, bank_adapter: BankCheckoutAdapter | None = None):
        self.config, self.shop = config, shop
        adapters = [bank_adapter] if bank_adapter is not None else []
        if bank_adapter is None:
            if config.cactuspay_configured:
                adapters.append(CactusPayAdapter(config))
            if config.merchant001_token:
                adapters.append(Merchant001Adapter(config))
        self.bank_adapters: dict[str, BankCheckoutAdapter] = {}
        for adapter in adapters:
            provider = adapter.provider
            if (not re.fullmatch(r'[a-z][a-z0-9_]{0,23}', provider)
                    or provider in shop.external_providers or provider in ('stars', 'manual', 'admin')):
                raise ValueError('У банковской кассы должен быть уникальный код провайдера.')
            shop.external_providers.add(provider)
            self.bank_adapters[provider] = adapter
            if adapter.retries_creation:
                shop.retryable_invoice_providers.add(provider)
        self.bank_selection = next(iter(self.bank_adapters), 'cactuspay')
        self.bank_config_lock = asyncio.Lock()
        self.gateway = Gateway2328(config)
        self.crypto_settings_path = Path(f'{shop.db.path}.cryptopay.json')
        self.crypto_config = self.load_crypto_config()
        self.crypto = CryptoPay(self.crypto_config)
        self.crypto_config_lock = asyncio.Lock()
        self.checkout_locks: WeakValueDictionary[int, asyncio.Lock] = WeakValueDictionary()
        self.creation_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()
        self.gateway_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @property
    def crypto_enabled(self) -> bool:
        return self.crypto_config.crypto_enabled

    @property
    def bank_provider(self) -> str | None:
        return self.bank_adapter.provider if self.bank_adapter is not None else None

    @property
    def bank_adapter(self) -> BankCheckoutAdapter | None:
        return self.bank_adapters.get(self.bank_selection)

    @property
    def bank_checkout_provider(self) -> str | None:
        if (adapter := self.bank_adapter) and adapter.checkout_enabled and self.config.public_https_configured:
            return adapter.provider
        return None

    @property
    def bank_min_rub(self) -> int:
        return max(1, int(getattr(self.bank_adapter, 'min_amount_rub', 1) or 1))

    @property
    def bank_max_rub(self) -> int | None:
        return getattr(self.bank_adapter, 'max_amount_rub', None)

    async def load_bank_selection(self) -> None:
        selection = (await self.shop.db.setting('bank_checkout_provider') or {}).get('value')
        if selection in ('cactuspay', 'merchant001') or selection in self.bank_adapters:
            self.bank_selection = selection

    async def configure_bank(self, provider: str) -> None:
        async with self.bank_config_lock:
            adapter = self.bank_adapters.get(provider)
            if adapter is None or not adapter.checkout_enabled or not self.config.public_https_configured:
                raise GatewayError('Касса недоступна. Проверьте API-токен и HTTPS PUBLIC_BASE_URL в .env.')
            await self.shop.db.set_setting('bank_checkout_provider', provider)
            self.bank_selection = provider

    def load_crypto_config(self) -> Config:
        try:
            raw = json.loads(self.crypto_settings_path.read_text(encoding='utf-8'))
            if (not isinstance(raw, dict) or not isinstance(raw.get('token'), str)
                    or not isinstance(raw.get('testnet'), bool) or not isinstance(raw.get('enabled'), bool)):
                raise ValueError('Invalid Crypto Pay settings')
        except FileNotFoundError:
            return self.config
        except (ValueError, OSError):
            log.error('Cannot load local Crypto Pay settings')
            return replace(self.config, allow_external_methods=False, cryptopay_token='')
        return replace(self.config, cryptopay_token=raw['token'], cryptopay_testnet=raw['testnet'],
                       allow_external_methods=raw['enabled'])

    async def configure_crypto(self, *, token: str | None = None, testnet: bool | None = None,
                               enabled: bool | None = None):
        async with self.crypto_config_lock:
            current = self.crypto_config
            selected_testnet = current.cryptopay_testnet if testnet is None else testnet
            keep_enabled = current.crypto_enabled and selected_testnet == current.cryptopay_testnet
            candidate = replace(
                current,
                cryptopay_token=current.cryptopay_token if token is None else token,
                cryptopay_testnet=selected_testnet,
                allow_external_methods=keep_enabled if enabled is None else enabled,
            )
            if not re.fullmatch(r'[!-~]{1,256}', candidate.cryptopay_token):
                raise GatewayError('Некорректный API-токен Crypto Pay')
            crypto = CryptoPay(candidate)
            if token is not None or enabled:
                await crypto.check_connection()

            settings = {'token': crypto.token, 'testnet': crypto.testnet,
                        'enabled': candidate.allow_external_methods}
            pending = NamedTemporaryFile(mode='w', encoding='utf-8', dir=self.crypto_settings_path.parent,
                                         prefix='.cryptopay-', suffix='.cryptopay.json', delete=False)
            temp_path = Path(pending.name)
            try:
                with pending:
                    json.dump(settings, pending)
                os.replace(temp_path, self.crypto_settings_path)
            finally:
                temp_path.unlink(missing_ok=True)
            self.crypto_config, self.crypto = candidate, crypto

    async def close(self) -> None:
        await close_http_sessions()

    async def create_external(self, order: dict) -> tuple[str,str]:
        lock = self.creation_locks.get(order['id'])
        if lock is None:
            lock = asyncio.Lock()
            self.creation_locks[order['id']] = lock
        async with lock:
            current = await self.shop.order(order['id'])
            if (not current or current['status'] != 'pending' or current['provider'] != order['provider']
                    or current['expires_at'] <= now() or current['refund_requested_at']):
                raise ShopError('Заказ уже закрыт или изменился')
            if current['external_id']:
                return invoice_destination(current['external_id'], current['payment_url'])
            bank = self.bank_adapter if current['provider'] == self.bank_checkout_provider else None
            if bank is not None:
                provider_client = None
            elif current['provider'] == 'cryptopay' and self.crypto_enabled:
                provider_client = self.crypto
            elif current['provider'] == '2328' and self.config.gateway_enabled:
                provider_client = self.gateway
            else:
                raise GatewayError('Этот способ оплаты не активирован')
            marked = await self.shop.begin_external_invoice(current['id'], current['provider'])
            if not marked:
                latest = await self.shop.order(current['id'])
                if (latest and latest['status'] == 'pending' and latest['external_id']
                        and latest['expires_at'] > now() and not latest['refund_requested_at']):
                    return invoice_destination(latest['external_id'], latest['payment_url'])
                raise ShopError('Заказ уже закрыт или изменился')
            try:
                if bank is not None:
                    invoice = await bank.create_invoice(current)
                    self._validate_bank_invoice(current, invoice)
                    if invoice.status != 'pending':
                        await self._apply_bank_invoice(current, invoice)
                        raise ShopError('Проверьте статус счёта в разделе «Мои покупки».')
                    external_id, url = invoice_destination(invoice.external_id, invoice.payment_url)
                    provider_expires_at = _parse_provider_expiry(invoice.expires_at)
                else:
                    external_id, url = await provider_client.create(current)
                    provider_expires_at = provider_client._created_expires_at.pop(current['id'], None)
            except (GatewayUnavailable, aiohttp.ClientError, TimeoutError, asyncio.CancelledError):
                if bank is None and current['provider'] not in self.shop.retryable_invoice_providers:
                    # Keep the attempt discoverable without repeating a non-idempotent request.
                    await self._expire_failed_creation(current['id'], keep_attempt=True)
                raise
            except GatewayError:
                await self._expire_failed_creation(
                    current['id'], keep_attempt=bank is not None or bool(current['invoice_sending_at']),
                )
                raise
            open_checkout = await self.shop.set_external(
                current['id'], current['provider'], external_id, url,
                expires_at=provider_expires_at,
            )
            if not open_checkout:
                raise ShopError('Заказ уже закрыт или изменился')
            return external_id, url

    async def _expire_failed_creation(self, order_id: str, *, keep_attempt: bool):
        await self.shop.db.execute("""UPDATE orders SET status='expired',expires_at=?,
            invoice_sending_at=CASE WHEN ? THEN invoice_sending_at ELSE NULL END
            WHERE id=? AND status='pending' AND external_id='' AND payment_url=''""",
            (now(), keep_attempt, order_id))

    async def reconcile(self, order: dict, *, refund_only: bool = False,
                        expected_status: str | None = None,
                        webhook_invoice_id: str | None = None,
                        crypto: CryptoPay | None = None) -> bool:
        try:
            result = await self._reconcile_order(order, refund_only=refund_only, expected_status=expected_status,
                                                 webhook_invoice_id=webhook_invoice_id, crypto=crypto)
        except (GatewayError, aiohttp.ClientError, TimeoutError):
            if order.get('external_id'):
                await self.shop.db.execute('''UPDATE orders SET reconcile_failure_at=?
                    WHERE id=? AND status IN ('pending','expired')''', (now(), order['id']))
            raise
        if order.get('reconcile_failure_at'):
            await self.shop.db.execute('UPDATE orders SET reconcile_failure_at=NULL WHERE id=?', (order['id'],))
        return result

    async def _reconcile_order(self, order: dict, *, refund_only: bool, expected_status: str | None,
                               webhook_invoice_id: str | None, crypto: CryptoPay | None) -> bool:
        bank = self.bank_adapters.get(order['provider'])
        if bank is not None:
            lock = self.creation_locks.setdefault(order['id'], asyncio.Lock())
            async with lock:
                current = await self.shop.order(order['id'])
                if current and current['status'] in ('pending', 'expired', 'paid'):
                    return await self._reconcile_bank(bank, current, refund_only, expected_status, webhook_invoice_id)
            return False
        if order['provider'] == '2328' and self.config.gateway_configured:
            lock = self.gateway_locks.setdefault(order['id'], asyncio.Lock())
            async with lock:
                current = await self.shop.order(order['id'])
                if current and current['status'] in ('pending', 'expired', 'paid'):
                    return await self.reconcile_gateway(current, refund_only, expected_status, webhook_invoice_id)
            return False
        crypto = crypto or self.crypto
        if order['provider'] != 'cryptopay' or refund_only or not crypto.token:
            return False
        current = await self.shop.order(order['id'])
        if not current or current['status'] not in ('pending', 'expired', 'paid'):
            return False

        external_id = current['external_id']
        if webhook_invoice_id is not None and external_id not in ('', webhook_invoice_id):
            raise GatewayError('Вебхук относится к другому счёту')
        lookup_id = external_id or webhook_invoice_id
        if not lookup_id:
            return False
        lookup_order = {**current, 'external_id': lookup_id}
        use_fetch = (
            hasattr(crypto, 'fetch_invoice')
            and 'paid_invoice' not in getattr(crypto, '__dict__', {})
            and getattr(type(crypto), 'paid_invoice', None) is CryptoPay.paid_invoice
        )
        if use_fetch:
            invoice = await crypto.fetch_invoice(lookup_order)
            if not invoice:
                return False
            return await self.sync_crypto_invoice(current, invoice, lookup_id)
        invoice = await crypto.paid_invoice(lookup_order)
        return bool(invoice and await self.settle_crypto_invoice(current, invoice, lookup_id))

    @staticmethod
    def _validate_bank_invoice(order: dict, invoice: BankInvoice, webhook_invoice_id: str | None = None):
        if (invoice.order_id != order['id'] or not isinstance(invoice.external_id, str)
                or not invoice.external_id.strip() or order['external_id'] not in ('', invoice.external_id)
                or (webhook_invoice_id is not None and webhook_invoice_id != invoice.external_id)
                or invoice.currency != 'RUB' or type(invoice.amount_minor) is not int
                or invoice.amount_minor != order['amount_rub'] * 100
                or invoice.status not in ('pending', 'paid', 'expired', 'refunded')):
            raise GatewayError('Данные банковского счёта не совпадают с заказом.')

    async def _reconcile_bank(self, adapter: BankCheckoutAdapter, order: dict,
                              refund_only: bool, expected_status: str | None,
                              webhook_invoice_id: str | None) -> bool:
        if webhook_invoice_id is not None and order['external_id'] not in ('', webhook_invoice_id):
            raise GatewayError('Вебхук относится к другому счёту')
        invoice = await adapter.lookup_invoice(order, webhook_invoice_id=webhook_invoice_id)
        if invoice is None:
            if expected_status in ('paid', 'refunded'):
                raise GatewayUnavailable('Банковский счёт ещё не найден в API.')
            return False
        self._validate_bank_invoice(order, invoice, webhook_invoice_id)
        if ((expected_status == 'paid' and invoice.status not in ('paid', 'refunded'))
                or (expected_status == 'refunded' and invoice.status != 'refunded')):
            raise GatewayUnavailable('Статус ещё не подтверждён банковской кассой.')
        if refund_only and invoice.status != 'refunded':
            return False
        return await self._apply_bank_invoice(order, invoice)

    async def _apply_bank_invoice(self, order: dict, invoice: BankInvoice) -> bool:
        provider = order['provider']
        if not order['external_id']:
            url = invoice_destination(invoice.external_id, invoice.payment_url)[1] if invoice.payment_url else None
            if url or invoice.status != 'pending':
                await self.shop.set_external(order['id'], provider, invoice.external_id, url,
                    expires_at=now() if invoice.status == 'expired' else _parse_provider_expiry(invoice.expires_at))
        elif provider == 'merchant001' and invoice.status == 'pending' and invoice.expires_at:
            await self.shop.db.execute("""UPDATE orders SET expires_at=?
                WHERE id=? AND external_id=? AND status='pending' AND expires_at!=? AND refund_requested_at IS NULL""",
                (invoice.expires_at, order['id'], invoice.external_id, invoice.expires_at))
        if invoice.status == 'refunded':
            await self.shop.refund_gateway(order['id'], invoice.external_id, provider=provider)
        elif invoice.status == 'expired':
            await self.shop.expire_external_invoice(order['id'], provider, invoice.external_id)
        elif invoice.status == 'paid':
            await self.shop.settle(order['id'], provider, external_id=invoice.external_id, paid_at=invoice.paid_at)
            current = await self.shop.order(order['id'])
            return current['status'] == 'paid' and not current['refund_requested_at']
        return False

    async def sync_crypto_invoice(self, order: dict, invoice: dict, invoice_id: str) -> bool:
        """Apply verified Crypto Pay invoice state."""
        status = invoice.get('status')
        if status == 'paid':
            return await self.settle_crypto_invoice(order, invoice, invoice_id)
        if status == 'expired':
            await self.shop.expire_external_invoice(order['id'], 'cryptopay', invoice_id)
        elif status == 'active' and not order['external_id']:
            external_id, url = CryptoPay.destination(invoice)
            if external_id != invoice_id:
                raise GatewayError('Ответ Crypto Pay относится к другому счёту')
            await self.shop.set_external(
                order['id'], 'cryptopay', external_id, url,
                expires_at=_extract_provider_invoice_expiry(invoice),
            )
        return False

    async def settle_crypto_invoice(self, order: dict, invoice: dict, invoice_id: str) -> bool:
        if not order['external_id']:
            # A verified receipt can outlive the hosted checkout URL.
            external_id = invoice_identifier(invoice.get('invoice_id'))
            url = CryptoPay.checkout_url(invoice)
            if url:
                _, url = invoice_destination(external_id, url)
            if external_id != invoice_id:
                raise GatewayError('Ответ Crypto Pay относится к другому счёту')
            await self.shop.set_external(order['id'], 'cryptopay', external_id, url,
                                         expires_at=_extract_provider_invoice_expiry(invoice))
        paid_at = None
        if invoice.get('paid_at'):
            try:
                paid_at = datetime.fromisoformat(invoice['paid_at'])
                if paid_at.tzinfo is None:
                    paid_at = paid_at.replace(tzinfo=timezone.utc)
            except (ValueError, TypeError):
                log.warning('Crypto Pay payment date unavailable for order %s', order['id'])
        await self.shop.settle(order['id'], 'cryptopay', external_id=invoice_id, paid_at=paid_at)
        current = await self.shop.order(order['id'])
        return current['status'] == 'paid' and current['external_id'] == invoice_id

    async def reconcile_gateway(self, order: dict, refund_only: bool, expected_status: str | None,
                                webhook_invoice_id: str | None) -> bool:
        order_id = order['id']
        external_id = order['external_id']
        if webhook_invoice_id is not None and external_id not in ('', webhook_invoice_id):
            raise GatewayError('Вебхук относится к другому счёту')
        if external_id and expected_status in ('refund_process', 'refund_paid'):
            await self.shop.pause_gateway_delivery(order_id, external_id)

        data = await self.gateway.info(order)
        status = data.get('payment_status')
        terminal_unpaid = status in _GATEWAY_TERMINAL_UNPAID
        if not external_id:
            if not data.get('url') and (terminal_unpaid or status in (
                    'paid', 'overpaid', 'refund_paid', 'refund_process', 'refund_fail')):
                external_id, url = invoice_identifier(data.get('uuid')), None
            else:
                external_id, url = invoice_destination(data.get('uuid'), data.get('url'))
            if webhook_invoice_id is not None and webhook_invoice_id != external_id:
                raise GatewayError('Ответ 2328 относится к другому счёту')
            await self.shop.set_external(
                order_id,
                '2328',
                external_id,
                url,
                expires_at=now() if terminal_unpaid else _extract_provider_invoice_expiry(data),
            )
            if expected_status in ('refund_process', 'refund_paid'):
                await self.shop.pause_gateway_delivery(order_id, external_id)
        transitions = {
            'refund_process': ('refund_process', 'refund_paid', 'refund_fail'),
            'refund_paid': ('refund_paid',),
            'refund_fail': ('refund_fail', 'refund_paid'),
        }
        if expected_status in transitions and status not in transitions[expected_status]:
            raise GatewayError('Статус возврата ещё не подтверждён API провайдера')
        if status == 'refund_paid':
            await self.shop.refund_gateway(order_id, external_id)
        elif status == 'refund_process':
            await self.shop.pause_gateway_delivery(order_id, external_id)
        elif status == 'refund_fail':
            # A failed refund may concern an underpayment.
            await self.shop.resume_gateway_delivery(order_id, external_id)
        elif not refund_only and status in ('paid', 'overpaid'):
            await self.shop.settle(order_id, '2328', external_id=external_id)
            current = await self.shop.order(order['id'])
            return current['status'] == 'paid' and not current['refund_requested_at']
        elif terminal_unpaid:
            await self.shop.expire_external_invoice(order_id, '2328', external_id)
        return False
