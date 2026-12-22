"""CBR USD/RUB rate sync and Stars valuation helpers."""
from __future__ import annotations

from datetime import datetime, timezone
import logging
import xml.etree.ElementTree as ET

import aiohttp

from .db import Database, now

log = logging.getLogger(__name__)

DEFAULT_STAR_USD = 0.013
DEFAULT_USD_RUB = 83.21
CBR_XML_URL = 'https://www.cbr.ru/scripts/XML_daily.asp'
CBR_JSON_FALLBACK_URL = 'https://www.cbr-xml-daily.ru/daily_json.js'
FX_SYNC_TTL_SECONDS = 12 * 3600


def _valid_rate(value: float | None) -> float | None:
    if value is None:
        return None
    if 10.0 <= value <= 1000.0:
        return round(value, 2)
    return None


def parse_cbr_xml(payload: bytes) -> float | None:
    """Extract USD/RUB rate from official CBR XML_daily.asp response."""
    try:
        root = ET.fromstring(payload)
    except ET.ParseError:
        return None
    for valute in root.findall('.//Valute'):
        code = (valute.findtext('CharCode') or '').strip().upper()
        if valute.attrib.get('ID') != 'R01235' and code != 'USD':
            continue
        raw_val = (valute.findtext('Value') or '').strip().replace(',', '.')
        raw_nom = (valute.findtext('Nominal') or '1').strip().replace(',', '.')
        try:
            nominal = float(raw_nom)
            value = float(raw_val)
        except ValueError:
            return None
        if nominal <= 0:
            return None
        return _valid_rate(value / nominal)
    return None


def parse_cbr_json(data: object) -> float | None:
    """Extract USD/RUB rate from cbr-xml-daily.ru daily_json.js payload."""
    if not isinstance(data, dict):
        return None
    usd = (data.get('Valute') or {}).get('USD') if isinstance(data.get('Valute'), dict) else None
    if not isinstance(usd, dict):
        return None
    try:
        nominal = float(usd.get('Nominal') or 1)
        value = float(usd['Value'])
    except (KeyError, TypeError, ValueError):
        return None
    if nominal <= 0:
        return None
    return _valid_rate(value / nominal)


async def fetch_cbr_usd_rub(*, timeout: float = 6.0) -> float | None:
    """Fetch official USD/RUB rate from CBR (XML primary, daily_json.js fallback)."""
    client_timeout = aiohttp.ClientTimeout(total=timeout)
    try:
        async with aiohttp.ClientSession(timeout=client_timeout) as session:
            try:
                async with session.get(CBR_XML_URL, allow_redirects=True) as resp:
                    if resp.status == 200:
                        rate = parse_cbr_xml(await resp.read())
                        if rate is not None:
                            return rate
            except (aiohttp.ClientError, OSError, TimeoutError) as exc:
                log.debug('CBR XML fetch failed: %s', type(exc).__name__)
            try:
                async with session.get(CBR_JSON_FALLBACK_URL, allow_redirects=True) as resp:
                    if resp.status == 200:
                        rate = parse_cbr_json(await resp.json(content_type=None))
                        if rate is not None:
                            return rate
            except (aiohttp.ClientError, OSError, TimeoutError, ValueError) as exc:
                log.debug('CBR JSON fallback fetch failed: %s', type(exc).__name__)
    except (aiohttp.ClientError, OSError, TimeoutError) as exc:
        log.debug('CBR HTTP session failed: %s', type(exc).__name__)
    return None


def _is_stale(updated_at: str, ttl_seconds: int) -> bool:
    if not updated_at:
        return True
    try:
        dt = datetime.fromisoformat(updated_at)
    except ValueError:
        return True
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - dt).total_seconds() >= ttl_seconds


def fx_source_label(mode: str, source: str) -> str:
    if mode == 'manual' or source == 'manual':
        return 'вручную'
    if source == 'cbr':
        return 'ЦБ РФ (авто)'
    return 'по умолчанию (авто)'


async def sync_cbr_usd_rub(
    db: Database,
    *,
    force: bool = False,
    ttl_seconds: int = FX_SYNC_TTL_SECONDS,
    fetcher=None,
) -> tuple[bool, float | None, str]:
    """Refresh partner_usd_rub from CBR unless pinned manually or still fresh."""
    rows = await db.read(
        "SELECT key, value FROM settings WHERE key IN ('partner_usd_rub_mode','partner_usd_rub_updated_at')",
        many=True,
    )
    cfg = {row['key']: row['value'] for row in rows}
    mode = (cfg.get('partner_usd_rub_mode') or 'auto').strip().lower()
    updated_at = (cfg.get('partner_usd_rub_updated_at') or '').strip()
    if not force:
        if mode == 'manual':
            return False, None, 'manual'
        if not _is_stale(updated_at, ttl_seconds):
            return False, None, 'fresh'

    fetch = fetcher or fetch_cbr_usd_rub
    rate = _valid_rate(await fetch())
    if rate is None:
        return False, None, 'unavailable'

    formatted = f'{rate:.2f}'.rstrip('0').rstrip('.')
    stamp = now()

    def txn(con):
        if not force:
            cur = con.execute("SELECT value FROM settings WHERE key='partner_usd_rub_mode'").fetchone()
            if cur and (cur['value'] or '').strip().lower() == 'manual':
                return False
        for key, value in (
            ('partner_usd_rub', formatted),
            ('partner_usd_rub_mode', 'auto'),
            ('partner_usd_rub_updated_at', stamp),
            ('partner_usd_rub_source', 'cbr'),
        ):
            con.execute(
                'INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value',
                (key, value),
            )
        return True

    updated = await db.atomic(txn)
    if not updated:
        return False, None, 'manual'
    return True, rate, 'cbr'
